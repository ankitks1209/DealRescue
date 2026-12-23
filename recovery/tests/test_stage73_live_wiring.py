"""Stage 7.3 behavioral tests: end-to-end live Kipps HTTP function binding
behind an open QualificationRun across all seven approved endpoints.

Proves:
- Fail-closed behavior when LIVE_MODE_ENABLED=False or cross-customer activity exists.
- Model-supplied event references and customer identifiers are NEVER trusted.
- Exact requirement brief and quotation confirmation over verified ProviderOutboundMessage
  and ProviderInboundMessage (never treating "sent" as presented).
- STOP precedence, D-07 deal-only decline, withdrawal after acceptance, atomic
  inventory reservation, idempotent replay, honest handoff, and simulated-evidence
  quarantine under live mode.
"""
import json
from datetime import datetime, timedelta, timezone as dt_tz
from unittest import mock

from django.test import Client, TestCase, override_settings

from recovery.models import (
    CompatibilityConfiguration, ConfigStatus, Customer, Deal, DealStatus, EscalationCase, Inventory, Order,
    Product, ProviderOutboundMessage, Quote, QuoteRequirements,
)
from recovery.providers.kipps import KippsTransport
from recovery.services import dispatch, kipps_evidence, qualification
from recovery.tests.helpers import DAY, m2_deal
from recovery.tests.m34_support import Journey

LIVE_SECRET = "TEST-ONLY-live-kipps-secret-0123456789abcd"
ORG_UUID = "f1884f00-1111-2222-3333-444444444444"
AGENT_UUID = "00000000-0000-4000-8000-00000000a001"
BIZ_PHONE = "+919999993304"


def _make_live_verified_catalogue():
    """Convert the disposable test DB's configurations to non-synthetic
    (is_synthetic=False) retailer-verified records so LIVE_MODE_ENABLED=True
    offerable() admits them without ever weakening synthetic quarantine."""
    now = datetime(2026, 12, 22, 18, 0, 0, tzinfo=dt_tz.utc)
    cfgs = list(CompatibilityConfiguration.objects.filter(status=ConfigStatus.VERIFIED))
    for cfg in cfgs:
        cfg.status = ConfigStatus.UNVERIFIED
        cfg.save(update_fields=["status"])
    for p in Product.objects.all():
        Product.objects.filter(pk=p.pk).update(
            is_synthetic=False,
            manufacturer="RetailerVerifiedOEM",
            hardware_model=f"MOD-{p.sku}",
            part_number=f"PN-{p.sku}",
        )
    for cfg in cfgs:
        cfg.refresh_from_db()
        cfg.status = ConfigStatus.VERIFIED
        cfg.verified_component_key = cfg.canonical_key
        cfg.verified_component_fingerprint = cfg.current_component_fingerprint()
        cfg.evidence_reference = f"QVL-LIVE-QUAL-{cfg.pk}"
        cfg.evidence_revision = (cfg.evidence_revision or 0) + 1
        cfg.verified_by = "retailer-tech-lead"
        cfg.verified_at = now
        cfg.full_clean()
        cfg.save()


class FakeKippsCloud:
    """In-memory Kipps Developer API simulator matching Q0/Q1 observed wire shapes."""

    def __init__(self, customer_phone_digits):
        self.customer_digits = customer_phone_digits
        self.next_id = 600000
        self.manual_reply_enabled = False
        self.messages = []
        self.extra_threads = []
        self.sent_calls = []

    def add_inbound(self, text, ts_iso, *, wamid_tag=None):
        self.next_id += 1
        tag = wamid_tag or f"IN{self.next_id}"
        wamid = f"wamid.HBgM{self.customer_digits}FQIAERgS{tag.ljust(24, '0')}AA=="
        self.messages.append({
            "id": self.next_id,
            "message_id": wamid,
            "role": "user",
            "reply_type": None,
            "sent_by": None,
            "content": text,
            "delivery_status": "read",
            "error_message": None,
            "created_at": ts_iso,
            "sent_at": None,
            "delivered_at": None,
            "seen_at": None,
            "whatsapp_number": BIZ_PHONE,
        })
        return self.next_id, wamid

    def add_outbound_from_send(self, template_name, params, ts_iso, *, delivery_status="sent"):
        self.next_id += 1
        rendered = kipps_evidence.render_template_body(template_name, params)
        wamid = f"wamid.HBgM{self.customer_digits}FQIAERgSOUT{str(self.next_id).ljust(20, '0')}AA=="
        msg = {
            "id": self.next_id,
            "message_id": wamid,
            "role": "assistant",
            "reply_type": "ai",
            "sent_by": None,
            "content": rendered,
            "delivery_status": delivery_status,
            "error_message": None,
            "created_at": ts_iso,
            "sent_at": ts_iso[:19],
            "delivered_at": None,
            "seen_at": None,
            "whatsapp_number": BIZ_PHONE,
        }
        self.messages.append(msg)
        return msg

    def mark_latest_outbound(self, delivery_status, *, delivered_at=None, seen_at=None):
        for m in reversed(self.messages):
            if m["role"] == "assistant":
                m["delivery_status"] = delivery_status
                m["delivered_at"] = delivered_at
                m["seen_at"] = seen_at
                return m
        raise AssertionError("no outbound message to update")

    def payload(self):
        threads = [{
            "phone_number": self.customer_digits,
            "profile_name": "SYNTHETIC Live Test",
            "title": "Live Test",
            "whatsapp_agent_uuid": AGENT_UUID,
            "manual_reply_enabled": self.manual_reply_enabled,
            "has_more_messages": False,
            "total_messages": len(self.messages),
            "messages": list(self.messages),
        }] + list(self.extra_threads)
        return {
            "count": len(threads),
            "total_conversations": len(threads),
            "next": None,
            "previous": None,
            "results": threads,
        }

    def make_transport(self, ts_supplier):
        fake_http = mock.MagicMock()

        def fake_get(url, headers=None, params=None):
            resp = mock.MagicMock(status_code=200, headers={"content-type": "application/json"})
            resp.json.return_value = self.payload()
            return resp

        def fake_post(url, headers=None, json=None):
            self.sent_calls.append(dict(json or {}))
            msg = self.add_outbound_from_send(
                json["template_name"], json["parameters"], ts_supplier(), delivery_status="sent"
            )
            resp = mock.MagicMock(status_code=200, headers={"content-type": "application/json"})
            resp.json.return_value = {"status": "success", "id": msg["id"], "message_id": msg["message_id"]}
            return resp

        fake_http.get.side_effect = fake_get
        fake_http.post.side_effect = fake_post
        return KippsTransport(
            api_key="TEST-ONLY-live-api-key",
            org_id=ORG_UUID,
            agent_uuid=AGENT_UUID,
            business_number=BIZ_PHONE,
            http_client=fake_http,
        )


@override_settings(INTEGRATION_LIVE_SECRET=LIVE_SECRET)
class Stage73LiveEndToEndWiringTests(TestCase):
    def setUp(self):
        self.j = Journey()
        self.base_now = self.j.t + timedelta(minutes=20)
        self.now = self.base_now
        self.cust_digits = self.j.deal.customer.phone_e164.lstrip("+")
        self.cloud = FakeKippsCloud(self.cust_digits)
        self.client = Client()

    def _open_run(self):
        with override_settings(LIVE_MODE_ENABLED=True):
            return qualification.open_run(
                deal_id=self.j.deal.pk,
                operator="author-stage73",
                revision="1a10971",
                provider_account=ORG_UUID,
                sender=BIZ_PHONE,
                conversation_ref=f"{AGENT_UUID}:{self.j.deal.customer.phone_e164}",
                prerequisite_evidence="Q0+Q1 verified",
                expires_at=self.base_now + timedelta(hours=1),
                now=self.base_now - timedelta(minutes=5),
            )

    def _iso(self, offset_sec=0):
        dt = (self.now + timedelta(seconds=offset_sec)).astimezone(dt_tz.utc)
        return dt.strftime("%Y-%m-%dT%H:%M:%S.%f")

    def _call(self, fn_name, body=None, *, transport=None):
        body = {} if body is None else body
        with mock.patch("django.utils.timezone.now", return_value=self.now), \
             mock.patch("recovery.providers.get_transport", return_value=transport), \
             mock.patch("recovery.providers.kipps.KippsTransport", return_value=transport):
            return self.client.post(
                f"/api/v1/kipps/{fn_name}",
                data=json.dumps(body),
                content_type="application/json",
                HTTP_AUTHORIZATION=f"Bearer {LIVE_SECRET}",
            )

    def test_live_http_endpoints_fail_closed_while_live_mode_disabled(self):
        self._open_run()
        self.cloud.add_inbound("Check my quote", self._iso(-10))
        t = self.cloud.make_transport(lambda: self._iso())
        for fn, body in (
            ("get_deal_context", {}),
            ("present_original_offer", {}),
            ("find_alternatives", {"requirements": {"fulfilment": "pickup"}}),
            ("create_revised_quote", {"candidate_ref": "CAND-1"}),
            ("confirm_order", {"offer_ref": "Q-1"}),
            ("escalate_deal", {"reason": "customer_requested_human"}),
            ("close_recovery", {"kind": "decline"}),
        ):
            r = self._call(fn, body, transport=t)
            self.assertEqual(r.status_code, 403, f"{fn} did not fail closed with LIVE_MODE_ENABLED=False")

    @override_settings(LIVE_MODE_ENABLED=True)
    def test_cross_customer_activity_blocks_live_http_endpoint(self):
        self._open_run()
        self.cloud.add_inbound("Hi", self._iso(-20))
        self.cloud.extra_threads.append({
            "phone_number": "919876543210",
            "whatsapp_agent_uuid": AGENT_UUID,
            "manual_reply_enabled": False,
            "messages": [{
                "id": 999999,
                "message_id": "wamid.HBgMOTE5ODc2NTQzMjEwFQIAERgSOTk5OTk5OTk5OTk5OTk5OTk5AA==",
                "role": "user",
                "content": "Another customer",
                "delivery_status": "read",
                "created_at": self._iso(-5),
                "whatsapp_number": BIZ_PHONE,
            }],
        })
        t = self.cloud.make_transport(lambda: self._iso())
        r = self._call("get_deal_context", {}, transport=t)
        self.assertEqual(r.status_code, 403)

    @override_settings(LIVE_MODE_ENABLED=True)
    def test_synthetic_catalogue_stays_quarantined_in_live_mode(self):
        """Frozen M1-M4 safety invariant: is_synthetic=True hardware is NEVER
        offerable when LIVE_MODE_ENABLED=True, even with an open QualificationRun."""
        self._open_run()
        t = self.cloud.make_transport(lambda: self._iso())
        self.cloud.add_inbound("I will take the original quotation", self._iso(-10))
        r = self._call("present_original_offer", {}, transport=t)
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.json()["code"], "UNSUPPORTED_DATA")

    @override_settings(LIVE_MODE_ENABLED=True)
    def test_full_live_seven_function_recovery_journey_and_replay(self):
        _make_live_verified_catalogue()
        self._open_run()
        t = self.cloud.make_transport(lambda: self._iso())
        self.cloud.add_inbound("Can you find a cheaper build under 55000 with pickup?", self._iso(-10))

        # 1. get_deal_context (simulated=False)
        r = self._call("get_deal_context", {}, transport=t)
        self.assertEqual(r.status_code, 200, r.content)
        body = r.json()
        self.assertFalse(body["simulated"])
        self.assertEqual(body["data"]["deal_reference"], self.j.deal.reference)

        # 2. find_alternatives proposal with Kipps "" optional boolean quirk and FABRICATED source_event_ref
        r = self._call("find_alternatives", {
            "source_event_ref": "HALLUCINATED-MODEL-REF",
            "requirements": {
                "fulfilment": "pickup",
                "budget_paise": 5500000,
                "budget_includes_delivery": "",  # Q1 Kipps wire quirk
                "min_ram_gb": 16,
                "permitted_removals": ["MON-1"],
            },
        }, transport=t)
        self.assertEqual(r.status_code, 200, r.content)
        b_data = r.json()
        self.assertFalse(b_data["simulated"])
        self.assertEqual(b_data["code"], "REQUIREMENTS_UNCONFIRMED")
        self.assertFalse(b_data["data"]["presented"])  # "sent" != presented!
        brief_ref = b_data["data"]["brief_ref"]
        self.assertEqual(len(self.cloud.sent_calls), 1)
        self.assertEqual(self.cloud.sent_calls[0]["template_name"], "dealrescue_requirement_brief_v1")

        # 3. Premature customer CONFIRM while template is still "sent" (undelivered) MUST NOT authorize search
        self.now += timedelta(seconds=10)
        self.cloud.add_inbound(f"CONFIRM {brief_ref}", self._iso(-2))
        r = self._call("find_alternatives", {"requirements": ""}, transport=t)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["code"], "NEED_CLARIFICATION")

        # 4. Meta reports "read" for brief template; now customer's CONFIRM after delivery authorizes search!
        self.now += timedelta(seconds=10)
        self.cloud.mark_latest_outbound("read", delivered_at=self._iso(-15), seen_at=self._iso(-12))
        r = self._call("find_alternatives", {"requirements": ""}, transport=t)
        self.assertEqual(r.status_code, 200, r.content)
        opt = r.json()
        self.assertEqual(opt["code"], "OK")
        self.assertFalse(opt["simulated"])
        self.assertGreaterEqual(len(opt["data"]["candidates"]), 1)
        cand_ref = opt["data"]["candidates"][0]["candidate_ref"]
        brief_obj = QuoteRequirements.objects.get(reference=brief_ref)
        self.assertEqual(brief_obj.status, "confirmed")
        self.assertIsNotNone(brief_obj.live_presented_message_id)
        self.assertIsNotNone(brief_obj.live_confirmed_event_id)

        # 5. create_revised_quote sends dealrescue_offer_terms_v1; stays OFFER_NOT_PRESENTED while "sent"
        self.now += timedelta(seconds=10)
        r = self._call("create_revised_quote", {"candidate_ref": cand_ref}, transport=t)
        self.assertEqual(r.status_code, 200, r.content)
        q_res = r.json()
        self.assertEqual(q_res["code"], "OFFER_NOT_PRESENTED")
        self.assertFalse(q_res["data"]["presented"])
        self.assertIsNone(q_res["data"]["confirm_instruction"])
        offer_ref = q_res["data"]["offer_ref"]
        self.assertEqual(self.cloud.sent_calls[-1]["template_name"], "dealrescue_offer_terms_v1")

        # 6. Meta reports "delivered" for offer; generic "yes please" MUST be refused
        self.now += timedelta(seconds=15)
        self.cloud.mark_latest_outbound("delivered", delivered_at=self._iso(-10))
        self.cloud.add_inbound("yes please go ahead", self._iso(-3))
        r = self._call("confirm_order", {"offer_ref": offer_ref, "customer_event_ref": "FAKE"}, transport=t)
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.json()["code"], "ACCEPTANCE_UNVERIFIED")
        self.assertEqual(Order.objects.count(), 0)

        # 7. Exact CONFIRM <offer_ref> + trailing chatter ("Thanks!") -> confirms atomically!
        self.now += timedelta(seconds=10)
        _, confirm_wamid = self.cloud.add_inbound(f"CONFIRM {offer_ref}", self._iso(-4))
        self.cloud.add_inbound("Thanks!", self._iso(-1))
        cpu_before = Inventory.objects.get(product__sku="CPU-B1").reserved
        r = self._call("confirm_order", {"offer_ref": offer_ref, "customer_event_ref": "IGNORED-MODEL-TEXT"}, transport=t)
        self.assertEqual(r.status_code, 200, r.content)
        conf = r.json()
        self.assertEqual(conf["code"], "CONFIRMED")
        self.assertFalse(conf["simulated"])
        order = Order.objects.get(deal=self.j.deal)
        self.assertFalse(order.is_simulated)
        self.assertIsNone(order.acceptance_event_id)
        self.assertEqual(order.live_acceptance_event.provider_message_id, confirm_wamid)
        self.assertFalse(order.acceptance_evidence["simulated"])
        self.assertEqual(order.acceptance_evidence["event_reference"], confirm_wamid)
        self.assertEqual(order.payment_status, "pending")
        self.assertEqual(Deal.objects.get(pk=self.j.deal.pk).status, DealStatus.CONFIRMED)
        self.assertGreater(Inventory.objects.get(product__sku="CPU-B1").reserved, cpu_before)

        # 8. Exact replay returns ALREADY_CONFIRMED with zero mutation
        reserved_after = Inventory.objects.get(product__sku="CPU-B1").reserved
        r_replay = self._call("confirm_order", {"offer_ref": offer_ref}, transport=t)
        self.assertEqual(r_replay.status_code, 200, r_replay.content)
        self.assertEqual(r_replay.json()["code"], "ALREADY_CONFIRMED")
        self.assertEqual(r_replay.json()["data"]["order_ref"], order.reference)
        self.assertEqual(Inventory.objects.get(product__sku="CPU-B1").reserved, reserved_after)

    @override_settings(LIVE_MODE_ENABLED=True)
    def test_present_original_offer_and_later_decline_blocks_confirmation(self):
        _make_live_verified_catalogue()
        self._open_run()
        t = self.cloud.make_transport(lambda: self._iso())
        self.cloud.add_inbound("I will take the original quotation", self._iso(-10))

        # Original quote presented via live template
        r = self._call("present_original_offer", {}, transport=t)
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()["code"], "OFFER_NOT_PRESENTED")
        orig_ref = r.json()["data"]["offer_ref"]

        # Delivered & reconciled into PRESENTED state first
        self.now += timedelta(seconds=10)
        self.cloud.mark_latest_outbound("delivered", delivered_at=self._iso(-5))
        r_ctx = self._call("get_deal_context", {}, transport=t)
        self.assertEqual(r_ctx.status_code, 200)
        self.assertEqual(Quote.objects.get(reference=orig_ref).status, Quote.Status.PRESENTED)

        # Customer confirms, then sends "Not interested" -> acceptance withdrawn, 0 orders!
        self.now += timedelta(seconds=10)
        self.cloud.add_inbound(f"CONFIRM {orig_ref}", self._iso(-6))
        self.cloud.add_inbound("Not interested", self._iso(-2))
        r_conf = self._call("confirm_order", {"offer_ref": orig_ref}, transport=t)
        self.assertEqual(r_conf.status_code, 409)
        self.assertEqual(r_conf.json()["code"], "ACCEPTANCE_WITHDRAWN")
        self.assertEqual(Order.objects.count(), 0)

    @override_settings(LIVE_MODE_ENABLED=True)
    def test_live_close_recovery_decline_vs_stop_and_action_mismatch(self):
        self._open_run()
        t = self.cloud.make_transport(lambda: self._iso())

        # Normal chatter -> 422 NOT_A_STOP_INSTRUCTION
        self.cloud.add_inbound("Hello there", self._iso(-10))
        r0 = self._call("close_recovery", {"kind": "decline"}, transport=t)
        self.assertEqual(r0.status_code, 422)
        self.assertEqual(r0.json()["code"], "NOT_A_STOP_INSTRUCTION")

        # Authoritative decline closes deal ONLY, preserves customer consent (D-07)
        self.now += timedelta(seconds=5)
        self.cloud.add_inbound("No thanks, not buying", self._iso(-2))
        r1 = self._call("close_recovery", {"kind": "decline", "customer_event_ref": "IGNORED"}, transport=t)
        self.assertEqual(r1.status_code, 200, r1.content)
        self.assertEqual(Deal.objects.get(pk=self.j.deal.pk).status, DealStatus.DECLINED)
        self.assertIsNone(Customer.objects.get(pk=self.j.deal.customer_id).opted_out_at)

        # Customer sends STOP while model mistakenly hints "decline" -> STOP honored AND 409 ACTION_MISMATCH!
        self.now += timedelta(seconds=5)
        self.cloud.add_inbound("STOP", self._iso(-1))
        r2 = self._call("close_recovery", {"kind": "decline"}, transport=t)
        self.assertEqual(r2.status_code, 409)
        self.assertEqual(r2.json()["code"], "ACTION_MISMATCH")
        self.assertTrue(r2.json()["data"]["stop_honored"])
        self.assertIsNotNone(Customer.objects.get(pk=self.j.deal.customer_id).opted_out_at)

    @override_settings(LIVE_MODE_ENABLED=True)
    def test_live_escalate_deal_honest_handoff_and_automation_stop(self):
        self._open_run()
        t = self.cloud.make_transport(lambda: self._iso())
        self.cloud.add_inbound("Can I get a discount from a manager?", self._iso(-10))

        # manual_reply_enabled=False -> honest handoff_status="uncertain"
        r = self._call("escalate_deal", {
            "reason": "price_concession",
            "summary": "Customer asked for a discount",
            "constraints": {"budget_paise": "", "fulfilment": "pickup"},
        }, transport=t)
        self.assertEqual(r.status_code, 200, r.content)
        data = r.json()
        self.assertFalse(data["simulated"])
        self.assertEqual(data["code"], "ESCALATED")
        self.assertEqual(data["data"]["handoff_status"], "uncertain")
        self.assertFalse(data["data"]["handoff_simulated"])
        self.assertEqual(Deal.objects.get(pk=self.j.deal.pk).status, DealStatus.ESCALATED)
        case = EscalationCase.objects.get(deal=self.j.deal)
        self.assertFalse(case.handoff_simulated)
        self.assertEqual(case.handoff_status, "uncertain")

    @override_settings(LIVE_MODE_ENABLED=True)
    def test_live_worker_outreach_scoped_to_qualification_run_and_reconciles_missing_sync_wamid(self):
        from recovery.models import AttemptState, DeliveryStatus, RecoveryAttempt

        # Two fresh stalled deals: deal_in is inside the open QualificationRun; deal_out is outside!
        deal_in = m2_deal(self.base_now - DAY - timedelta(hours=2), phone="+919800001111")
        deal_out = m2_deal(self.base_now - DAY - timedelta(hours=2), phone="+919800002222")
        run = qualification.open_run(
            deal_id=deal_in.pk,
            operator="author-stage73",
            revision="8db52eb",
            provider_account=ORG_UUID,
            sender=BIZ_PHONE,
            conversation_ref=f"{AGENT_UUID}:{deal_in.customer.phone_e164}",
            prerequisite_evidence="Q0+Q1 verified",
            expires_at=self.base_now + timedelta(hours=1),
            now=self.base_now - timedelta(minutes=5),
        )
        cloud_in = FakeKippsCloud(deal_in.customer.phone_e164.lstrip("+"))
        fake_http = mock.MagicMock()

        def fake_get(url, headers=None, params=None):
            resp = mock.MagicMock(status_code=200, headers={"content-type": "application/json"})
            resp.json.return_value = cloud_in.payload()
            return resp

        def fake_post(url, headers=None, json=None):
            cloud_in.sent_calls.append(dict(json or {}))
            cloud_in.add_outbound_from_send(
                json["template_name"], json["parameters"], self._iso(), delivery_status="sent"
            )
            # Simulate Kipps HTTP 200 omitting message_id synchronously (must NOT raise IntegrityError!)
            resp = mock.MagicMock(status_code=200, headers={"content-type": "application/json"})
            resp.json.return_value = {"status": "success"}
            return resp

        fake_http.get.side_effect = fake_get
        fake_http.post.side_effect = fake_post
        t = KippsTransport(
            api_key="TEST-ONLY-live-api-key",
            org_id=ORG_UUID,
            agent_uuid=AGENT_UUID,
            business_number=BIZ_PHONE,
            http_client=fake_http,
        )

        # Cycle 1: ONLY deal_in is claimed & sent (deal_out untouched!), template=dealrescue_recovery_outreach_v1
        with mock.patch("django.utils.timezone.now", return_value=self.now):
            summary = dispatch.run_cycle(transport=t, now=self.now)
        self.assertEqual(summary["authorized"], 1)
        self.assertEqual(summary["sent"], 1)
        self.assertEqual(len(cloud_in.sent_calls), 1)
        self.assertEqual(cloud_in.sent_calls[0]["template_name"], "dealrescue_recovery_outreach_v1")
        self.assertEqual(sorted(cloud_in.sent_calls[0]["parameters"].keys()), ["body_1", "body_2", "body_3", "body_4"])
        self.assertFalse(RecoveryAttempt.objects.filter(deal=deal_out).exists())
        attempt = RecoveryAttempt.objects.get(deal=deal_in)
        self.assertEqual(attempt.state, AttemptState.UNCERTAIN)
        self.assertEqual(attempt.delivery_status, DeliveryStatus.UNKNOWN)

        # Cycle 2: Meta delivers -> reconcile finds the real wamid by rendered body and promotes cleanly!
        self.now += timedelta(minutes=2)
        delivered_msg = cloud_in.mark_latest_outbound("delivered", delivered_at=self._iso(-30))
        with mock.patch("django.utils.timezone.now", return_value=self.now):
            dispatch.reconcile(t, now=self.now)
        attempt.refresh_from_db()
        self.assertEqual(attempt.state, AttemptState.PROVIDER_ACCEPTED)
        self.assertEqual(attempt.provider_message_id, delivered_msg["message_id"])
        self.assertEqual(attempt.delivery_status, DeliveryStatus.DELIVERED)

        # After closing QualificationRun, another stalled deal is NEVER claimed in live mode
        qualification.close_run(run.pk, actor="author-stage73", reason="done", now=self.now)
        with mock.patch("django.utils.timezone.now", return_value=self.now + timedelta(minutes=1)):
            summary2 = dispatch.run_cycle(transport=t, now=self.now + timedelta(minutes=1))
        self.assertEqual(summary2["authorized"], 0)
        self.assertFalse(RecoveryAttempt.objects.filter(deal=deal_out).exists())

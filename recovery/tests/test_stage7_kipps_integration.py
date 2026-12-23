"""Stage 7.2 behavioral tests: live Kipps provider evidence, cross-customer
caller exclusivity, Kipps ingress normalization, verified template parameter
mapping, KippsTransport reconciliation, and public-only URL isolation.

All provider HTTP interactions use deterministic in-memory mocks (zero live
network calls, zero WhatsApp sends, zero credits consumed; LIVE_MODE_ENABLED
remains False in production settings).
"""
import json
import uuid
from datetime import datetime, timedelta, timezone as dt_tz
from unittest import mock

from django.test import Client, TestCase, override_settings
from django.utils import timezone

from recovery.models import (
    Customer, Deal, DealStatus, EscalationCase, EscalationReason, Quote, QualificationRun,
)
from recovery.providers import OutreachMessage, ProviderUnavailable
from recovery.providers.kipps import KippsTransport
from recovery.services import kipps_evidence, qualification, quoting
from recovery.tests.m34_support import Journey

LIVE_SECRET = "TEST-ONLY-live-kipps-secret-0123456789abcd"
SIM_SECRET = "TEST-ONLY-sim-kipps-secret-0123456789abcd"
ORG_UUID = "f1884f00-1111-2222-3333-444444444444"
AGENT_UUID = "00000000-0000-4000-8000-00000000a001"
BIZ_PHONE = "+919999993304"


def _kipps_conv_payload(conversations):
    return {
        "count": len(conversations),
        "total_conversations": len(conversations),
        "next": None,
        "previous": None,
        "results": conversations,
    }


def _kipps_thread(phone_digits, messages, *, agent_uuid=AGENT_UUID, manual_reply_enabled=False, has_more=False):
    return {
        "phone_number": phone_digits,
        "profile_name": "SYNTHETIC Test User",
        "title": "Test",
        "whatsapp_agent_uuid": agent_uuid,
        "manual_reply_enabled": manual_reply_enabled,
        "has_more_messages": has_more,
        "total_messages": len(messages),
        "messages": messages,
    }


def _kipps_msg(rec_id, wamid, role, content, created_utc_naive, *, delivery_status="read",
               biz_number=BIZ_PHONE, delivered_at=None, error_message=None):
    return {
        "id": rec_id,
        "message_id": wamid,
        "role": role,
        "reply_type": "ai" if role == "assistant" else None,
        "sent_by": None,
        "content": content,
        "delivery_status": delivery_status,
        "error_message": error_message,
        "created_at": created_utc_naive,
        "sent_at": created_utc_naive[:19] if role == "assistant" else None,
        "delivered_at": delivered_at,
        "seen_at": created_utc_naive[:19] if delivery_status == "read" else None,
        "whatsapp_number": biz_number,
    }


class CrossCustomerAndLiveEvidenceTests(TestCase):
    def setUp(self):
        self.j = Journey()
        self.now = datetime(2026, 12, 22, 19, 10, 0, tzinfo=dt_tz.utc)
        self.cust_digits = self.j.deal.customer.phone_e164.lstrip("+")
        with override_settings(LIVE_MODE_ENABLED=True):
            self.run = qualification.open_run(
                deal_id=self.j.deal.pk,
                operator="author-stage7",
                revision="927254f",
                provider_account=ORG_UUID,
                sender=BIZ_PHONE,
                conversation_ref=f"{AGENT_UUID}:{self.j.deal.customer.phone_e164}",
                prerequisite_evidence="Q0+Q1 verified",
                expires_at=self.now + timedelta(hours=1),
                now=self.now - timedelta(minutes=5),
            )

    @override_settings(LIVE_MODE_ENABLED=True)
    def test_cross_customer_activity_fails_closed_even_with_open_run(self):
        wamid_a = "wamid.HBgMOTE5MDAwMDAwMDAxFQIAERgSQTExMTExMTExMTExMTExMTExAA=="
        wamid_b = "wamid.HBgMOTE5ODc2NTQzMjEwFQIAERgSQjIyMjIyMjIyMjIyMjIyMjIyAA=="
        payload = _kipps_conv_payload([
            _kipps_thread(self.cust_digits, [
                _kipps_msg(303001, wamid_a, "user", "Hi, check my quote", "2026-12-22T19:08:00.123456"),
            ]),
            _kipps_thread("919876543210", [
                _kipps_msg(303002, wamid_b, "user", "Hello from another customer", "2026-12-22T19:09:00.123456"),
            ]),
        ])
        ctx, err = kipps_evidence.resolve_live_caller_context(
            fetcher=lambda agent_uuid: payload, now=self.now
        )
        self.assertIsNone(ctx)
        self.assertEqual(err, "cross_customer_activity_detected")

    @override_settings(LIVE_MODE_ENABLED=True)
    def test_no_verified_customer_activity_since_run_start_fails_closed(self):
        wamid_old = "wamid.HBgMOTE5MDAwMDAwMDAxFQIAERgST0xEMDAwMDAwMDAwMDAwMDAwAA=="
        payload = _kipps_conv_payload([
            _kipps_thread(self.cust_digits, [
                # Before run.started_at (19:05)
                _kipps_msg(302999, wamid_old, "user", "Old message", "2026-12-22T18:00:00.000000"),
            ]),
        ])
        ctx, err = kipps_evidence.resolve_live_caller_context(
            fetcher=lambda agent_uuid: payload, now=self.now
        )
        self.assertIsNone(ctx)
        self.assertEqual(err, "no_verified_customer_activity")

    @override_settings(LIVE_MODE_ENABLED=True)
    def test_exclusive_customer_syncs_long_wamid_retains_history_and_enforces_stop_and_confirm(self):
        from recovery.models import ProviderInboundMessage, ProviderOutboundMessage

        wamid_1 = "wamid.HBgMOTE5MDAwMDAwMDAxFQIAERgSMDEyMzQ1Njc4OUFCQ0RFRjAxMjM0NTY3ODlBQkNERUY="
        self.assertGreater(len(wamid_1), 60)
        wamid_out = "wamid.HBgMOTE5MDAwMDAwMDAxFQIAERgST1VUMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDA="
        wamid_conf = "wamid.HBgMOTE5MDAwMDAwMDAxFQIAERgSQ09ORklSTTAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDA="
        wamid_chatter = "wamid.HBgMOTE5MDAwMDAwMDAxFQIAERgSQ0hBVFRFUjAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDA="

        # Sync 1: initial customer message + outbound quote + exact CONFIRM + trailing chatter
        payload_1 = _kipps_conv_payload([
            _kipps_thread(self.cust_digits, [
                _kipps_msg(400001, wamid_1, "user", "Please check options", "2026-12-22T19:06:00.100000"),
                _kipps_msg(400002, wamid_out, "assistant", "Offer Q-TEST-v2", "2026-12-22T19:07:00.000000",
                           delivery_status="read", delivered_at=None),
                _kipps_msg(400003, wamid_conf, "user", "CONFIRM Q-TEST-v2", "2026-12-22T19:08:00.500000"),
                _kipps_msg(400004, wamid_chatter, "user", "Thanks!", "2026-12-22T19:08:30.000000"),
            ]),
        ])
        ctx, err = kipps_evidence.resolve_live_caller_context(
            fetcher=lambda agent_uuid: payload_1, now=self.now
        )
        self.assertIsNone(err)
        self.assertIsNotNone(ctx)
        self.assertEqual(ctx.deal_id, self.j.deal.pk)

        # Idempotent re-sync does not duplicate rows
        ctx2, err2 = kipps_evidence.resolve_live_caller_context(
            fetcher=lambda agent_uuid: payload_1, now=self.now + timedelta(seconds=5)
        )
        self.assertIsNone(err2)
        self.assertEqual(ProviderInboundMessage.objects.filter(conversation=ctx).count(), 3)

        # Confirmation matches exact CONFIRM message strictly after watermark (400002),
        # even though "Thanks!" (400004) is the latest message!
        matched, reason = kipps_evidence.find_verified_live_confirmation(
            ctx,
            reference="Q-TEST-v2",
            after_record_id=400002,
            after_time=datetime(2026, 12, 22, 19, 7, 0, tzinfo=dt_tz.utc),
            now=self.now,
        )
        self.assertIsNone(reason)
        self.assertEqual(matched.provider_message_id, wamid_conf)
        self.assertEqual(matched.received_at.tzinfo, dt_tz.utc)

        # Sync 2: simulate Kipps 10-message truncation dropping earlier messages, plus a STOP
        wamid_stop = "wamid.HBgMOTE5MDAwMDAwMDAxFQIAERgSU1RPUDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDA="
        payload_2 = _kipps_conv_payload([
            _kipps_thread(self.cust_digits, [
                _kipps_msg(400015, wamid_stop, "user", "STOP", "2026-12-22T19:09:30.000000"),
            ], has_more=True),
        ])
        ctx3, err3 = kipps_evidence.resolve_live_caller_context(
            fetcher=lambda agent_uuid: payload_2, now=self.now + timedelta(seconds=10)
        )
        self.assertIsNone(err3)
        # Earlier messages retained durably despite 10-message window rollover
        self.assertEqual(ProviderInboundMessage.objects.filter(conversation=ctx).count(), 4)
        # Customer suppressed immediately by STOP
        self.assertIsNotNone(Customer.objects.get(pk=self.j.deal.customer_id).opted_out_at)
        # Confirmation now refused because a later STOP withdrew it!
        matched_after_stop, reason_after_stop = kipps_evidence.find_verified_live_confirmation(
            ctx,
            reference="Q-TEST-v2",
            after_record_id=400002,
            after_time=datetime(2026, 12, 22, 19, 7, 0, tzinfo=dt_tz.utc),
            now=self.now + timedelta(seconds=10),
        )
        self.assertIsNone(matched_after_stop)
        self.assertEqual(reason_after_stop, "withdrawn_by_later_stop_or_decline")


class KippsIngressNormalizationTests(TestCase):
    def test_optional_non_string_empty_strings_normalized_only_for_live_preserving_semantics(self):
        from recovery.views import _normalize_kipps_live_payload

        # 1. find_alternatives: requirements="" treated as omitted; nested optional non-string "" omitted;
        # explicit False, 0, and [] MUST be preserved!
        raw = {
            "source_event_ref": "EVT-1",
            "requirements": {
                "fulfilment": "delivery",
                "budget_paise": 5400000,
                "budget_includes_delivery": "",
                "min_ram_gb": "",
                "min_storage_gb": 0,
                "owned_roles": ["monitor"],
                "permitted_substitution_roles": [],
                "preferences": "",
            },
        }
        norm = _normalize_kipps_live_payload("find_alternatives", raw)
        self.assertEqual(norm["source_event_ref"], "EVT-1")
        req = norm["requirements"]
        self.assertNotIn("budget_includes_delivery", req)
        self.assertNotIn("min_ram_gb", req)
        self.assertNotIn("preferences", req)
        self.assertEqual(req["min_storage_gb"], 0)  # 0 preserved so validator rejects it honestly
        self.assertEqual(req["permitted_substitution_roles"], [])  # [] preserved ("no substitutions")!

        # Confirmation call where Kipps sends requirements=""
        confirm_norm = _normalize_kipps_live_payload("find_alternatives", {"source_event_ref": "EVT-2", "requirements": ""})
        self.assertNotIn("requirements", confirm_norm)

        # Explicit False preserved
        false_norm = _normalize_kipps_live_payload("find_alternatives", {
            "source_event_ref": "EVT-3",
            "requirements": {"fulfilment": "delivery", "budget_includes_delivery": False},
        })
        self.assertIs(false_norm["requirements"]["budget_includes_delivery"], False)

        # Required fields with "" are NEVER stripped (fail closed in validator)
        bad_req = _normalize_kipps_live_payload("find_alternatives", {
            "source_event_ref": "",
            "requirements": {"fulfilment": ""},
        })
        self.assertEqual(bad_req["source_event_ref"], "")
        self.assertEqual(bad_req["requirements"]["fulfilment"], "")

        # escalate_deal: constraints="" omitted; nested optional non-string "" omitted; required reason="" preserved
        esc = _normalize_kipps_live_payload("escalate_deal", {
            "reason": "",
            "summary": "",
            "constraints": {"budget_paise": "", "ram_min_gb": "", "fulfilment": "delivery"},
        })
        self.assertEqual(esc["reason"], "")
        self.assertNotIn("budget_paise", esc["constraints"])
        self.assertNotIn("ram_min_gb", esc["constraints"])
        self.assertEqual(esc["constraints"]["fulfilment"], "delivery")

    @override_settings(INTEGRATION_SIMULATOR_SECRET=SIM_SECRET, INTEGRATION_LIVE_SECRET=LIVE_SECRET)
    def test_simulator_credential_does_not_apply_live_empty_string_normalization(self):
        j = Journey()
        client = Client()
        r = client.post(
            "/api/v1/kipps/find_alternatives",
            data=json.dumps({
                "source_event_ref": "EVT-SIM-STRICT",
                "requirements": {"fulfilment": "delivery", "budget_includes_delivery": ""},
            }),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {SIM_SECRET}",
            HTTP_X_DEALRESCUE_SIMULATED_CONVERSATION=j.conv.reference,
        )
        # Simulator strict contract preserved: empty string for boolean fails closed (400)
        self.assertEqual(r.status_code, 400)


class TemplateMappingAndKippsTransportTests(TestCase):
    def setUp(self):
        self.j = Journey()
        self.quote = self.j.offer()

    def test_template_params_match_verified_kipps_fields_and_contain_no_forbidden_chars(self):
        orig = Quote.objects.get(deal=self.j.deal, kind=Quote.Kind.ORIGINAL)
        outreach_p = kipps_evidence.outreach_template_params(self.j.deal, orig)
        self.assertEqual(sorted(outreach_p.keys()), ["body_1", "body_2", "body_3", "body_4"])

        brief = self.j.deal.requirement_sets.order_by("-revision").first()
        brief_p = kipps_evidence.brief_template_params(brief)
        self.assertEqual(sorted(brief_p.keys()), ["body_1", "body_2", "body_3", "body_4", "body_5", "body_6"])
        self.assertEqual(brief_p["body_1"], brief.reference)
        self.assertEqual(brief_p["body_6"], brief.reference)

        offer_p = kipps_evidence.offer_template_params(self.quote)
        self.assertEqual(sorted(offer_p.keys()), ["body_1", "body_2", "body_3", "body_4", "body_5", "body_6", "body_7"])
        self.assertEqual(offer_p["body_1"], self.quote.reference)
        self.assertEqual(offer_p["body_7"], self.quote.reference)
        self.assertIn("53,750.00", offer_p["body_5"])

        for name, params in (
            ("dealrescue_recovery_outreach_v1", outreach_p),
            ("dealrescue_requirement_brief_v1", brief_p),
            ("dealrescue_offer_terms_v1", offer_p),
        ):
            for k, v in params.items():
                self.assertIsInstance(v, str)
                self.assertTrue(v.strip(), f"{name}.{k} empty")
                self.assertNotIn("\n", v, f"{name}.{k} has newline")
                self.assertNotIn("\r", v, f"{name}.{k} has CR")
                self.assertNotIn("\t", v, f"{name}.{k} has tab")
                self.assertNotIn("     ", v, f"{name}.{k} has >4 spaces")
            rendered = kipps_evidence.render_template_body(name, params)
            self.assertLessEqual(len(rendered), 1024, f"{name} exceeds Meta 1024-char limit")

    def test_kipps_transport_fails_closed_when_live_mode_disabled(self):
        t = KippsTransport()
        msg = OutreachMessage(
            attempt_key=str(uuid.uuid4()), to_phone=self.j.deal.customer.phone_e164,
            template="dealrescue_recovery_outreach_v1", body="test", deal_id=self.j.deal.pk,
            customer_id=self.j.deal.customer_id,
        )
        with self.assertRaises(ProviderUnavailable):
            t.send_initial_outreach(msg)

    @override_settings(LIVE_MODE_ENABLED=True)
    def test_kipps_transport_send_reconciliation_and_honest_handoff(self):
        from recovery.models import ProviderConversation, ProviderOutboundMessage

        now = datetime(2026, 12, 22, 19, 10, 0, tzinfo=dt_tz.utc)
        conv = ProviderConversation.objects.create(
            provider="kipps", provider_account=ORG_UUID, agent_id=AGENT_UUID,
            business_number=BIZ_PHONE, customer_phone=self.j.deal.customer.phone_e164,
            deal=self.j.deal, customer=self.j.deal.customer, created_at=now,
        )
        offer_p = kipps_evidence.offer_template_params(self.quote)
        rendered = kipps_evidence.render_template_body("dealrescue_offer_terms_v1", offer_p)
        akey = str(uuid.uuid4())
        msg = OutreachMessage(
            attempt_key=akey, to_phone=self.j.deal.customer.phone_e164,
            template="dealrescue_offer_terms_v1", body=rendered,
            deal_id=self.j.deal.pk, customer_id=self.j.deal.customer_id,
            meta={"parameters": offer_p},
        )

        # Mock send_template returning accepted with wamid
        wamid_sent = "wamid.HBgMOTE5MDAwMDAwMDAxFQIAERgSU0VOVF9PRkZFUl8wMDAwMDAwMDAwMDAwMDAwMDAwMDA="
        fake_http = mock.MagicMock()
        fake_post_resp = mock.MagicMock(status_code=200, headers={"content-type": "application/json"})
        fake_post_resp.json.return_value = {"status": "success", "message_id": wamid_sent}
        fake_http.post.return_value = fake_post_resp

        t = KippsTransport(api_key="TEST-ONLY-key", org_id=ORG_UUID, agent_uuid=AGENT_UUID,
                           business_number=BIZ_PHONE, http_client=fake_http)
        res = t.send_offer(msg)
        self.assertEqual(res.outcome, "accepted")
        self.assertEqual(res.provider_message_id, wamid_sent)
        out_row = ProviderOutboundMessage.objects.get(attempt_key=akey)
        self.assertEqual(out_row.delivery_status, "sent")

        # Lookup when Kipps still says "sent" -> MUST stay "pending" (never delivered!)
        cust_digits = self.j.deal.customer.phone_e164.lstrip("+")
        fake_get_sent = mock.MagicMock(status_code=200, headers={"content-type": "application/json"})
        fake_get_sent.json.return_value = _kipps_conv_payload([
            _kipps_thread(cust_digits, [
                _kipps_msg(500001, wamid_sent, "assistant", rendered, "2026-12-22T19:10:02.000000",
                           delivery_status="sent"),
            ])
        ])
        fake_http.get.return_value = fake_get_sent
        lk_sent = t.lookup(akey)
        self.assertTrue(lk_sent.found)
        self.assertEqual(lk_sent.delivery, "pending")

        # Lookup when Kipps says "read" but body text does NOT match rendered_body -> MUST stay "pending"!
        fake_get_mismatch = mock.MagicMock(status_code=200, headers={"content-type": "application/json"})
        fake_get_mismatch.json.return_value = _kipps_conv_payload([
            _kipps_thread(cust_digits, [
                _kipps_msg(500001, wamid_sent, "assistant", "TAMPERED PRICE Rs 100", "2026-12-22T19:10:02.000000",
                           delivery_status="read", delivered_at=None),
            ])
        ])
        fake_http.get.return_value = fake_get_mismatch
        lk_mismatch = t.lookup(akey)
        self.assertTrue(lk_mismatch.found)
        self.assertEqual(lk_mismatch.delivery, "pending")

        # Lookup when Kipps says "delivery_failed" -> "failed"
        fake_get_failed = mock.MagicMock(status_code=200, headers={"content-type": "application/json"})
        fake_get_failed.json.return_value = _kipps_conv_payload([
            _kipps_thread(cust_digits, [
                _kipps_msg(500001, wamid_sent, "assistant", rendered, "2026-12-22T19:10:02.000000",
                           delivery_status="delivery_failed", error_message="131026 Message undeliverable"),
            ])
        ])
        fake_http.get.return_value = fake_get_failed
        lk_failed = t.lookup(akey)
        self.assertTrue(lk_failed.found)
        self.assertEqual(lk_failed.delivery, "failed")

        # Lookup when Kipps says "read" with delivered_at=None AND exact matching body -> "delivered"!
        fake_get_read = mock.MagicMock(status_code=200, headers={"content-type": "application/json"})
        fake_get_read.json.return_value = _kipps_conv_payload([
            _kipps_thread(cust_digits, [
                _kipps_msg(500001, wamid_sent, "assistant", rendered, "2026-12-22T19:10:02.000000",
                           delivery_status="read", delivered_at=None),
            ])
        ])
        fake_http.get.return_value = fake_get_read
        lk_read = t.lookup(akey)
        self.assertTrue(lk_read.found)
        self.assertEqual(lk_read.delivery, "delivered")

        # Handoff: manual_reply_enabled=False -> honest "uncertain", manual_reply_enabled=True -> "confirmed"
        case = EscalationCase.objects.create(
            reference="CASE-STAGE7-1", deal=self.j.deal, customer=self.j.deal.customer,
            reason=EscalationReason.PRICE_CONCESSION, summary="test", source="agent_function",
            created_at=now, updated_at=now,
        )
        self.assertEqual(t.request_handoff(case).status, "uncertain")
        fake_get_paused = mock.MagicMock(status_code=200, headers={"content-type": "application/json"})
        fake_get_paused.json.return_value = _kipps_conv_payload([
            _kipps_thread(cust_digits, [], manual_reply_enabled=True)
        ])
        fake_http.get.return_value = fake_get_paused
        self.assertEqual(t.request_handoff(case).status, "confirmed")


class PublicUrlIsolationTests(TestCase):
    @override_settings(ROOT_URLCONF="config.urls_kipps_public", INTEGRATION_LIVE_SECRET=LIVE_SECRET)
    def test_public_urlconf_exposes_only_seven_kipps_routes(self):
        client = Client()
        for blocked in ("/admin/", "/dashboard/", "/accounts/login/", "/accounts/logout/"):
            self.assertEqual(client.get(blocked).status_code, 404, f"{blocked} leaked on public urlconf")
        r = client.post("/api/v1/kipps/get_deal_context", data="{}", content_type="application/json")
        self.assertEqual(r.status_code, 401)

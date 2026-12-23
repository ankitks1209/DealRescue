"""M2: Kipps-facing function endpoints (get_deal_context, escalate_deal,
close_recovery) with SIMULATED trusted context only.

The live credential authenticates a caller, but with M1-K unqualified it can
never resolve customer context, so every live call is refused.
"""
import json

from django.test import TestCase, override_settings

from recovery.models import (
    Customer, Deal, DealStatus, EscalationCase, SimulatedConversation, SimulatedInboundMessage,
)
from recovery.services import dispatch
from recovery.tests.helpers import DAY, M2_NOW, m2_deal

SIM = "TEST-ONLY-simulator-secret-0123456789"
LIVE = "TEST-ONLY-live-secret-0123456789abcd"
BASE = "/api/v1/kipps/"


@override_settings(INTEGRATION_SIMULATOR_SECRET=SIM, INTEGRATION_LIVE_SECRET=LIVE)
class Api(TestCase):
    def setUp(self):
        self.deal = m2_deal(M2_NOW - DAY)
        dispatch.run_cycle(now=M2_NOW)  # simulated outreach creates the simulated conversation
        self.conv = SimulatedConversation.objects.get(deal=self.deal)
        self.other = m2_deal(M2_NOW - DAY)
        dispatch.run_cycle(now=M2_NOW)
        self.other_conv = SimulatedConversation.objects.get(deal=self.other)

    def call(self, fn, body=None, token=SIM, conv=None, raw=None, content_type="application/json", method="post"):
        headers = {}
        if token:
            headers["HTTP_AUTHORIZATION"] = "Bearer %s" % token
        if conv is not False:
            headers["HTTP_X_DEALRESCUE_SIMULATED_CONVERSATION"] = (conv or self.conv).reference
        if method == "get":
            return self.client.get(BASE + fn, **headers)
        data = raw if raw is not None else json.dumps(body if body is not None else {})
        return self.client.post(BASE + fn, data=data, content_type=content_type, **headers)

    def inbound(self, text, author="customer", conv=None):
        conv = conv or self.conv
        return SimulatedInboundMessage.objects.create(
            reference="SIM-IN-%d" % SimulatedInboundMessage.objects.count(), conversation=conv, author=author,
            text=text, received_at=M2_NOW)

    # --- authentication and trust boundary --------------------------------
    def test_missing_or_wrong_credential_is_401(self):
        for token in (None, "wrong", SIM + "x", ""):
            with self.subTest(token=token):
                r = self.call("get_deal_context", token=token)
                self.assertEqual(r.status_code, 401)
                self.assertEqual(r.json()["code"], "UNAUTHENTICATED")

    def test_live_credential_cannot_resolve_context_while_unqualified(self):
        r = self.call("get_deal_context", token=LIVE)
        self.assertEqual(r.status_code, 403)
        self.assertNotIn(self.deal.reference, r.content.decode())

    def test_unknown_or_missing_conversation_is_403_without_leak(self):
        r1 = self.call("get_deal_context", conv=False)
        r2 = self.client.post(BASE + "get_deal_context", data="{}", content_type="application/json",
                              HTTP_AUTHORIZATION="Bearer " + SIM, HTTP_X_DEALRESCUE_SIMULATED_CONVERSATION="SIM-CONV-x")
        self.assertEqual((r1.status_code, r2.status_code), (403, 403))
        self.assertEqual(r1.json()["code"], r2.json()["code"])

    def test_model_supplied_identity_fields_are_rejected(self):
        for field in ("deal_reference", "phone", "customer_id", "conversation"):
            with self.subTest(field=field):
                r = self.call("get_deal_context", {field: self.other.reference})
                self.assertEqual(r.status_code, 400)

    @override_settings(INTEGRATION_SIMULATOR_SECRET="")
    def test_unconfigured_secret_fails_closed(self):
        self.assertEqual(self.call("get_deal_context", token="").status_code, 401)
        self.assertEqual(self.call("get_deal_context", token="Bearer").status_code, 401)

    # --- request validation ----------------------------------------------
    def test_only_json_post(self):
        self.assertEqual(self.call("get_deal_context", method="get").status_code, 405)
        self.assertEqual(self.call("get_deal_context", raw="x=1", content_type="text/plain").status_code, 415)
        self.assertEqual(self.call("get_deal_context", raw="[1]").status_code, 400)
        self.assertEqual(self.call("get_deal_context", raw="{bad").status_code, 400)
        self.assertEqual(self.call("get_deal_context", raw=json.dumps({"x": "y" * 17000})).status_code, 413)

    def test_no_trailing_slash_redirect(self):
        r = self.client.post(BASE + "get_deal_context/", data="{}", content_type="application/json",
                             HTTP_AUTHORIZATION="Bearer " + SIM)
        self.assertEqual(r.status_code, 404)

    # --- get_deal_context -------------------------------------------------
    def test_context_returns_only_bound_deal_public_fields(self):
        r = self.call("get_deal_context")
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual((body["outcome"], body["code"], body["simulated"]), ("ok", "OK", True))
        data = body["data"]
        self.assertEqual(data["deal_reference"], self.deal.reference)
        self.assertEqual(data["original_quote"]["total_payable_paise"], 6_500_000)
        text = r.content.decode()
        for private in ("cost", "margin", "phone", self.deal.customer.phone_e164, self.other.reference):
            self.assertNotIn(private, text)
        other = self.call("get_deal_context", conv=self.other_conv).json()["data"]
        self.assertEqual(other["deal_reference"], self.other.reference)

    # --- escalate_deal ----------------------------------------------------
    def test_escalate_creates_case_stops_automation_and_is_idempotent(self):
        body = {"reason": "price_concession", "summary": "Customer wants INR 54,000 delivered",
                "constraints": {"budget_paise": 5_400_000, "ram_min_gb": 16, "fulfilment": "delivery"}}
        r1 = self.call("escalate_deal", body)
        r2 = self.call("escalate_deal", body)
        self.assertEqual((r1.status_code, r2.status_code), (200, 200))
        d1, d2 = r1.json()["data"], r2.json()["data"]
        self.assertEqual(r1.json()["code"], "ESCALATED")
        self.assertEqual(d1["case_reference"], d2["case_reference"])
        self.assertEqual((d1["handoff_status"], d1["handoff_simulated"]), ("simulated", True))
        self.assertEqual(EscalationCase.objects.filter(deal=self.deal).count(), 1)
        case = EscalationCase.objects.get(deal=self.deal)
        self.assertEqual(case.constraints["budget_paise"], 5_400_000)
        self.assertEqual(case.source, "agent_function")
        self.assertEqual(Deal.objects.get(pk=self.deal.pk).status, DealStatus.ESCALATED)
        self.assertEqual(Deal.objects.get(pk=self.other.pk).status, DealStatus.RECOVERY_ACTIVE)

    def test_escalate_rejects_bad_input(self):
        for body in ({}, {"reason": "dispatch_failed"}, {"reason": "nope"},
                     {"reason": "other", "summary": "x" * 1001},
                     {"reason": "other", "constraints": {"discount": 10}},
                     {"reason": "other", "constraints": {"budget_paise": -5}},
                     {"reason": "other", "constraints": {"budget_paise": True}},
                     {"reason": "other", "constraints": {"destination_pin": "12345"}},
                     {"reason": "other", "extra": 1}):
            with self.subTest(body=body):
                self.assertEqual(self.call("escalate_deal", body).status_code, 400)
        self.assertFalse(EscalationCase.objects.exists())

    # --- close_recovery ---------------------------------------------------
    def test_opt_out_requires_customer_authored_event_in_bound_conversation(self):
        agent = self.inbound("STOP", author="agent")
        foreign = self.inbound("STOP", conv=self.other_conv)
        for ref in (agent.reference, foreign.reference, "SIM-IN-unknown"):
            with self.subTest(ref=ref):
                r = self.call("close_recovery", {"kind": "opt_out", "customer_event_ref": ref})
                self.assertEqual(r.status_code, 403)
        self.assertIsNone(Customer.objects.get(pk=self.deal.customer_id).opted_out_at)
        stop = self.inbound("STOP")
        r = self.call("close_recovery", {"kind": "opt_out", "customer_event_ref": stop.reference})
        self.assertEqual((r.status_code, r.json()["code"]), (200, "OPTED_OUT"))
        self.assertIsNotNone(Customer.objects.get(pk=self.deal.customer_id).opted_out_at)
        self.assertEqual(Deal.objects.get(pk=self.deal.pk).status, DealStatus.OPTED_OUT)
        self.assertIsNone(Customer.objects.get(pk=self.other.customer_id).opted_out_at)

    def test_decline_closes_only_bound_deal(self):
        msg = self.inbound("No thanks, not buying")
        r = self.call("close_recovery", {"kind": "decline", "customer_event_ref": msg.reference})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(Deal.objects.get(pk=self.deal.pk).status, DealStatus.DECLINED)
        self.assertIsNone(Customer.objects.get(pk=self.deal.customer_id).opted_out_at)
        self.assertEqual(Deal.objects.get(pk=self.other.pk).status, DealStatus.RECOVERY_ACTIVE)

    def test_close_rejects_bad_input(self):
        for body in ({}, {"kind": "cancel_order", "customer_event_ref": "x"}, {"kind": "opt_out"},
                     {"kind": "opt_out", "customer_event_ref": 5}):
            with self.subTest(body=body):
                self.assertEqual(self.call("close_recovery", body).status_code, 400)

    # --- rate limits --------------------------------------------------------
    @override_settings(CONVERSATION_RATE_PER_MINUTE=2)
    def test_rate_limit_preserves_opt_out_path(self):
        self.call("get_deal_context")
        self.call("get_deal_context")
        self.assertEqual(self.call("get_deal_context").status_code, 429)
        stop = self.inbound("STOP")
        r = self.call("close_recovery", {"kind": "opt_out", "customer_event_ref": stop.reference})
        self.assertEqual(r.status_code, 200)

    @override_settings(CONVERSATION_RATE_PER_MINUTE=2)
    def test_rate_exemption_requires_a_verified_customer_event(self):
        """M2-F3: an unverified opt_out claim does not bypass the limit."""
        agent = self.inbound("STOP", author="agent")
        foreign = self.inbound("STOP", conv=self.other_conv)
        self.call("get_deal_context")
        self.call("get_deal_context")
        self.assertEqual(self.call("get_deal_context").status_code, 429)
        forged = ("SIM-IN-forged", agent.reference, foreign.reference, "x" * 49, "", 5)
        for ref in forged:
            with self.subTest(ref=ref):
                r = self.call("close_recovery", {"kind": "opt_out", "customer_event_ref": ref})
                self.assertEqual((r.status_code, r.json()["code"]), (429, "RATE_LIMITED"))
        # Corrected expectation (consent-integrity closure, 2026-12-20): the
        # earlier assertion ("decline is never exempt"; customer not opted
        # out) enshrined leaving a genuine STOP unhonored when the model sent
        # the wrong kind above the limit. Now the STOP is processed and
        # honored; the decline request is refused (409), not applied.
        stop = self.inbound("STOP")
        r = self.call("close_recovery", {"kind": "decline", "customer_event_ref": stop.reference})
        self.assertEqual((r.status_code, r.json()["code"]), (409, "ACTION_MISMATCH"))
        self.assertIsNotNone(Customer.objects.get(pk=self.deal.customer_id).opted_out_at)
        self.assertNotEqual(Deal.objects.get(pk=self.deal.pk).status, DealStatus.DECLINED)
        r = self.call("close_recovery", {"kind": "opt_out", "customer_event_ref": stop.reference})
        self.assertEqual((r.status_code, r.json()["code"]), (200, "OPTED_OUT"))

"""M2 final corrections P1/P2: the backend decides which stop action a
customer message authorizes, and event references are validated before any
lookup.

The requested ``kind`` is an untrusted hint from the model. The customer's
own simulated inbound message decides:
  * an unambiguous STOP instruction authorizes customer-wide opt-out only;
  * an unambiguous deal decline authorizes closing that deal only;
  * anything else (ordinary inquiry, ambiguous text) authorizes nothing.
A request is processed only when the hint equals the determined action. The
same determination decides the rate-limit exemption. Accepted evidence is
consumed once; an exact retry returns the same outcome without new effects.

Everything goes through the HTTP endpoint (simulated transport only).
"""
import json

from django.test import TestCase, TransactionTestCase, override_settings

from recovery.models import (
    BusinessEvent, ConsentRecord, Customer, Deal, DealStatus, SimulatedConversation, SimulatedInboundMessage,
)
from recovery.services import _hooks, dispatch
from recovery.tests.helpers import DAY, M2_NOW, m2_deal
from recovery.tests.test_m2_concurrency import Gate, Runner, wait_for_lock_waiter

SIM = "TEST-ONLY-simulator-secret-0123456789"
BASE = "/api/v1/kipps/"

STOP_TEXTS = ("STOP", "stop", "Stop.", "Unsubscribe", "Please stop messaging me", "Opt out", "No thanks. STOP")
DECLINE_TEXTS = ("No thanks, not buying", "Not interested", "I'm not interested, thank you", "No thank you")
ORDINARY_TEXTS = ("What is the delivery date?", "Can you do 52,000?", "Is the GPU included?", "ok")
AMBIGUOUS_TEXTS = ("Don't stop", "How do I stop these messages?", "stop sending the old quote, send the new one",
                   "not sure", "no", "STOP!!! wrong number", "maybe not interested", "रुको")


class StopApi:
    def setUp(self):
        self.deal = m2_deal(M2_NOW - DAY)
        dispatch.run_cycle(now=M2_NOW)
        self.conv = SimulatedConversation.objects.get(deal=self.deal)
        self.customer_id = self.deal.customer_id
        self.seq = 0

    def call(self, body, conv=None, raw=None):
        headers = {"HTTP_AUTHORIZATION": "Bearer %s" % SIM,
                   "HTTP_X_DEALRESCUE_SIMULATED_CONVERSATION": conv if isinstance(conv, str)
                   else (conv or self.conv).reference}
        data = raw if raw is not None else json.dumps(body)
        return self.client.post(BASE + "close_recovery", data=data, content_type="application/json", **headers)

    def inbound(self, text, author="customer", conv=None):
        # Corrected fixture (contract consistency closure, 2026-12-20): a
        # current message records the consent basis it was received under,
        # as intake does (migration 0018). Rows without it are historical
        # legacy evidence; these tests passed with such rows only because
        # suppression was wrongly taken as proof that historical evidence
        # was current. Stored unprocessed so the API call decides.
        from recovery.services.stop_intent import latest_opt_in_id

        self.seq += 1
        conv = conv or self.conv
        return SimulatedInboundMessage.objects.create(
            reference="STOPAUTH-%d-%d" % (self.deal.pk, self.seq), conversation=conv, author=author,
            text=text, received_at=M2_NOW, consent_basis=latest_opt_in_id(conv.customer_id))

    def state(self):
        customer = Customer.objects.get(pk=self.customer_id)
        return {
            "opted_out": customer.opted_out_at is not None,
            "deals": dict(Deal.objects.filter(customer_id=self.customer_id).values_list("reference", "status")),
            "consent_opt_out": ConsentRecord.objects.filter(customer_id=self.customer_id, kind="opt_out").count(),
            "events": BusinessEvent.objects.filter(customer_id=self.customer_id).count(),
        }


@override_settings(INTEGRATION_SIMULATOR_SECRET=SIM)
class AuthoritativeStopIntent(StopApi, TestCase):
    def test_genuine_stop_suppresses_the_customer_and_all_open_deals(self):
        second = m2_deal(M2_NOW - DAY, phone=Customer.objects.get(pk=self.customer_id).phone_e164)
        for text in STOP_TEXTS:
            with self.subTest(text=text):
                msg = self.inbound(text)
                self.assertEqual(self.call({"kind": "opt_out", "customer_event_ref": msg.reference}).status_code, 200)
        self.assertTrue(self.state()["opted_out"])
        self.assertEqual(Deal.objects.get(pk=self.deal.pk).status, DealStatus.OPTED_OUT)
        self.assertEqual(Deal.objects.get(pk=second.pk).status, DealStatus.OPTED_OUT)

    def test_genuine_decline_closes_only_its_deal(self):
        second = m2_deal(M2_NOW - DAY, phone=Customer.objects.get(pk=self.customer_id).phone_e164)
        msg = self.inbound("No thanks, not buying")
        r = self.call({"kind": "decline", "customer_event_ref": msg.reference})
        self.assertEqual((r.status_code, r.json()["code"]), (200, "OK"))
        self.assertEqual(Deal.objects.get(pk=self.deal.pk).status, DealStatus.DECLINED)
        self.assertEqual(Deal.objects.get(pk=second.pk).status, DealStatus.ISSUED)
        self.assertFalse(self.state()["opted_out"])

    def test_each_decline_phrase_is_a_decline(self):
        for text in DECLINE_TEXTS:
            with self.subTest(text=text):
                msg = self.inbound(text)
                r = self.call({"kind": "decline", "customer_event_ref": msg.reference})
                self.assertEqual(r.status_code, 200, r.content)

    def assert_refused_without_mutation(self, kind, texts, status):
        before = self.state()
        for text in texts:
            with self.subTest(kind=kind, text=text):
                msg = self.inbound(text)
                r = self.call({"kind": kind, "customer_event_ref": msg.reference})
                self.assertEqual(r.status_code, status, r.content)
                self.assertEqual(self.state(), before)

    def test_ordinary_inquiry_submitted_as_opt_out_is_refused(self):
        self.assert_refused_without_mutation("opt_out", ORDINARY_TEXTS, 422)

    def test_ordinary_inquiry_submitted_as_decline_is_refused(self):
        self.assert_refused_without_mutation("decline", ORDINARY_TEXTS, 422)

    def test_decline_submitted_as_opt_out_cannot_suppress_the_customer(self):
        self.assert_refused_without_mutation("opt_out", DECLINE_TEXTS, 409)

    def test_stop_submitted_as_decline_cannot_weaken_the_stop(self):
        # Corrected expectation (consent-integrity closure, 2026-12-20): the
        # request is still refused (409) and no decline is applied, but the
        # genuine STOP is now honored instead of being left unapplied.
        for n, text in enumerate(STOP_TEXTS, start=1):
            with self.subTest(text=text):
                r = self.call({"kind": "decline", "customer_event_ref": self.inbound(text).reference})
                self.assertEqual((r.status_code, r.json()["code"]), (409, "ACTION_MISMATCH"))
                self.assertEqual(r.json()["data"]["evidence_action"], "opt_out")
                self.assertTrue(r.json()["data"]["stop_honored"])
                state = self.state()
                self.assertTrue(state["opted_out"])
                self.assertEqual(Deal.objects.get(pk=self.deal.pk).status, DealStatus.OPTED_OUT)
                # Corrected expectation (two-mechanism closure, 2026-12-20): each distinct STOP message is a distinct withdrawal decision and advances consent authority (one opt-out record and event each), even while suppressed; redelivery of the same message still adds nothing.
                self.assertEqual(state["consent_opt_out"], n)
        self.assertFalse(BusinessEvent.objects.filter(deal=self.deal, kind="deal.declined").exists())

    def test_ambiguous_evidence_is_refused_for_either_action(self):
        self.assert_refused_without_mutation("opt_out", AMBIGUOUS_TEXTS, 422)
        self.assert_refused_without_mutation("decline", AMBIGUOUS_TEXTS, 422)

    def test_conflicting_reuse_of_accepted_evidence_is_refused(self):
        decline = self.inbound("Not interested")
        self.assertEqual(self.call({"kind": "decline", "customer_event_ref": decline.reference}).status_code, 200)
        before = self.state()
        self.assertEqual(self.call({"kind": "opt_out", "customer_event_ref": decline.reference}).status_code, 409)
        self.assertEqual(self.state(), before)
        stop = self.inbound("STOP")
        self.assertEqual(self.call({"kind": "opt_out", "customer_event_ref": stop.reference}).status_code, 200)
        before = self.state()
        self.assertEqual(self.call({"kind": "decline", "customer_event_ref": stop.reference}).status_code, 409)
        self.assertEqual(self.state(), before)

    def test_exact_retry_returns_the_same_outcome_without_new_effects(self):
        stop = self.inbound("STOP")
        first = self.call({"kind": "opt_out", "customer_event_ref": stop.reference})
        after_first = self.state()
        second = self.call({"kind": "opt_out", "customer_event_ref": stop.reference})
        self.assertEqual((first.status_code, first.json()["code"]), (200, "OPTED_OUT"))
        self.assertEqual((second.status_code, second.json()["code"]), (200, "OPTED_OUT"))
        self.assertEqual(self.state(), after_first)
        self.assertEqual(after_first["consent_opt_out"], 1)
        decline_deal = m2_deal(M2_NOW - DAY)
        dispatch.run_cycle(now=M2_NOW + DAY)
        conv = SimulatedConversation.objects.get(deal=decline_deal)
        msg = self.inbound("No thanks", conv=conv)
        for _ in range(2):
            r = self.call({"kind": "decline", "customer_event_ref": msg.reference}, conv=conv)
            self.assertEqual((r.status_code, r.json()["code"]), (200, "OK"))
        self.assertEqual(BusinessEvent.objects.filter(deal=decline_deal, kind="deal.declined").count(), 1)

    def test_replayed_stop_does_not_suppress_again_after_consent_was_restored(self):
        stop = self.inbound("STOP")
        self.assertEqual(self.call({"kind": "opt_out", "customer_event_ref": stop.reference}).status_code, 200)
        # Retailer records a fresh opt-in later (the customer asked to be contacted again).
        Customer.objects.filter(pk=self.customer_id).update(opted_out_at=None)
        ConsentRecord.objects.create(customer_id=self.customer_id, kind="opt_in", source="staff",
                                     evidence_ref="TEST-ONLY renewed consent", recorded_at=M2_NOW + DAY)
        before = self.state()
        r = self.call({"kind": "opt_out", "customer_event_ref": stop.reference})
        self.assertEqual((r.status_code, r.json()["code"]), (200, "OPTED_OUT"))
        self.assertEqual(self.state(), before, "a replayed STOP produced new consent or audit effects")


@override_settings(INTEGRATION_SIMULATOR_SECRET=SIM, CONVERSATION_RATE_PER_MINUTE=2, INTEGRATION_RATE_PER_MINUTE=1000)
class StopAboveConversationLimit(StopApi, TestCase):
    def exhaust(self):
        for _ in range(3):
            self.call({"kind": "decline", "customer_event_ref": "STOPAUTH-unknown"})
        self.assertEqual(self.call({"kind": "decline", "customer_event_ref": "STOPAUTH-unknown"}).status_code, 429)

    def test_genuine_stop_succeeds_above_the_conversation_limit(self):
        self.exhaust()
        r = self.call({"kind": "opt_out", "customer_event_ref": self.inbound("STOP").reference})
        self.assertEqual((r.status_code, r.json()["code"]), (200, "OPTED_OUT"))

    def test_unverified_instructions_remain_rate_limited(self):
        self.exhaust()
        before = self.state()
        for kind, text in [("opt_out", t) for t in ORDINARY_TEXTS + AMBIGUOUS_TEXTS + DECLINE_TEXTS] + \
                          [("decline", t) for t in DECLINE_TEXTS]:
            with self.subTest(kind=kind, text=text):
                r = self.call({"kind": kind, "customer_event_ref": self.inbound(text).reference})
                self.assertEqual((r.status_code, r.json()["code"]), (429, "RATE_LIMITED"))
        self.assertEqual(self.state(), before)
        # Corrected expectation (consent-integrity closure, 2026-12-20): a
        # genuine STOP is processed above the limit whatever kind is
        # requested; the wrong kind is refused, the STOP is honored.
        r = self.call({"kind": "decline", "customer_event_ref": self.inbound("STOP").reference})
        self.assertEqual((r.status_code, r.json()["code"]), (409, "ACTION_MISMATCH"))
        self.assertTrue(self.state()["opted_out"])


@override_settings(INTEGRATION_SIMULATOR_SECRET=SIM, INTEGRATION_RATE_PER_MINUTE=2, CONVERSATION_RATE_PER_MINUTE=1000)
class StopAboveIntegrationLimit(StopApi, TestCase):
    def test_genuine_stop_succeeds_above_the_integration_limit(self):
        for _ in range(3):
            self.call({"kind": "decline", "customer_event_ref": "STOPAUTH-unknown"})
        self.assertEqual(self.call({"kind": "decline", "customer_event_ref": "STOPAUTH-unknown"}).status_code, 429)
        r = self.call({"kind": "opt_out", "customer_event_ref": self.inbound("Unsubscribe").reference})
        self.assertEqual((r.status_code, r.json()["code"]), (200, "OPTED_OUT"))
        r = self.call({"kind": "opt_out", "customer_event_ref": self.inbound("What is the price?").reference})
        self.assertEqual(r.status_code, 429)


# References a database or the reference contract cannot accept. Built as raw
# JSON so lone surrogates survive the client and reach the server.
BAD_REF_JSON = {
    "missing": '{"kind": "opt_out"}',
    "null": '{"kind": "opt_out", "customer_event_ref": null}',
    "empty": '{"kind": "opt_out", "customer_event_ref": ""}',
    "blank": '{"kind": "opt_out", "customer_event_ref": "   "}',
    "int": '{"kind": "opt_out", "customer_event_ref": 5}',
    "bool": '{"kind": "opt_out", "customer_event_ref": true}',
    "list": '{"kind": "opt_out", "customer_event_ref": ["SIM-IN-1"]}',
    "object": '{"kind": "opt_out", "customer_event_ref": {"ref": "SIM-IN-1"}}',
    "overlong": '{"kind": "opt_out", "customer_event_ref": "%s"}' % ("A" * 49),
    "nul": '{"kind": "opt_out", "customer_event_ref": "SIM-IN-\\u0000-1"}',
    "lone high surrogate": '{"kind": "opt_out", "customer_event_ref": "SIM-\\ud800"}',
    "lone low surrogate": '{"kind": "opt_out", "customer_event_ref": "\\udfff"}',
    "non-ascii": '{"kind": "opt_out", "customer_event_ref": "SIM-IN-\\u00e9"}',
    "control char": '{"kind": "opt_out", "customer_event_ref": "SIM-IN-\\n1"}',
    "sql-ish": '{"kind": "opt_out", "customer_event_ref": "x\' OR 1=1 --"}',
}


@override_settings(INTEGRATION_SIMULATOR_SECRET=SIM)
class DatabaseIncompatibleReferences(StopApi, TestCase):
    def test_rejected_below_the_limit_without_errors_or_mutation(self):
        before = self.state()
        for name, raw in BAD_REF_JSON.items():
            with self.subTest(ref=name):
                r = self.call(None, raw=raw)
                self.assertEqual((r.status_code, r.json()["code"]), (400, "VALIDATION_ERROR"))
        self.assertEqual(self.state(), before)

    @override_settings(CONVERSATION_RATE_PER_MINUTE=1)
    def test_throttled_normally_when_the_limit_is_exhausted(self):
        self.call({"kind": "decline", "customer_event_ref": "STOPAUTH-unknown"})
        before = self.state()
        for name, raw in BAD_REF_JSON.items():
            with self.subTest(ref=name):
                r = self.call(None, raw=raw)
                self.assertEqual((r.status_code, r.json()["code"]), (429, "RATE_LIMITED"))
        self.assertEqual(self.state(), before)

    def test_database_incompatible_conversation_header_is_refused(self):
        for header in ("SIM-CONV-\x00x", "SIM-CONV-\u00e9", "A" * 49):
            with self.subTest(header=repr(header)):
                r = self.call({"kind": "opt_out", "customer_event_ref": "STOPAUTH-unknown"}, conv=header)
                self.assertEqual(r.status_code, 403)


@override_settings(INTEGRATION_SIMULATOR_SECRET=SIM)
class ConcurrentStopProcessing(StopApi, TransactionTestCase):
    """Two independent connections (one per thread, through the endpoint)."""

    def post_from_thread(self, body, results, name):
        def run():
            from django.test import Client

            r = Client().post(BASE + "close_recovery", data=json.dumps(body), content_type="application/json",
                              HTTP_AUTHORIZATION="Bearer %s" % SIM,
                              HTTP_X_DEALRESCUE_SIMULATED_CONVERSATION=self.conv.reference)
            results[name] = (r.status_code, r.json()["code"])
        return run

    def race(self, first, second, hook="optout.customer_locked"):
        results, gate, run = {}, Gate("first"), Runner()
        with _hooks.installed(**{hook: gate}):
            run.start("first", self.post_from_thread(first, results, "first"))
            self.assertTrue(gate.reached.wait(10), "first request never reached %s" % hook)
            run.start("second", self.post_from_thread(second, results, "second"))
            wait_for_lock_waiter()
            gate.release.set()
            run.join()
        self.assertEqual(run.errors, {}, run.errors)
        self.assertNotEqual(run.pids["first"], run.pids["second"], "connections were not independent")
        return results

    def test_same_stop_processed_twice_concurrently_has_one_effect(self):
        stop = self.inbound("STOP")
        body = {"kind": "opt_out", "customer_event_ref": stop.reference}
        results = self.race(body, body)
        self.assertEqual(results, {"first": (200, "OPTED_OUT"), "second": (200, "OPTED_OUT")})
        state = self.state()
        self.assertEqual(state["consent_opt_out"], 1)
        self.assertEqual(BusinessEvent.objects.filter(customer_id=self.customer_id, kind="consent.opt_out").count(), 1)
        self.assertEqual(BusinessEvent.objects.filter(deal=self.deal, kind="deal.opted_out").count(), 1)

    def test_same_stop_with_conflicting_hints_concurrently(self):
        stop = self.inbound("STOP")
        results = self.race({"kind": "opt_out", "customer_event_ref": stop.reference},
                            {"kind": "decline", "customer_event_ref": stop.reference})
        self.assertEqual(results["first"], (200, "OPTED_OUT"))
        self.assertEqual(results["second"][0], 409)
        self.assertEqual(Deal.objects.get(pk=self.deal.pk).status, DealStatus.OPTED_OUT)
        self.assertEqual(self.state()["consent_opt_out"], 1)
        self.assertFalse(BusinessEvent.objects.filter(deal=self.deal, kind="deal.declined").exists())

    def test_stop_and_decline_evidence_processed_concurrently(self):
        stop, decline = self.inbound("STOP"), self.inbound("Not interested")
        results = self.race({"kind": "opt_out", "customer_event_ref": stop.reference},
                            {"kind": "decline", "customer_event_ref": decline.reference})
        self.assertEqual(results["first"], (200, "OPTED_OUT"))
        self.assertEqual(results["second"][0], 200)
        # Opt-out committed first: the deal is closed as opted out and stays so.
        self.assertEqual(Deal.objects.get(pk=self.deal.pk).status, DealStatus.OPTED_OUT)
        self.assertTrue(self.state()["opted_out"])
        self.assertEqual(self.state()["consent_opt_out"], 1)

"""M2 consent integrity: the backend honors complete, current customer STOP
evidence on its own, at the trusted simulated intake boundary, whatever the
AI does afterwards (or does not do), and never against newer consent.

Invariants (see the M2 evidence packet):
  I1 trusted complete evidence for every stop mutation
  I2 genuine STOP honored independently of AI calls and rate limits
  I3 decline evidence never authorizes customer-wide suppression
  I4 superseded evidence never overrides newer consent
  I5 repeated/concurrent processing is consistent and idempotent
  I6 customer-first locking keeps consent/dispatch race protection
  I7 every supported entry point enforces the same contract

Helpers ``intake`` and ``renew`` call the backend services. Before the
correction those services did not exist, so the helpers fell back to what the
code did then: the demo_m2 intake (store the row, text truncated to 1000
characters, nothing evaluated) and a direct staff update of the consent
fields. That makes the RED run behavioral.
"""
import json

from django.db import IntegrityError, transaction
from django.test import TestCase, TransactionTestCase, override_settings

from recovery.models import (
    AttemptState, BusinessEvent, ConsentRecord, Customer, Deal, DealStatus, RecoveryAttempt, SimulatedConversation,
    SimulatedInboundMessage,
)
from recovery.providers.simulated import SimulatedTransport
from recovery.services import _hooks, dispatch, stop_intent
from recovery.tests.helpers import DAY, M2_NOW, m2_deal
from recovery.tests.test_m2_concurrency import Gate, Runner, wait_for_lock_waiter

SIM = "TEST-ONLY-simulator-secret-0123456789"
STOP_TEXTS = ("STOP", "stop", "Stop.", "STOP!", "Unsubscribe", "Opt-out", "Please stop messaging me",
              "Do not contact me", "No thanks. STOP", "stop, thanks")
NOT_ACTIONABLE = ('"STOP"', "'stop'", 'He said "stop"', "STOP. Never mind", "stop - just kidding", "STOP 2",
                  "stop?", "Don't stop", "STOP keep messaging me", "Can you stop by tomorrow", "stop\u0000",
                  "\U0001F6D1", "st0p")
_seq = iter(range(1, 10 ** 6))


class IntakeRejected(Exception):
    pass


def intake(conv, text, author="customer", reference=None, now=None):
    reference = reference or "CI-%d" % next(_seq)
    service = getattr(stop_intent, "receive_inbound", None)
    if service is None:  # behaviour before the correction (demo_m2 intake)
        if "\x00" in text:
            raise IntakeRejected("NUL")
        return SimulatedInboundMessage.objects.create(reference=reference, conversation=conv, author=author,
                                                      text=text[:1000], received_at=now or M2_NOW)
    try:
        return service(conv, reference=reference, author=author, text=text, now=now)
    except stop_intent.IntakeRejected as exc:
        raise IntakeRejected(str(exc))


def renew(customer_id, now=None):
    service = getattr(dispatch, "record_consent_renewal", None)
    now = now or M2_NOW + DAY
    if service is None:  # behaviour before the correction: direct staff update
        Customer.objects.filter(pk=customer_id).update(opted_out_at=None, opted_in_at=now)
        ConsentRecord.objects.create(customer_id=customer_id, kind="opt_in", source="staff",
                                     evidence_ref="TEST-ONLY renewed consent", recorded_at=now)
        return
    # Each call is a new renewal with its own evidence identity, obtained under
    # the consent state read now (lifecycle closure, 2026-12-20).
    latest = ConsentRecord.objects.filter(customer_id=customer_id).order_by("-id").values_list("id", flat=True).first()
    service(customer_id, source="staff", evidence_ref="TEST-ONLY renewed consent", actor="staff-a", now=now,
            evidence_key="CI-RENEW-%d" % next(_seq), expected_consent_record_id=latest or 0)


class Base:
    def setUp(self):
        self.deal = m2_deal(M2_NOW - DAY)
        dispatch.run_cycle(transport=SimulatedTransport(), now=M2_NOW)
        self.conv = SimulatedConversation.objects.get(deal=self.deal)
        self.customer_id = self.deal.customer_id

    def call(self, kind, ref):
        return self.client.post("/api/v1/kipps/close_recovery",
                                data=json.dumps({"kind": kind, "customer_event_ref": ref}),
                                content_type="application/json", HTTP_AUTHORIZATION="Bearer %s" % SIM,
                                HTTP_X_DEALRESCUE_SIMULATED_CONVERSATION=self.conv.reference)

    def state(self):
        customer = Customer.objects.get(pk=self.customer_id)
        return {
            "opted_out": customer.opted_out_at is not None,
            "deals": dict(Deal.objects.filter(customer_id=self.customer_id).values_list("reference", "status")),
            "opt_out_records": ConsentRecord.objects.filter(customer_id=self.customer_id, kind="opt_out").count(),
            "opt_out_events": BusinessEvent.objects.filter(customer_id=self.customer_id,
                                                           kind="consent.opt_out").count(),
            "declined_events": BusinessEvent.objects.filter(customer_id=self.customer_id,
                                                            kind="deal.declined").count(),
        }

    def assert_suppressed_once(self):
        state = self.state()
        self.assertTrue(state["opted_out"])
        self.assertEqual(Deal.objects.get(pk=self.deal.pk).status, DealStatus.OPTED_OUT)
        self.assertEqual((state["opt_out_records"], state["opt_out_events"]), (1, 1))
        self.assertEqual(state["declined_events"], 0)


@override_settings(INTEGRATION_SIMULATOR_SECRET=SIM)
class IntakeHonorsStop(Base, TestCase):
    def test_stop_intake_without_any_ai_call(self):
        second = m2_deal(M2_NOW - DAY, phone=Customer.objects.get(pk=self.customer_id).phone_e164)
        intake(self.conv, "STOP")
        self.assert_suppressed_once()
        self.assertEqual(Deal.objects.get(pk=second.pk).status, DealStatus.OPTED_OUT)

    def test_each_supported_stop_phrase_suppresses_at_intake(self):
        for text in STOP_TEXTS:
            with self.subTest(text=text):
                deal = m2_deal(M2_NOW - DAY)
                dispatch.run_cycle(transport=SimulatedTransport(), now=M2_NOW + DAY)
                conv = SimulatedConversation.objects.get(deal=deal)
                intake(conv, text)
                self.assertIsNotNone(Customer.objects.get(pk=deal.customer_id).opted_out_at, text)

    def test_stop_intake_then_wrong_ai_action_keeps_the_stop(self):
        msg = intake(self.conv, "STOP")
        r = self.call("decline", msg.reference)
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.json()["data"]["evidence_action"], "opt_out")
        self.assert_suppressed_once()
        r = self.call("opt_out", msg.reference)
        self.assertEqual((r.status_code, r.json()["code"]), (200, "OPTED_OUT"))
        self.assert_suppressed_once()

    def test_unprocessed_stop_sent_as_decline_is_honored_not_downgraded(self):
        # A STOP row that intake never evaluated (pre-correction row): the
        # first API call about it honors the STOP even with the wrong kind.
        msg = SimulatedInboundMessage.objects.create(reference="CI-LEGACY-STOP", conversation=self.conv,
                                                     author="customer", text="STOP", received_at=M2_NOW)
        r = self.call("decline", msg.reference)
        self.assertEqual(r.status_code, 409)
        self.assert_suppressed_once()

    def test_ordinary_inquiry_does_not_authorize_anything(self):
        before = self.state()
        msg = intake(self.conv, "What is the delivery date?")
        self.assertEqual(self.state(), before)
        self.assertEqual(self.call("opt_out", msg.reference).status_code, 422)
        self.assertEqual(self.state(), before)

    def test_decline_cannot_become_customer_wide_suppression(self):
        before = self.state()
        msg = intake(self.conv, "Not interested")
        self.assertEqual(self.state(), before, "intake applied a decline on its own")
        self.assertEqual(self.call("opt_out", msg.reference).status_code, 409)
        self.assertEqual(self.state(), before)
        r = self.call("decline", msg.reference)
        self.assertEqual((r.status_code, r.json()["code"]), (200, "OK"))
        state = self.state()
        self.assertFalse(state["opted_out"])
        self.assertEqual(Deal.objects.get(pk=self.deal.pk).status, DealStatus.DECLINED)
        self.assertEqual(state["declined_events"], 1)

    def test_duplicate_inbound_delivery_has_one_effect(self):
        intake(self.conv, "STOP", reference="CI-DUP-1")
        with transaction.atomic():
            intake(self.conv, "STOP", reference="CI-DUP-1")
        self.assertEqual(SimulatedInboundMessage.objects.filter(reference="CI-DUP-1").count(), 1)
        self.assert_suppressed_once()

    def test_conflicting_redelivery_under_the_same_reference_is_rejected(self):
        intake(self.conv, "What is the price", reference="CI-DUP-2")
        before = self.state()
        with self.assertRaises((IntakeRejected, IntegrityError)), transaction.atomic():
            intake(self.conv, "STOP", reference="CI-DUP-2")
        self.assertEqual(SimulatedInboundMessage.objects.get(reference="CI-DUP-2").text, "What is the price")
        self.assertEqual(self.state(), before)


@override_settings(INTEGRATION_SIMULATOR_SECRET=SIM, CONVERSATION_RATE_PER_MINUTE=1, INTEGRATION_RATE_PER_MINUTE=1)
class StopAboveBothLimits(Base, TestCase):
    def test_stop_honored_with_both_function_limits_exhausted(self):
        self.call("decline", "CI-unknown")
        self.assertEqual(self.call("decline", "CI-unknown").status_code, 429)
        intake(self.conv, "STOP")
        self.assert_suppressed_once()
        legacy = SimulatedInboundMessage.objects.create(reference="CI-LEGACY-2", conversation=self.conv,
                                                        author="customer", text="Unsubscribe", received_at=M2_NOW)
        r = self.call("decline", legacy.reference)
        self.assertNotEqual(r.status_code, 429, "a genuine STOP was throttled")
        r = self.call("opt_out", "CI-unknown")
        self.assertEqual(r.status_code, 429, "unverified evidence must stay rate-limited")
        # Corrected expectation (contract consistency closure, 2026-12-20):
        # the two-mechanism closure expected (2, 2) here because the legacy
        # row counted as current while the customer was suppressed. Current
        # suppression is not evidence of order: the legacy row (from before
        # consent_basis) is historical evidence after an opt-out, so it is
        # evaluated (not throttled) and held for review, and it writes no
        # newer withdrawal record. The intake STOP is honored once.
        legacy.refresh_from_db()
        self.assertEqual((legacy.consumed_action, legacy.stop_screen), ("", "held"))
        state = self.state()
        self.assertTrue(state["opted_out"])
        self.assertEqual(Deal.objects.get(pk=self.deal.pk).status, DealStatus.OPTED_OUT)
        self.assertEqual((state["opt_out_records"], state["opt_out_events"]), (1, 1))
        self.assertEqual(state["declined_events"], 0)


@override_settings(INTEGRATION_SIMULATOR_SECRET=SIM)
class CompleteEvidence(Base, TestCase):
    def test_overlength_message_with_a_contradictory_suffix_is_not_truncated_into_a_stop(self):
        text = "STOP" + " " * 990 + "just kidding, keep messaging me"
        self.assertGreater(len(text), 1000)
        before = self.state()
        try:
            intake(self.conv, text, reference="CI-LONG")
        except IntakeRejected:
            pass
        self.assertFalse(SimulatedInboundMessage.objects.filter(reference="CI-LONG").exists(),
                         "over-long evidence was stored (truncated)")
        self.assertEqual(self.state(), before)

    def test_legacy_truncated_row_is_not_actionable(self):
        legacy = SimulatedInboundMessage.objects.create(reference="CI-TRUNC", conversation=self.conv,
                                                        author="customer", text="STOP" + " " * 996,
                                                        received_at=M2_NOW)
        before = self.state()
        self.assertEqual(self.call("opt_out", legacy.reference).status_code, 422)
        self.assertEqual(self.state(), before)

    def test_quoted_withdrawn_ambiguous_or_malformed_stops_authorize_nothing(self):
        before = self.state()
        for text in NOT_ACTIONABLE:
            with self.subTest(text=repr(text)):
                try:
                    msg = intake(self.conv, text)
                except IntakeRejected:
                    continue
                self.assertEqual(self.state(), before)
                self.assertEqual(self.call("opt_out", msg.reference).status_code, 422)
                self.assertEqual(self.state(), before)


@override_settings(INTEGRATION_SIMULATOR_SECRET=SIM)
class ConsentFreshness(Base, TestCase):
    def test_consumed_stop_replayed_after_renewal_does_not_suppress(self):
        msg = intake(self.conv, "STOP")
        self.assertEqual(self.call("opt_out", msg.reference).status_code, 200)
        renew(self.customer_id)
        before = self.state()
        r = self.call("opt_out", msg.reference)
        self.assertEqual((r.status_code, r.json()["code"]), (200, "OPTED_OUT"))
        self.assertEqual(self.state(), before)
        self.assertFalse(before["opted_out"])

    def test_unconsumed_stop_predating_renewal_does_not_suppress(self):
        # Customer opted out earlier (staff), then renewed consent; a STOP row
        # received before the renewal was never processed.
        dispatch.record_opt_out(self.customer_id, source="staff", evidence_ref="TEST-ONLY", now=M2_NOW)
        old = SimulatedInboundMessage.objects.create(reference="CI-OLD", conversation=self.conv, author="customer",
                                                     text="STOP", received_at=M2_NOW)
        renew(self.customer_id)
        before = self.state()
        r = self.call("opt_out", old.reference)
        self.assertEqual(r.status_code, 409, r.content)
        self.assertEqual(self.state(), before)
        self.assertFalse(before["opted_out"])

    def test_new_stop_after_renewal_suppresses_again(self):
        intake(self.conv, "STOP")
        renew(self.customer_id)
        self.assertIsNone(Customer.objects.get(pk=self.customer_id).opted_out_at)
        intake(self.conv, "Unsubscribe")
        state = self.state()
        self.assertTrue(state["opted_out"])
        self.assertEqual((state["opt_out_records"], state["opt_out_events"]), (2, 2))

    def test_equal_timestamps_do_not_decide_the_order(self):
        # Received at exactly the renewal's recorded time: what counts is the
        # locked processing order, not the clock.
        renew(self.customer_id, now=M2_NOW + DAY)
        intake(self.conv, "STOP", now=M2_NOW + DAY)
        self.assertTrue(self.state()["opted_out"])
        renew(self.customer_id, now=M2_NOW + DAY)
        msg = SimulatedInboundMessage.objects.filter(conversation=self.conv).latest("pk")
        self.assertEqual(self.call("opt_out", msg.reference).status_code, 200)  # consumed: replay only
        self.assertFalse(self.state()["opted_out"])


@override_settings(INTEGRATION_SIMULATOR_SECRET=SIM)
class LegacyEvidence(Base, TestCase):
    """Rows from before this correction carry no record of the consent state
    they were received under."""

    def legacy(self, text="STOP", ref="CI-LEG"):
        return SimulatedInboundMessage.objects.create(reference=ref, conversation=self.conv, author="customer",
                                                      text=text, received_at=M2_NOW)

    def test_legacy_stop_without_any_consent_cycle_is_honored_by_the_worker_without_ai(self):
        self.legacy()
        other = m2_deal(M2_NOW, phone=Customer.objects.get(pk=self.customer_id).phone_e164)
        dispatch.run_cycle(transport=SimulatedTransport(), now=M2_NOW + 2 * DAY)
        self.assertTrue(self.state()["opted_out"])
        self.assertFalse(RecoveryAttempt.objects.filter(deal=other).exists())

    def test_legacy_stop_of_uncertain_order_blocks_outreach_without_suppressing(self):
        dispatch.record_opt_out(self.customer_id, source="staff", evidence_ref="TEST-ONLY", now=M2_NOW)
        renew(self.customer_id)
        self.legacy()
        other = m2_deal(M2_NOW + DAY, phone=Customer.objects.get(pk=self.customer_id).phone_e164)
        dispatch.run_cycle(transport=SimulatedTransport(), now=M2_NOW + 3 * DAY)
        self.assertFalse(self.state()["opted_out"], "uncertain legacy evidence suppressed a renewed customer")
        self.assertFalse(RecoveryAttempt.objects.filter(deal=other).exists(),
                         "outreach authorized while customer STOP evidence awaits review")
        self.assertEqual(dispatch.eligibility(Deal.objects.get(pk=other.pk), M2_NOW + 3 * DAY)[1],
                         "stop_pending_review")
        self.assertEqual(self.call("opt_out", "CI-LEG").status_code, 409)


@override_settings(INTEGRATION_SIMULATOR_SECRET=SIM)
class Concurrency(Base, TransactionTestCase):
    """Independent connections, real lock waits, persisted outcomes."""

    def race(self, first, first_fn, hook, second, second_fn):
        gate, run = Gate(first), Runner()
        with _hooks.installed(**{hook: gate}):
            run.start(first, first_fn)
            self.assertTrue(gate.reached.wait(10), "%s never reached %s" % (first, hook))
            run.start(second, second_fn)
            wait_for_lock_waiter()
            gate.release.set()
            run.join()
        self.assertNotEqual(run.pids[first], run.pids[second], "connections were not independent")
        return run

    def api(self, kind, ref):
        def body():
            from django.test import Client

            r = Client().post("/api/v1/kipps/close_recovery",
                              data=json.dumps({"kind": kind, "customer_event_ref": ref}),
                              content_type="application/json", HTTP_AUTHORIZATION="Bearer %s" % SIM,
                              HTTP_X_DEALRESCUE_SIMULATED_CONVERSATION=self.conv.reference)
            return r.status_code
        return body

    def test_intake_and_api_processing_concurrently(self):
        legacy = SimulatedInboundMessage.objects.create(reference="CI-CONC-L", conversation=self.conv,
                                                        author="customer", text="STOP", received_at=M2_NOW)
        run = self.race("api", self.api("opt_out", legacy.reference), "optout.customer_locked",
                        "intake", lambda: intake(self.conv, "Unsubscribe", reference="CI-CONC-N"))
        self.assertEqual(run.errors, {}, run.errors)
        self.assertEqual(run.results["api"], 200)
        # Corrected expectation (two-mechanism closure, 2026-12-20): each distinct STOP message is a distinct withdrawal decision and advances consent authority (one opt-out record and event each), even while suppressed; redelivery of the same message still adds nothing.
        # Restored (contract consistency closure, 2026-12-20): the deal assertion of the original assert_suppressed_once.
        state = self.state()
        self.assertTrue(state["opted_out"])
        self.assertEqual(Deal.objects.get(pk=self.deal.pk).status, DealStatus.OPTED_OUT)
        self.assertEqual((state["opt_out_records"], state["opt_out_events"]), (2, 2))
        self.assertEqual(state["declined_events"], 0)

    def test_duplicate_delivery_concurrently(self):
        hook = "intake.customer_locked" if hasattr(stop_intent, "receive_inbound") else "optout.customer_locked"
        if not hasattr(stop_intent, "receive_inbound"):
            self.fail("no intake boundary: STOP evidence is never evaluated at intake")
        run = self.race("one", lambda: intake(self.conv, "STOP", reference="CI-CONC-D"), hook,
                        "two", lambda: intake(self.conv, "STOP", reference="CI-CONC-D"))
        self.assertEqual(run.errors, {}, run.errors)
        self.assertEqual(SimulatedInboundMessage.objects.filter(reference="CI-CONC-D").count(), 1)
        self.assert_suppressed_once()

    def test_stop_then_renewal_concurrently(self):
        # Corrected expectation (lifecycle closure, 2026-12-20, finding B):
        # this test used to expect the renewal to win. The renewal evidence
        # here was obtained while the STOP was still uncommitted, so it is
        # stale when it gets the lock: it must be refused and must not clear
        # the newer STOP. Only fresh renewal evidence can remove suppression.
        hook = "intake.customer_locked"
        if not hasattr(stop_intent, "receive_inbound"):
            self.fail("no intake boundary")
        run = self.race("stop", lambda: intake(self.conv, "STOP", reference="CI-SR"), hook,
                        "renew", lambda: renew(self.customer_id))
        self.assertEqual(set(run.errors), {"renew"}, run.errors)
        self.assertIsInstance(run.errors["renew"], dispatch.RenewalRefused)
        self.assertNotIn("stop", run.errors)
        self.assertIsNotNone(Customer.objects.get(pk=self.customer_id).opted_out_at)
        self.assertEqual(SimulatedInboundMessage.objects.get(reference="CI-SR").consumed_action, "opt_out")
        self.assertEqual(ConsentRecord.objects.filter(customer_id=self.customer_id, kind="opt_out").count(), 1)
        self.assertEqual(ConsentRecord.objects.filter(customer_id=self.customer_id, kind="opt_in").count(), 1)
        # Fresh evidence obtained after the STOP is accepted.
        renew(self.customer_id)
        self.assertIsNone(Customer.objects.get(pk=self.customer_id).opted_out_at)
        self.assertEqual(self.api("opt_out", "CI-SR")(), 200)  # replay of the consumed STOP: no effect
        self.assertIsNone(Customer.objects.get(pk=self.customer_id).opted_out_at)

    def test_renewal_then_stop_concurrently(self):
        dispatch.record_opt_out(self.customer_id, source="staff", evidence_ref="TEST-ONLY", now=M2_NOW)
        if not hasattr(dispatch, "record_consent_renewal"):
            self.fail("no locked consent renewal service")
        run = self.race("renew", lambda: renew(self.customer_id), "renewal.customer_locked",
                        "stop", lambda: intake(self.conv, "STOP", reference="CI-RS"))
        self.assertEqual(run.errors, {}, run.errors)
        # The STOP came after the renewal: the customer is suppressed again.
        self.assertIsNotNone(Customer.objects.get(pk=self.customer_id).opted_out_at)
        self.assertEqual(ConsentRecord.objects.filter(customer_id=self.customer_id, kind="opt_out").count(), 2)

    def test_claim_then_stop_intake(self):
        deal = m2_deal(M2_NOW - DAY)
        dispatch.run_cycle(transport=SimulatedTransport(), now=M2_NOW)  # conversation for deal (and its attempt)
        conv = SimulatedConversation.objects.get(deal=deal)
        later = m2_deal(M2_NOW, phone=Customer.objects.get(pk=deal.customer_id).phone_e164)
        Deal.objects.filter(pk=deal.pk).update(status=DealStatus.DECLINED)  # free the one-active-recovery slot
        run = self.race("claim", lambda: dispatch.claim_due_deals(now=M2_NOW + 2 * DAY,
                                                                   transport=SimulatedTransport()),
                        "claim.customer_locked", "stop", lambda: intake(conv, "STOP", reference="CI-CS"))
        self.assertEqual(run.errors, {}, run.errors)
        attempt = RecoveryAttempt.objects.get(deal=later)
        self.assertEqual((attempt.state, attempt.detail), (AttemptState.CANCELLED, "opted_out"))
        self.assertEqual(Deal.objects.get(pk=later.pk).status, DealStatus.OPTED_OUT)
        self.assertIsNotNone(Customer.objects.get(pk=deal.customer_id).opted_out_at)

    def test_stop_intake_then_claim(self):
        deal = m2_deal(M2_NOW - DAY)
        dispatch.run_cycle(transport=SimulatedTransport(), now=M2_NOW)
        conv = SimulatedConversation.objects.get(deal=deal)
        later = m2_deal(M2_NOW, phone=Customer.objects.get(pk=deal.customer_id).phone_e164)
        Deal.objects.filter(pk=deal.pk).update(status=DealStatus.DECLINED)
        if not hasattr(stop_intent, "receive_inbound"):
            self.fail("no intake boundary")
        run = self.race("stop", lambda: intake(conv, "STOP", reference="CI-SC"), "intake.customer_locked",
                        "claim", lambda: dispatch.claim_due_deals(now=M2_NOW + 2 * DAY,
                                                                  transport=SimulatedTransport()))
        self.assertEqual(run.errors, {}, run.errors)
        self.assertEqual(run.results["claim"], [])
        self.assertFalse(RecoveryAttempt.objects.filter(deal=later).exists())

    def test_in_flight_send_boundary(self):
        """A send already started cannot be recalled (documented boundary);
        the STOP still suppresses the customer and nothing further is sent."""
        deal = m2_deal(M2_NOW - DAY)
        attempt = dispatch.claim_due_deals(now=M2_NOW, transport=SimulatedTransport())[0]
        dispatch._start_send(attempt.pk, M2_NOW)  # marked sending; provider call would be in flight
        conv = SimulatedConversation.objects.create(reference="SIM-CONV-inflight", deal=deal,
                                                    customer_id=deal.customer_id, created_at=M2_NOW)
        intake(conv, "STOP", reference="CI-INFLIGHT")
        attempt.refresh_from_db()
        self.assertEqual(attempt.state, AttemptState.SENDING)
        self.assertIsNotNone(Customer.objects.get(pk=deal.customer_id).opted_out_at)
        self.assertEqual(dispatch.claim_due_deals(now=M2_NOW + 2 * DAY, transport=SimulatedTransport()), [])


class DemoIntakeEntryPoint(Base, TestCase):
    """I7: the supported simulated intake command uses the same authority.
    Runs in the disposable test database; only the demo-environment checks
    are patched (as in test_seed_reset)."""

    def say(self, text):
        import io
        from contextlib import ExitStack
        from unittest import mock

        from django.conf import settings
        from django.core.management import call_command

        out = io.StringIO()
        with ExitStack() as stack:
            stack.enter_context(mock.patch.object(settings, "DEALRESCUE_ENV", "demo"))
            stack.enter_context(mock.patch(
                "recovery.management.commands.demo_m2.db_guard.check_connection", return_value={"purpose": "demo"}))
            call_command("demo_m2", customer_says=(self.deal.reference, text), stdout=out)
        return json.loads(out.getvalue().strip().splitlines()[-1])

    def test_customer_says_stop_is_honored_by_the_backend(self):
        result = self.say("STOP")
        self.assertEqual(result["consumed_action"], "opt_out")
        self.assert_suppressed_once()

    def test_customer_says_rejects_overlength_text_instead_of_truncating(self):
        from django.core.management import CommandError

        before = (self.state(), SimulatedInboundMessage.objects.count())
        with self.assertRaises(CommandError):
            self.say("STOP" + " " * 1000 + "just kidding")
        self.assertEqual((self.state(), SimulatedInboundMessage.objects.count()), before)

    def test_customer_says_ordinary_text_changes_nothing(self):
        before = self.state()
        self.assertIsNone(self.say("Is delivery free?")["consumed_action"])
        self.assertEqual(self.state(), before)

"""Stage 4 recovery lifecycle: Mechanism A (authoritative recovery timing) and
Mechanism B (failed delivery reconciliation, exhausted lookup crash recovery,
interrupted requirement-brief presentation, and Stage 3 Admin discount
interruption boundary).

Each defect is reproduced through supported worker/service entry points against
real PostgreSQL (RED before production change; legitimate controls labelled
CONTROL).
"""
from datetime import timedelta
from unittest import mock

from django.db import transaction
from django.test import TestCase, TransactionTestCase, override_settings

from recovery.models import (
    AttemptState, BusinessEvent, Customer, Deal, DealStatus, DeliveryStatus, EscalationCase, EscalationReason,
    LineDiscount, Order, Product, Quote, QuoteRequirements, RecoveryAttempt, SimulatedConversation,
    SimulatedInboundMessage, SimulatedMessage,
)
from recovery.providers.simulated import SimulatedTransport
from recovery.services import dispatch, presentation, quoting
from recovery.tests.helpers import DAY, M2_NOW, SECOND, m2_deal
from recovery.tests.m34_support import DEMO_REQ, Journey, SIM
from recovery.tests.test_m2_concurrency import Gate, Runner, wait_for_lock_waiter
from recovery.tests.test_release_closure import confirm, prepared, refused


# =========================================================================
# Mechanism A — Authoritative recovery timing
# =========================================================================
class AuthoritativeRecoveryTiming(TestCase):
    def test_a1_worker_cycle_does_not_start_outreach_after_expiry_following_reconciliation_delay(self):
        # Deal 1 has an uncertain attempt reconciled at the start of the cycle.
        deal1 = m2_deal(M2_NOW - 2 * DAY, reference="DR-S4-T1", phone="+919800040001")
        dispatch.run_cycle(transport=SimulatedTransport(send="timeout"), now=M2_NOW)
        # Deal 2 is due for outreach, with original quote expiring 10 seconds after cycle start.
        deal2 = m2_deal(M2_NOW - 2 * DAY, reference="DR-S4-T2", phone="+919800040002")
        expiry = M2_NOW + timedelta(seconds=10)
        Quote.objects.filter(deal=deal2, kind=Quote.Kind.ORIGINAL).update(expires_at=expiry)

        clock = [M2_NOW + timedelta(minutes=2)]  # past lookup interval for deal1, let's adjust expiry relative to start
        cycle_start = M2_NOW + timedelta(minutes=2)
        expiry = cycle_start + timedelta(seconds=10)
        Quote.objects.filter(deal=deal2, kind=Quote.Kind.ORIGINAL).update(expires_at=expiry)
        clock[0] = cycle_start

        class DelayingLookupTransport(SimulatedTransport):
            def lookup(self, key):
                res = super().lookup(key)
                # Reconciliation took 15 seconds; deal2's quotation is now expired!
                clock[0] = expiry + timedelta(seconds=5)
                return res

        t = DelayingLookupTransport()
        with mock.patch("django.utils.timezone.now", lambda: clock[0]):
            dispatch.run_cycle(transport=t)

        self.assertEqual(len(t.sent), 0, "worker sent outreach for deal2 after expiry using stale cycle-start clock")
        self.assertFalse(
            RecoveryAttempt.objects.filter(deal=deal2, state__in=[AttemptState.SENDING, AttemptState.PROVIDER_ACCEPTED]).exists(),
            "deal2 attempt was dispatched after quote expiry",
        )

    def test_a1_dispatch_authorized_cancels_when_quote_expires_before_send_start(self):
        # Set up another deal with an uncertain attempt FIRST so its lookup runs during the worker cycle.
        other = m2_deal(M2_NOW - 2 * DAY, reference="DR-S4-T3B", phone="+919800040033")
        dispatch.run_cycle(transport=SimulatedTransport(send="timeout"), now=M2_NOW - timedelta(minutes=5))
        # Now create and claim `deal`, leaving its attempt AUTHORIZED before expiry.
        deal = m2_deal(M2_NOW - 2 * DAY, reference="DR-S4-T3", phone="+919800040003")
        expiry = M2_NOW + timedelta(seconds=10)
        Quote.objects.filter(deal=deal, kind=Quote.Kind.ORIGINAL).update(expires_at=expiry)
        claimed = dispatch.claim_due_deals(now=M2_NOW, transport=SimulatedTransport())
        self.assertEqual(len(claimed), 1)
        clock = [M2_NOW + timedelta(seconds=5)]

        class SlowLookup(SimulatedTransport):
            def lookup(self, key):
                res = super().lookup(key)
                clock[0] = expiry + timedelta(seconds=1)
                return res

        t = SlowLookup()
        with mock.patch("django.utils.timezone.now", lambda: clock[0]):
            dispatch.run_cycle(transport=t)

        attempt = RecoveryAttempt.objects.get(deal=deal)
        self.assertEqual((attempt.state, attempt.detail), (AttemptState.CANCELLED, "quote_expired"))
        self.assertEqual(Deal.objects.get(pk=deal.pk).status, DealStatus.EXPIRED)
        self.assertEqual(len(t.sent), 0, "authorized attempt was sent after expiry")
        self.assertTrue(BusinessEvent.objects.filter(deal=deal, kind__in=["deal.expired", "recovery.cancelled"]).exists())

    def test_a1_send_start_cancels_on_pending_customer_decline_preserving_consent(self):
        deal = m2_deal(M2_NOW - 2 * DAY, reference="DR-S4-T4", phone="+919800040004")
        claimed = dispatch.claim_due_deals(now=M2_NOW, transport=SimulatedTransport())
        self.assertEqual(len(claimed), 1)
        conv = SimulatedConversation.objects.create(
            reference="SIM-CONV-S4-DEC", deal=deal, customer=deal.customer, created_at=M2_NOW)
        SimulatedInboundMessage.objects.create(
            reference="IN-S4-DEC-1", conversation=conv, author=SimulatedInboundMessage.Author.CUSTOMER,
            text="No thanks, not interested", received_at=M2_NOW + timedelta(seconds=1))
        t = SimulatedTransport()
        dispatch.dispatch_authorized(t, now=M2_NOW + timedelta(seconds=2))

        attempt = RecoveryAttempt.objects.get(deal=deal)
        deal.refresh_from_db()
        self.assertEqual(attempt.state, AttemptState.CANCELLED)
        self.assertEqual(deal.status, DealStatus.DECLINED)
        self.assertIsNone(Customer.objects.get(pk=deal.customer_id).opted_out_at, "decline must preserve customer consent")
        self.assertEqual(len(t.sent), 0)

    def test_a1_reconcile_reads_fresh_clock_at_lookup_disposition(self):
        deal = m2_deal(M2_NOW - 2 * DAY, reference="DR-S4-T5", phone="+919800040005")
        dispatch.run_cycle(transport=SimulatedTransport(send="timeout"), now=M2_NOW)
        start = M2_NOW + timedelta(minutes=2)
        later = start + timedelta(seconds=30)
        clock = [start]

        class AdvancingLookup(SimulatedTransport):
            def lookup(self, key):
                res = super().lookup(key)
                clock[0] = later
                return res

        with mock.patch("django.utils.timezone.now", lambda: clock[0]):
            dispatch.reconcile(AdvancingLookup())

        attempt = RecoveryAttempt.objects.get(deal=deal)
        self.assertEqual(attempt.delivery_status, DeliveryStatus.DELIVERED)
        self.assertEqual(attempt.delivery_at, later, "reconcile recorded stale pre-lookup clock instead of disposition clock")

    def test_a1_run_cycle_uses_fresh_clock_for_offer_presentation_promotion(self):
        j = Journey()
        quote = prepared(j)
        code, quote = presentation.present_quote(
            quote.pk, transport=SimulatedTransport(delivery="pending"), now=j.t)
        self.assertEqual(code, "OFFER_NOT_PRESENTED")
        msg = SimulatedMessage.objects.get(attempt_key=quote.presentation_key)
        SimulatedMessage.objects.filter(pk=msg.pk).update(delivery="delivered")

        clock = [quote.expires_at - timedelta(seconds=5)]

        class SlowOfferLookup(SimulatedTransport):
            def lookup(self, key):
                res = super().lookup(key)
                clock[0] = quote.expires_at + timedelta(seconds=1)
                return res

        with mock.patch("django.utils.timezone.now", lambda: clock[0]):
            dispatch.run_cycle(transport=SlowOfferLookup())

        quote.refresh_from_db()
        self.assertEqual(quote.status, Quote.Status.PREPARED,
                         "run_cycle froze cycle-start clock and promoted expired prepared offer")
        self.assertEqual(quote.presentation_state, "failed")

    def test_control_a1_valid_outreach_within_window_and_deterministic_now_injection(self):
        deal1 = m2_deal(M2_NOW - 2 * DAY, reference="DR-S4-C1", phone="+919800040011")
        t1 = SimulatedTransport()
        with mock.patch("django.utils.timezone.now", lambda: M2_NOW):
            summary1 = dispatch.run_cycle(transport=t1)
        self.assertEqual((summary1["authorized"], summary1["sent"]), (1, 1))
        self.assertEqual(RecoveryAttempt.objects.get(deal=deal1).state, AttemptState.PROVIDER_ACCEPTED)

        deal2 = m2_deal(M2_NOW - 2 * DAY, reference="DR-S4-C2", phone="+919800040012")
        t2 = SimulatedTransport()
        summary2 = dispatch.run_cycle(transport=t2, now=M2_NOW)
        self.assertEqual((summary2["authorized"], summary2["sent"]), (1, 1))
        self.assertEqual(RecoveryAttempt.objects.get(deal=deal2).authorized_at, M2_NOW)


class RecoveryTimingConcurrency(TransactionTestCase):
    def test_a3_expiry_during_lock_wait_cancels_send_start_under_postgres_locks(self):
        deal = m2_deal(M2_NOW - 2 * DAY, reference="DR-S4-CON1", phone="+919800040021")
        expiry = M2_NOW + timedelta(seconds=10)
        Quote.objects.filter(deal=deal, kind=Quote.Kind.ORIGINAL).update(expires_at=expiry)
        dispatch.claim_due_deals(now=M2_NOW, transport=SimulatedTransport())

        clock = [M2_NOW + timedelta(seconds=5)]
        gate, run = Gate("holder"), Runner()
        t = SimulatedTransport()

        def hold_customer():
            with transaction.atomic():
                Customer.objects.select_for_update().get(pk=deal.customer_id)
                gate("holder")

        with mock.patch("django.utils.timezone.now", lambda: clock[0]):
            run.start("holder", hold_customer)
            self.assertTrue(gate.reached.wait(10))
            run.start("sender", lambda: dispatch.dispatch_authorized(t))
            wait_for_lock_waiter(timeout=5)
            # Quote expires while sender is blocked waiting for the customer lock!
            clock[0] = expiry + timedelta(seconds=1)
            gate.release.set()
            run.join()

        self.assertEqual(run.errors, {})
        attempt = RecoveryAttempt.objects.get(deal=deal)
        self.assertEqual((attempt.state, attempt.detail), (AttemptState.CANCELLED, "quote_expired"))
        self.assertEqual(len(t.sent), 0, "sender used pre-lock timestamp and sent after expiry")

    def test_a3_stop_during_lock_wait_blocks_send_start_under_postgres_locks(self):
        deal = m2_deal(M2_NOW - 2 * DAY, reference="DR-S4-CON2", phone="+919800040022")
        dispatch.claim_due_deals(now=M2_NOW, transport=SimulatedTransport())

        gate, run = Gate("optout"), Runner()
        t = SimulatedTransport()

        def opt_out_holding_lock():
            with transaction.atomic():
                Customer.objects.select_for_update().get(pk=deal.customer_id)
                gate("optout")
                dispatch.record_opt_out(deal.customer_id, source="staff", evidence_ref="TEST-ONLY race",
                                        now=M2_NOW + SECOND)

        with mock.patch("django.utils.timezone.now", lambda: M2_NOW + 2 * SECOND):
            run.start("optout", opt_out_holding_lock)
            self.assertTrue(gate.reached.wait(10))
            run.start("sender", lambda: dispatch.dispatch_authorized(t))
            wait_for_lock_waiter(timeout=5)
            gate.release.set()
            run.join()

        self.assertEqual(run.errors, {})
        self.assertEqual(len(t.sent), 0)
        self.assertEqual(RecoveryAttempt.objects.get(deal=deal).state, AttemptState.CANCELLED)
        self.assertEqual(Deal.objects.get(pk=deal.pk).status, DealStatus.OPTED_OUT)


# =========================================================================
# Mechanism B — Failure and restart disposition (deterministic crash tests)
# =========================================================================
class _SimulatedProcessCrash(BaseException):
    """Subclasses BaseException so ``except Exception`` cannot swallow it,
    simulating an abrupt worker kill (SIGKILL) between two transactions."""


class _SpyTransport(SimulatedTransport):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.lookups = []

    def lookup(self, attempt_key):
        self.lookups.append(str(attempt_key))
        return super().lookup(attempt_key)


class FailureAndRestartDisposition(TestCase):
    def test_b1_ambiguous_send_reconciled_with_failed_delivery_opens_retailer_case(self):
        deal = m2_deal(M2_NOW - 2 * DAY, reference="DR-S4-B1", phone="+919800040101")
        # Ambiguous send where provider actually received it, then delivery failed.
        dispatch.run_cycle(transport=SimulatedTransport(send="timeout", delivery="failed"), now=M2_NOW)
        attempt = RecoveryAttempt.objects.get(deal=deal)
        self.assertEqual(attempt.state, AttemptState.UNCERTAIN)
        msg = SimulatedMessage.objects.get(attempt_key=attempt.attempt_key)
        self.assertEqual(msg.delivery, "failed")

        spy = _SpyTransport()
        dispatch.run_cycle(transport=spy, now=M2_NOW + timedelta(minutes=2))
        attempt.refresh_from_db()
        deal.refresh_from_db()
        self.assertEqual((attempt.state, attempt.delivery_status, attempt.provider_message_id),
                         (AttemptState.PROVIDER_ACCEPTED, DeliveryStatus.FAILED, msg.provider_message_id))
        self.assertEqual(deal.status, DealStatus.ESCALATED,
                         "reconciled failed delivery skipped case creation and left deal active")
        case = EscalationCase.objects.get(deal=deal)
        self.assertEqual(case.reason, EscalationReason.DELIVERY_FAILED)
        self.assertTrue(BusinessEvent.objects.filter(deal=deal, kind="recovery.delivery_failed").exists())
        self.assertEqual(len(spy.sent), 0)

        # Idempotent subsequent cycle: no duplicate sends, lookups or cases.
        spy2 = _SpyTransport()
        dispatch.run_cycle(transport=spy2, now=M2_NOW + timedelta(minutes=15))
        self.assertEqual((len(spy2.sent), len(spy2.lookups), EscalationCase.objects.filter(deal=deal).count()),
                         (0, 0, 1))

    def test_b2_crash_after_final_outreach_lookup_slot_recovers_durably_without_extra_lookup(self):
        deal = m2_deal(M2_NOW - 2 * DAY, reference="DR-S4-B2A", phone="+919800040102")
        lost = SimulatedTransport(send="timeout", lookup=False)
        dispatch.run_cycle(transport=lost, now=M2_NOW)
        # Consume 2 lookup slots normally.
        dispatch.run_cycle(transport=lost, now=M2_NOW + timedelta(minutes=10))
        dispatch.run_cycle(transport=lost, now=M2_NOW + timedelta(minutes=20))
        self.assertEqual(RecoveryAttempt.objects.get(deal=deal).lookup_count, 2)

        # Crash right inside the 3rd (final) lookup AFTER _reserve_lookup committed lookup_count=3.
        class CrashOnLookup(SimulatedTransport):
            def lookup(self, key):
                raise _SimulatedProcessCrash("worker killed during final lookup")

        with self.assertRaises(_SimulatedProcessCrash):
            dispatch.reconcile(CrashOnLookup(), now=M2_NOW + timedelta(minutes=30))

        attempt = RecoveryAttempt.objects.get(deal=deal)
        self.assertEqual((attempt.state, attempt.lookup_count), (AttemptState.UNCERTAIN, 3))
        self.assertEqual(EscalationCase.objects.filter(deal=deal).count(), 0)

        # Before SEND_STALE_SECONDS elapses, a concurrent worker must NOT prematurely escalate an in-flight lookup.
        early = _SpyTransport()
        dispatch.run_cycle(transport=early, now=M2_NOW + timedelta(minutes=30, seconds=10))
        self.assertEqual((len(early.lookups), len(early.sent), EscalationCase.objects.filter(deal=deal).count()),
                         (0, 0, 0))

        # After SEND_STALE_SECONDS, restarted worker durably escalates with 0 extra lookups and 0 resends.
        restarted = _SpyTransport()
        dispatch.run_cycle(transport=restarted, now=M2_NOW + timedelta(minutes=40))
        attempt.refresh_from_db()
        deal.refresh_from_db()
        self.assertEqual((attempt.state, attempt.lookup_count), (AttemptState.UNCERTAIN, 3))
        self.assertEqual((len(restarted.lookups), len(restarted.sent)), (0, 0))
        self.assertEqual(deal.status, DealStatus.ESCALATED, "exhausted crashed outreach stayed stranded")
        self.assertEqual(EscalationCase.objects.get(deal=deal).reason, EscalationReason.DISPATCH_UNCERTAIN)

        # Subsequent restart cycle is idempotent.
        again = _SpyTransport()
        dispatch.run_cycle(transport=again, now=M2_NOW + timedelta(minutes=50))
        self.assertEqual((len(again.lookups), len(again.sent), EscalationCase.objects.filter(deal=deal).count()),
                         (0, 0, 1))

    def test_b2_crash_after_final_offer_lookup_slot_recovers_durably_without_extra_lookup(self):
        j = Journey()
        quote = prepared(j)
        lost = SimulatedTransport(send="timeout_not_received", lookup=False)
        presentation.present_quote(quote.pk, transport=lost, now=j.t)
        # Consume 2 lookup slots normally.
        dispatch.run_cycle(transport=lost, now=j.t + timedelta(minutes=10))
        dispatch.run_cycle(transport=lost, now=j.t + timedelta(minutes=20))
        self.assertEqual(Quote.objects.get(pk=quote.pk).presentation_lookups, 2)

        class CrashOnLookup(SimulatedTransport):
            def lookup(self, key):
                raise _SimulatedProcessCrash("worker killed during final offer lookup")

        with self.assertRaises(_SimulatedProcessCrash):
            presentation.reconcile_presentations(CrashOnLookup(), now=j.t + timedelta(minutes=30))

        quote.refresh_from_db()
        self.assertEqual((quote.presentation_state, quote.presentation_lookups), ("uncertain", 3))
        self.assertEqual(EscalationCase.objects.filter(deal=j.deal).count(), 0)

        # Restarted worker after SEND_STALE_SECONDS opens case with 0 extra lookups and 0 resends.
        restarted = _SpyTransport()
        dispatch.run_cycle(transport=restarted, now=j.t + timedelta(minutes=40))
        quote.refresh_from_db()
        self.assertEqual((quote.status, quote.presentation_state, quote.presentation_lookups),
                         (Quote.Status.PREPARED, "uncertain", 3))
        self.assertNotIn(str(quote.presentation_key), restarted.lookups)
        self.assertEqual(len(restarted.sent), 0)
        self.assertEqual(Deal.objects.get(pk=j.deal.pk).status, DealStatus.ESCALATED,
                         "exhausted crashed offer stayed stranded")
        self.assertEqual(EscalationCase.objects.get(deal=j.deal).reason, EscalationReason.DISPATCH_UNCERTAIN)

    def test_b3_crash_during_present_brief_recovers_delivered_brief_without_resending(self):
        j = Journey()
        event = j.say("It is too expensive", j.t)

        class CrashAfterDeliver(SimulatedTransport):
            def send_offer(self, message):
                super().send_offer(message)  # SimulatedMessage persisted as delivered
                raise _SimulatedProcessCrash("process died after provider delivered brief, before tx2")

        with self.assertRaises(_SimulatedProcessCrash):
            quoting.find_alternatives(j.deal.pk, requirements=dict(DEMO_REQ), source_event_ref=event.reference,
                                      now=j.t, transport=CrashAfterDeliver())

        brief = QuoteRequirements.objects.get(deal=j.deal)
        self.assertIsNotNone(brief.presentation_attempted_at)
        self.assertIsNone(brief.presented_message_id)
        self.assertEqual(EscalationCase.objects.filter(deal=j.deal).count(), 0)

        # Restarted worker reconciles genuine delivered brief (1 lookup, 0 resends) without auto-confirming.
        spy = _SpyTransport()
        dispatch.run_cycle(transport=spy, now=j.t + timedelta(minutes=10))
        brief.refresh_from_db()
        self.assertIsNotNone(brief.presented_message_id, "abandoned delivered brief was never reconciled")
        self.assertIsNotNone(brief.presented_at)
        self.assertIsNotNone(brief.presentation_watermark)
        self.assertEqual(brief.status, "proposed", "reconciliation must not auto-confirm requirements")
        self.assertEqual(len(spy.sent), 0)
        self.assertEqual(spy.lookups.count(str(presentation.brief_key(brief))), 1)
        self.assertEqual(EscalationCase.objects.filter(deal=j.deal).count(), 0)

        # Customer can now explicitly confirm the recovered brief and proceed.
        confirm_msg = j.say("CONFIRM %s" % brief.reference, j.t + timedelta(minutes=11))
        code, data = quoting.find_alternatives(j.deal.pk, requirements=None, source_event_ref=confirm_msg.reference,
                                               now=j.t + timedelta(minutes=12), transport=j.transport)
        self.assertEqual(code, "OK")
        self.assertEqual(QuoteRequirements.objects.get(pk=brief.pk).status, "confirmed")

    def test_b3_crash_during_present_brief_when_not_sent_escalates_without_manufacturing_evidence(self):
        j = Journey()
        event = j.say("It is too expensive", j.t)

        class CrashBeforeDeliver(SimulatedTransport):
            def send_offer(self, message):
                raise _SimulatedProcessCrash("process died before provider received brief")

        with self.assertRaises(_SimulatedProcessCrash):
            quoting.find_alternatives(j.deal.pk, requirements=dict(DEMO_REQ), source_event_ref=event.reference,
                                      now=j.t, transport=CrashBeforeDeliver())

        brief = QuoteRequirements.objects.get(deal=j.deal)
        self.assertIsNotNone(brief.presentation_attempted_at)
        self.assertIsNone(brief.presented_message_id)
        self.assertEqual(EscalationCase.objects.filter(deal=j.deal).count(), 0)

        spy = _SpyTransport()
        dispatch.run_cycle(transport=spy, now=j.t + timedelta(minutes=10))
        brief.refresh_from_db()
        self.assertIsNone(brief.presented_message_id, "must never manufacture presentation evidence")
        self.assertEqual(brief.status, "proposed")
        self.assertEqual(len(spy.sent), 0)
        self.assertEqual(spy.lookups.count(str(presentation.brief_key(brief))), 1)
        self.assertEqual(Deal.objects.get(pk=j.deal.pk).status, DealStatus.ESCALATED,
                         "abandoned unsent brief stayed stranded without retailer case")
        self.assertEqual(EscalationCase.objects.get(deal=j.deal).reason, EscalationReason.DISPATCH_FAILED)

        # Subsequent cycle is idempotent.
        spy2 = _SpyTransport()
        dispatch.run_cycle(transport=spy2, now=j.t + timedelta(minutes=20))
        self.assertEqual((len(spy2.sent), len(spy2.lookups), EscalationCase.objects.filter(deal=j.deal).count()),
                         (0, 0, 1))


@override_settings(INTEGRATION_SIMULATOR_SECRET=SIM)
class Stage3DiscountInterruptionBoundary(TransactionTestCase):
    def test_b4_crash_after_admin_discount_commit_before_presentation_recovers_via_worker(self):
        from recovery.tests.test_stage3_quotation_lifecycle import _discount_staff_client

        j = Journey(real_clock=True)
        cand_ref = j.find()[1]["candidates"][0]["candidate_ref"]
        source = Quote.objects.get(reference=j.api("create_revised_quote", {"candidate_ref": cand_ref}).json()["data"]["offer_ref"])
        client = _discount_staff_client()
        cpu = Product.objects.get(sku="CPU-B1")

        # Crash strictly AFTER LineDiscountAdmin commits discounts.approve(), BEFORE present_quote executes.
        def crash_present(*args, **kwargs):
            raise _SimulatedProcessCrash("process killed after staff approval commit, before presentation")

        with mock.patch("recovery.services.presentation.present_quote", side_effect=crash_present):
            with self.assertRaises(_SimulatedProcessCrash):
                client.post("/admin/recovery/linediscount/add/", {
                    "source_quote": source.pk,
                    "product": cpu.pk,
                    "amount_net_paise": 50_000,
                    "reason": "TEST-ONLY crash boundary",
                })

        source.refresh_from_db()
        self.assertEqual(source.status, Quote.Status.SUPERSEDED)
        replacement = Quote.objects.get(deal=j.deal, replaces=source)
        self.assertEqual((replacement.status, replacement.presentation_state), (Quote.Status.PREPARED, ""))
        self.assertIsNone(replacement.candidate_id)

        # Worker restart after SEND_STALE_SECONDS recovers the unpresented replacement via guarded presentation.
        spy = _SpyTransport()
        later = replacement.issued_at + timedelta(minutes=10)
        dispatch.run_cycle(transport=spy, now=later)
        replacement.refresh_from_db()
        self.assertEqual((replacement.status, replacement.presentation_state), (Quote.Status.PRESENTED, "presented"))
        self.assertEqual(len(spy.sent), 1)
        self.assertIn("retailer discount INR 500.00 before tax", replacement.presented_message.body)

        # Customer confirms the recovered replacement -> 1 payment-pending order + exact reservation.
        accept = j.say("CONFIRM %s" % replacement.reference, now=later + timedelta(seconds=5))
        c_code, c_data = confirm(j, replacement, accept, now=later + timedelta(seconds=10))
        self.assertEqual((c_code, c_data["total_payable_paise"]), ("CONFIRMED", replacement.total_payable_paise))
        self.assertEqual(Order.objects.get(deal=j.deal).payment_status, "pending")

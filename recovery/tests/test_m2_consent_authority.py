"""M2 final two-mechanism closure.

1. Consent authority advances for every distinct withdrawal decision, even
   while the customer is already suppressed, so renewal evidence captured
   before a newer STOP (or staff opt-out) is stale. Retries and duplicates do
   not advance it. (Contract: docs/evidence/m2/two_mechanism/00_contracts.md, A.)
2. Reconciliation makes bounded forward progress: every examined row leaves
   the scan set durably, so non-actionable or held rows cannot starve later
   STOP evidence. (Contract B.)
"""
import json

from django.db import transaction
from django.test import Client, TestCase, TransactionTestCase, override_settings

from recovery.models import (
    AttemptState, BusinessEvent, ConsentRecord, Customer, Deal, DealStatus, RecoveryAttempt, SimulatedConversation,
    SimulatedInboundMessage,
)
from recovery.providers.simulated import SimulatedTransport
from recovery.services import _hooks, dispatch, stop_intent
from recovery.tests.helpers import DAY, M2_NOW, m2_deal
from recovery.tests.test_m2_concurrency import Gate, Runner, wait_for_lock_waiter

SIM = "TEST-ONLY-simulator-secret-0123456789"
_seq = iter(range(1, 10 ** 7))


def latest(cid):
    return ConsentRecord.objects.filter(customer_id=cid).order_by("-id").values_list("id", flat=True).first() or 0


def capture_renewal(cid, key):
    """Renewal evidence obtained now (not yet submitted)."""
    return {"evidence_key": key, "expected_consent_record_id": latest(cid), "source": "staff",
            "evidence_ref": "TEST-ONLY renewal form %s" % key, "actor": "staff-a"}


def submit(cid, evidence, now=None):
    return dispatch.record_consent_renewal(cid, now=now or M2_NOW + 3 * DAY, **evidence)


class Base:
    def setUp(self):
        self.deal = m2_deal(M2_NOW - DAY)
        dispatch.run_cycle(transport=SimulatedTransport(), now=M2_NOW)
        self.conv = SimulatedConversation.objects.get(deal=self.deal)
        self.cid = self.deal.customer_id

    def stop(self, ref=None, text="STOP"):
        return stop_intent.receive_inbound(self.conv, reference=ref or "CA-S-%d" % next(_seq), author="customer",
                                           text=text, now=M2_NOW + DAY)

    def suppressed(self):
        return Customer.objects.get(pk=self.cid).opted_out_at is not None

    def counts(self):
        return (ConsentRecord.objects.filter(customer_id=self.cid, kind="opt_out").count(),
                BusinessEvent.objects.filter(customer_id=self.cid, kind="consent.opt_out").count(),
                ConsentRecord.objects.filter(customer_id=self.cid, kind="opt_in").count())

    def assert_refused(self, evidence):
        before = (self.counts(), self.suppressed())
        with self.assertRaises(dispatch.RenewalRefused), transaction.atomic():
            submit(self.cid, evidence)
        self.assertEqual((self.counts(), self.suppressed()), before)


@override_settings(INTEGRATION_SIMULATOR_SECRET=SIM)
class ConsentAuthorityAdvancement(Base, TestCase):
    def test_distinct_second_stop_makes_earlier_renewal_evidence_stale(self):
        self.stop("CA-S1")
        r1 = capture_renewal(self.cid, "R-1")
        self.stop("CA-S2")
        self.assert_refused(r1)
        self.assertTrue(self.suppressed(), "renewal evidence older than S2 cleared the newer STOP")

    def test_redelivered_first_stop_does_not_advance_authority(self):
        self.stop("CA-S1")
        r1 = capture_renewal(self.cid, "R-1")
        before = self.counts()
        self.stop("CA-S1")  # exact redelivery: read-only
        self.assertEqual(self.counts(), before)
        submit(self.cid, r1)
        self.assertFalse(self.suppressed())

    def test_each_distinct_stop_while_suppressed_advances_authority(self):
        self.stop("CA-S1")
        first = Customer.objects.get(pk=self.cid).opted_out_at
        for n, text in enumerate(("Unsubscribe", "STOP", "Please stop messaging me"), start=2):
            with self.subTest(n=n):
                before = latest(self.cid)
                self.stop("CA-S%d" % n, text=text)
                self.assertGreater(latest(self.cid), before)
                self.assertEqual(self.counts()[:2], (n, n))
        self.assertEqual(Customer.objects.get(pk=self.cid).opted_out_at, first, "suppression time was rewritten")

    def test_exact_duplicate_stop_processing_has_one_effect(self):
        msg = self.stop("CA-S1")
        self.stop("CA-S1")
        r = Client().post("/api/v1/kipps/close_recovery",
                          data=json.dumps({"kind": "opt_out", "customer_event_ref": msg.reference}),
                          content_type="application/json", HTTP_AUTHORIZATION="Bearer %s" % SIM,
                          HTTP_X_DEALRESCUE_SIMULATED_CONVERSATION=self.conv.reference)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.counts()[:2], (1, 1))

    def test_fresh_renewal_after_the_latest_stop_is_accepted(self):
        self.stop("CA-S1")
        self.stop("CA-S2")
        submit(self.cid, capture_renewal(self.cid, "R-2"))
        self.assertFalse(self.suppressed())

    def test_historical_unused_and_consumed_renewal_replay(self):
        self.stop("CA-S1")
        used = capture_renewal(self.cid, "R-USED")
        unused = capture_renewal(self.cid, "R-UNUSED")
        submit(self.cid, used)
        self.stop("CA-S2")
        before = self.counts()
        submit(self.cid, used)  # consumed renewal replayed: read-only
        self.assertTrue(self.suppressed())
        self.assertEqual(self.counts(), before)
        self.assert_refused(unused)  # captured before S2: stale
        self.assertTrue(self.suppressed())

    def test_staff_opt_out_makes_pending_renewal_evidence_stale(self):
        self.stop("CA-S1")
        r1 = capture_renewal(self.cid, "R-1")
        # Corrected expectation (contract consistency closure, 2026-12-20):
        # a duplicate is recognised by the decision's explicit identity, no
        # longer inferred from identical text (two separate identical
        # decisions are distinct; test_m2_contract_consistency C2). The
        # retry below carries the same identity as the decision it repeats.
        dispatch.record_opt_out(self.cid, source="staff", evidence_ref="staff action by staff-b", actor="staff-b",
                                decision_key="STAFF-TEST-B1", now=M2_NOW + 2 * DAY)
        self.assert_refused(r1)
        before = self.counts()
        dispatch.record_opt_out(self.cid, source="staff", evidence_ref="staff action by staff-b", actor="staff-b",
                                decision_key="STAFF-TEST-B1", now=M2_NOW + 2 * DAY)  # exact retry of that decision
        self.assertEqual(self.counts(), before)

    def test_deal_decline_does_not_alter_consent_authority(self):
        self.stop("CA-S1")
        r1 = capture_renewal(self.cid, "R-1")
        before = latest(self.cid)
        stop_intent.receive_inbound(self.conv, reference="CA-D1", author="customer", text="Not interested",
                                    now=M2_NOW + DAY)
        stop_intent.close_recovery(self.conv, "CA-D1", "decline", now=M2_NOW + DAY)
        self.assertEqual(latest(self.cid), before)
        submit(self.cid, r1)
        self.assertFalse(self.suppressed())


class SecondStopVersusRenewal(Base, TransactionTestCase):
    def race(self, first, first_fn, hook, second, second_fn):
        gate, run = Gate(first), Runner()
        with _hooks.installed(**{hook: gate}):
            run.start(first, first_fn)
            self.assertTrue(gate.reached.wait(10), "%s never reached %s" % (first, hook))
            run.start(second, second_fn)
            wait_for_lock_waiter()
            gate.release.set()
            run.join()
        self.assertNotEqual(run.pids[first], run.pids[second])
        return run

    def test_second_stop_commits_before_the_renewal(self):
        self.stop("CA-S1")
        r1 = capture_renewal(self.cid, "R-1")
        run = self.race("stop2", lambda: self.stop("CA-S2"), "intake.customer_locked",
                        "renew", lambda: submit(self.cid, r1))
        self.assertNotIn("stop2", run.errors)
        self.assertIsInstance(run.errors.get("renew"), dispatch.RenewalRefused, run.errors)
        self.assertTrue(self.suppressed())
        self.assertEqual(self.counts()[:2], (2, 2))

    def test_renewal_commits_before_the_second_stop(self):
        self.stop("CA-S1")
        r1 = capture_renewal(self.cid, "R-1")
        run = self.race("renew", lambda: submit(self.cid, r1), "renewal.customer_locked",
                        "stop2", lambda: self.stop("CA-S2"))
        self.assertEqual(run.errors, {}, run.errors)
        self.assertTrue(self.suppressed(), "the STOP after the renewal was lost")
        self.assertEqual(self.counts(), (2, 2, 2))


# --- reconciliation forward progress ---------------------------------------
def make_conversation(phone=None, issued=M2_NOW - DAY):
    deal = m2_deal(issued, phone=phone)
    conv = SimulatedConversation.objects.create(reference="SIM-CONV-ca%010d" % next(_seq), deal=deal,
                                                customer_id=deal.customer_id, created_at=M2_NOW)
    return deal, conv


def legacy(conv, text, n=1):
    """Rows written before intake screened messages (as legacy data)."""
    objs = [SimulatedInboundMessage(reference="CA-L-%d" % next(_seq), conversation=conv, author="customer", text=text,
                                    received_at=M2_NOW) for _ in range(n)]
    return SimulatedInboundMessage.objects.bulk_create(objs)


def scan_set_size():
    fields = {f.name for f in SimulatedInboundMessage._meta.get_fields()}
    if "stop_screen" not in fields:
        return None
    return SimulatedInboundMessage.objects.filter(consumed_action="", author="customer", stop_screen="").count()


class ReconciliationProgress(TestCase):
    def setUp(self):
        _, self.noise = make_conversation()
        self.target_deal, self.target = make_conversation()
        Deal.objects.filter(pk=self.target_deal.pk).update(status=DealStatus.RECOVERY_ACTIVE)  # no claim candidate

    def target_suppressed(self):
        return Customer.objects.get(pk=self.target_deal.customer_id).opted_out_at is not None

    def preceded_by(self, ordinary, expected_cycle):
        legacy(self.noise, "What is the delivery date", n=ordinary)
        legacy(self.target, "STOP")
        size = scan_set_size()
        done = None
        for cycle in range(1, 4):
            stop_intent.reconcile_pending_stops(M2_NOW + DAY)  # default batch of 500
            if self.target_suppressed():
                done = cycle
                break
        self.assertEqual(done, expected_cycle, "STOP behind %d ordinary messages reached in cycle %r" % (ordinary, done))
        if size is not None:
            self.assertEqual(size, ordinary + 1)
            self.assertEqual(scan_set_size(), 0)
        self.assertEqual(Deal.objects.get(pk=self.target_deal.pk).status, DealStatus.OPTED_OUT)

    def test_stop_behind_499_ordinary_messages(self):
        self.preceded_by(499, 1)

    def test_stop_behind_500_ordinary_messages(self):
        self.preceded_by(500, 2)

    def test_stop_behind_501_ordinary_messages(self):
        self.preceded_by(501, 2)

    def test_each_cycle_is_bounded(self):
        legacy(self.noise, "ok", n=12)
        legacy(self.target, "STOP")
        if scan_set_size() is None:
            self.fail("no durable screening marker: progress cannot be measured or guaranteed")
        sizes = []
        for _ in range(4):
            stop_intent.reconcile_pending_stops(M2_NOW + DAY, limit=5)
            sizes.append(scan_set_size())
        self.assertEqual(sizes, [8, 3, 0, 0])
        self.assertTrue(self.target_suppressed())

    def test_multiple_batches_with_interleaved_stops(self):
        customers = []
        for i in range(3):
            legacy(self.noise, "Is the price fixed", n=9)
            deal, conv = make_conversation()
            Deal.objects.filter(pk=deal.pk).update(status=DealStatus.RECOVERY_ACTIVE)
            legacy(conv, "Unsubscribe")
            customers.append(deal.customer_id)
        for _ in range(4):  # 30 rows, 10 per batch
            stop_intent.reconcile_pending_stops(M2_NOW + DAY, limit=10)
        self.assertEqual(Customer.objects.filter(pk__in=customers, opted_out_at__isnull=False).count(), 3)

    def test_persistent_uncertain_evidence_cannot_starve_later_stops(self):
        held_deal, held = make_conversation()
        hid = held_deal.customer_id
        dispatch.record_opt_out(hid, source="staff", evidence_ref="TEST-ONLY", now=M2_NOW)
        dispatch.record_consent_renewal(hid, now=M2_NOW + DAY, **capture_renewal(hid, "R-H"))
        legacy(held, "STOP", n=3)  # order unknown relative to the renewal: held for review
        legacy(self.target, "STOP")
        for _ in range(3):
            stop_intent.reconcile_pending_stops(M2_NOW + DAY, limit=3)
        self.assertTrue(self.target_suppressed(), "held historical evidence starved a later STOP")
        self.assertIsNone(Customer.objects.get(pk=hid).opted_out_at)
        self.assertEqual(SimulatedInboundMessage.objects.filter(conversation=held, consumed_action="").count(), 3)
        other = m2_deal(M2_NOW, phone=Customer.objects.get(pk=hid).phone_e164)
        self.assertEqual(dispatch.eligibility(other, M2_NOW + 2 * DAY)[1], "stop_pending_review")

    def test_worker_restart_during_reconciliation(self):
        a_deal, a = make_conversation()
        b_deal, b = make_conversation()
        legacy(a, "STOP")
        legacy(self.noise, "hello", n=2)
        legacy(b, "STOP")
        crashed = []

        def crash_on_b(name):
            if not crashed and Customer.objects.filter(pk=b_deal.customer_id, opted_out_at__isnull=True).exists() \
                    and Customer.objects.filter(pk=a_deal.customer_id, opted_out_at__isnull=False).exists():
                crashed.append(True)
                raise RuntimeError("TEST-ONLY worker crash")

        with _hooks.installed(**{"reconcile.customer_locked": crash_on_b}):
            with self.assertRaises(RuntimeError):
                stop_intent.reconcile_pending_stops(M2_NOW + DAY, limit=10)
        self.assertIsNotNone(Customer.objects.get(pk=a_deal.customer_id).opted_out_at)
        stop_intent.reconcile_pending_stops(M2_NOW + DAY, limit=10)  # after restart
        self.assertIsNotNone(Customer.objects.get(pk=b_deal.customer_id).opted_out_at)
        self.assertEqual(ConsentRecord.objects.filter(customer_id=a_deal.customer_id, kind="opt_out").count(), 1)


class ReconciliationWithConcurrentIntake(TransactionTestCase):
    def test_concurrent_inbound_messages_during_reconciliation(self):
        a_deal, a = make_conversation()
        c_deal, c = make_conversation()
        legacy(a, "STOP")
        gate, run = Gate("reconcile"), Runner()
        with _hooks.installed(**{"reconcile.customer_locked": gate}):
            run.start("reconcile", lambda: stop_intent.reconcile_pending_stops(M2_NOW + DAY, limit=10))
            self.assertTrue(gate.reached.wait(10))
            run.start("intake", lambda: [
                stop_intent.receive_inbound(c, reference="CA-C-1", author="customer", text="Can I pay later",
                                            now=M2_NOW + DAY),
                stop_intent.receive_inbound(c, reference="CA-C-2", author="customer", text="STOP", now=M2_NOW + DAY)])
            run.threads[-1].join(10)
            gate.release.set()
            run.join()
        self.assertEqual(run.errors, {}, run.errors)
        self.assertIsNotNone(Customer.objects.get(pk=a_deal.customer_id).opted_out_at)
        self.assertIsNotNone(Customer.objects.get(pk=c_deal.customer_id).opted_out_at)
        if scan_set_size() is None:
            self.fail("no durable screening marker: new intake rows re-enter every scan")
        self.assertEqual(scan_set_size(), 0, "intake left rows for reconciliation to rescan")


class DispatchWithBacklog(TestCase):
    def test_claim_and_send_start_refuse_outreach_despite_backlog(self):
        _, noise = make_conversation()
        legacy(noise, "What is the price", n=600)
        x_deal, x = make_conversation(issued=M2_NOW - DAY)
        legacy(x, "STOP")
        claimed = dispatch.claim_due_deals(now=M2_NOW + DAY, transport=SimulatedTransport())
        self.assertNotIn(x_deal.pk, [a.deal_id for a in claimed])
        self.assertIsNotNone(Customer.objects.get(pk=x_deal.customer_id).opted_out_at)
        y_deal, y = make_conversation(issued=M2_NOW - DAY)
        attempt = [a for a in dispatch.claim_due_deals(now=M2_NOW + DAY, transport=SimulatedTransport())
                   if a.deal_id == y_deal.pk][0]
        legacy(y, "Unsubscribe")
        self.assertIsNone(dispatch._start_send(attempt.pk, M2_NOW + DAY))
        attempt.refresh_from_db()
        self.assertEqual(attempt.state, AttemptState.CANCELLED)
        self.assertFalse(RecoveryAttempt.objects.filter(deal=y_deal, state=AttemptState.SENDING).exists())

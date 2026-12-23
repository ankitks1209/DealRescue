"""M2 contract consistency closure.

C1-C10 and K1-K4 are derived from the four FIX findings (the audit text that
names C1-C10 is not in the workspace); contracts and the full matrix are in
docs/evidence/m2/contract_consistency/00_contract_matrix.md.

1. Decision identity: a staff withdrawal carries an explicit identity from
   the Admin page that issued it. Distinct decisions advance consent
   authority, exact retries are read-only, conflicting reuse is refused.
2. Historical freshness: suppression never makes historical evidence
   current; held evidence stays uncertain until a verified renewal resolves
   it, and cannot manufacture a newer withdrawal.
3. Bounded reconciliation: the worker processes exactly the messages it
   selected; held evidence is not revisited; dispatch checks stay
   exhaustive.
"""
import itertools
import json
import re

from django.contrib.auth.models import Permission, User
from django.contrib.messages import get_messages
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
PASSWORD = "TEST-ONLY-staff-pass"
DECISION_INPUT = re.compile(r'name="decision_id" value="([^"]*)"')
_seq = itertools.count(1)


# --- helpers -----------------------------------------------------------------
def latest(cid):
    return ConsentRecord.objects.filter(customer_id=cid).order_by("-id").values_list("id", flat=True).first() or 0


def capture_renewal(cid, key):
    """Renewal evidence obtained now (submitted later)."""
    return {"evidence_key": key, "expected_consent_record_id": latest(cid), "source": "staff",
            "evidence_ref": "TEST-ONLY renewal form %s" % key, "actor": "staff-r"}


def submit(cid, evidence, now=None):
    return dispatch.record_consent_renewal(cid, now=now or M2_NOW + 3 * DAY, **evidence)


def counts(cid):
    return (ConsentRecord.objects.filter(customer_id=cid, kind="opt_out").count(),
            BusinessEvent.objects.filter(customer_id=cid, kind="consent.opt_out").count(),
            ConsentRecord.objects.filter(customer_id=cid, kind="opt_in").count())


def suppressed(cid):
    return Customer.objects.get(pk=cid).opted_out_at is not None


def staff_client(name):
    user = User.objects.create_user(name, password=PASSWORD, is_staff=True)
    user.user_permissions.set(Permission.objects.filter(content_type__app_label="recovery",
                                                        codename__in=["view_customer", "change_customer"]))
    client = Client()
    client.force_login(user)
    return client


def rendered_decision(client):
    """The decision identity on the Admin page a staff member works from
    (None if the page carries none)."""
    page = client.get("/admin/recovery/customer/")
    assert page.status_code == 200, page.status_code
    match = DECISION_INPUT.search(page.content.decode())
    return match.group(1) if match else None


def admin_withdraw(client, customer_ids, decision_id):
    data = {"action": "record_staff_opt_out", "_selected_action": [str(c) for c in customer_ids]}
    if decision_id is not None:
        data["decision_id"] = decision_id
    return client.post("/admin/recovery/customer/", data)


def errors(response):
    return [m.message for m in get_messages(response.wsgi_request) if m.level_tag == "error"]


def make_conversation(phone=None, issued=M2_NOW - DAY):
    deal = m2_deal(issued, phone=phone)
    conv = SimulatedConversation.objects.create(reference="SIM-CONV-cc%010d" % next(_seq), deal=deal,
                                                customer_id=deal.customer_id, created_at=M2_NOW)
    return deal, conv


def legacy(conv, text="STOP", n=1):
    """Rows from before intake recorded consent_basis or screened messages."""
    rows = [SimulatedInboundMessage(reference="CC-L-%d" % next(_seq), conversation=conv, author="customer",
                                    text=text, received_at=M2_NOW) for _ in range(n)]
    return SimulatedInboundMessage.objects.bulk_create(rows)


def scan_set_size():
    return SimulatedInboundMessage.objects.filter(consumed_action="", author="customer", stop_screen="").count()


def row(msg):
    return SimulatedInboundMessage.objects.values_list("consumed_action", "stop_screen").get(pk=msg.pk)


class Base:
    def setUp(self):
        self.deal = m2_deal(M2_NOW - DAY)
        dispatch.run_cycle(transport=SimulatedTransport(), now=M2_NOW)
        self.conv = SimulatedConversation.objects.get(deal=self.deal)
        self.cid = self.deal.customer_id

    def stop(self, ref=None, text="STOP", conv=None):
        return stop_intent.receive_inbound(conv or self.conv, reference=ref or "CC-S-%d" % next(_seq),
                                           author="customer", text=text, now=M2_NOW + DAY)

    def assert_refused(self, evidence, cid=None):
        cid = cid or self.cid
        before = (counts(cid), suppressed(cid))
        with self.assertRaises(dispatch.RenewalRefused), transaction.atomic():
            submit(cid, evidence)
        self.assertEqual((counts(cid), suppressed(cid)), before)

    def held_after_renewal(self):
        """Staff withdrawal, then renewal, then a legacy STOP of unknown order
        relative to the renewal: the worker holds it for review."""
        dispatch.record_opt_out(self.cid, source="staff", evidence_ref="TEST-ONLY call note", now=M2_NOW)
        submit(self.cid, capture_renewal(self.cid, "R-BASE-%d" % next(_seq)), now=M2_NOW + DAY)
        held, = legacy(self.conv)
        stop_intent.reconcile_pending_stops(M2_NOW + DAY)
        self.assertEqual(row(held), ("", stop_intent.HELD))
        self.assertFalse(suppressed(self.cid))
        return held

    def api(self, kind, ref):
        return Client().post("/api/v1/kipps/close_recovery",
                             data=json.dumps({"kind": kind, "customer_event_ref": ref}),
                             content_type="application/json", HTTP_AUTHORIZATION="Bearer %s" % SIM,
                             HTTP_X_DEALRESCUE_SIMULATED_CONVERSATION=self.conv.reference)


# --- 1. decision identity (Admin action) --------------------------------------
class DecisionIdentity(Base, TestCase):
    def setUp(self):
        super().setUp()
        self.staff_a = staff_client("staff-a")

    def test_c1_admin_withdrawal_while_suppressed_advances_authority(self):
        self.stop("CC-C1-S")
        evidence = capture_renewal(self.cid, "R-C1")
        before = counts(self.cid)
        r = admin_withdraw(self.staff_a, [self.cid], rendered_decision(self.staff_a))
        self.assertEqual(r.status_code, 302)
        self.assertEqual(errors(r), [])
        self.assertEqual(counts(self.cid), (before[0] + 1, before[1] + 1, before[2]))
        self.assert_refused(evidence)
        self.assertTrue(suppressed(self.cid))

    def test_c2_distinct_identical_admin_decisions_each_advance(self):
        self.stop("CC-C2-S")
        admin_withdraw(self.staff_a, [self.cid], rendered_decision(self.staff_a))
        between = capture_renewal(self.cid, "R-C2")
        admin_withdraw(self.staff_a, [self.cid], rendered_decision(self.staff_a))  # a new page: a new decision
        self.assertEqual(ConsentRecord.objects.filter(customer_id=self.cid, kind="opt_out", source="staff").count(), 2)
        self.assert_refused(between)
        self.assertTrue(suppressed(self.cid))

    def test_c3_exact_retry_of_an_admin_decision_is_read_only(self):
        other_deal = m2_deal(M2_NOW - DAY)
        other = other_deal.customer_id
        decision = rendered_decision(self.staff_a)
        admin_withdraw(self.staff_a, [self.cid, other], decision)
        self.assertTrue(suppressed(self.cid) and suppressed(other))
        submit(self.cid, capture_renewal(self.cid, "R-C3"))  # the customer renews afterwards
        later = m2_deal(M2_NOW + 3 * DAY, phone=Customer.objects.get(pk=self.cid).phone_e164)
        before = (counts(self.cid), counts(other), BusinessEvent.objects.count())
        r = admin_withdraw(self.staff_a, [self.cid, other], decision)  # the same page resubmitted
        self.assertEqual(r.status_code, 302)
        self.assertEqual((counts(self.cid), counts(other), BusinessEvent.objects.count()), before)
        self.assertFalse(suppressed(self.cid), "a retried decision re-suppressed a renewed customer")
        self.assertEqual(Deal.objects.get(pk=later.pk).status, DealStatus.ISSUED)
        self.assertTrue(suppressed(other))

    def test_c4_conflicting_or_missing_decision_identity_is_refused(self):
        decision = rendered_decision(self.staff_a)
        admin_withdraw(self.staff_a, [self.cid], decision)
        before = counts(self.cid)
        staff_b = staff_client("staff-b")
        r = admin_withdraw(staff_b, [self.cid], decision)  # another user reuses the identity
        self.assertEqual(counts(self.cid), before)
        self.assertTrue(errors(r), "conflicting reuse was not reported")
        untouched = m2_deal(M2_NOW - DAY).customer_id
        for bad in (None, "", "not-a-decision", decision.upper() if decision else "A" * 32, "0" * 31):
            with self.subTest(decision_id=bad):
                r = admin_withdraw(self.staff_a, [untouched], bad)
                self.assertEqual(r.status_code, 302)
                self.assertFalse(suppressed(untouched))
                self.assertEqual(counts(untouched)[:2], (0, 0))
                self.assertTrue(errors(r))

    def test_distinct_pages_carry_distinct_identities(self):
        first, second = rendered_decision(self.staff_a), rendered_decision(self.staff_a)
        self.assertIsNotNone(first)
        self.assertNotEqual(first, second)


class DecisionIdentityService(Base, TestCase):
    """The service contract behind the Admin action (all keys checked under
    the customer lock; no identity inferred from text)."""

    def test_identity_rules(self):
        dispatch.record_opt_out(self.cid, source="staff", evidence_ref="TEST-ONLY decision 1", actor="staff-a",
                                decision_key="STAFF-TEST-1", now=M2_NOW)
        base = counts(self.cid)
        # exact retry: read-only
        dispatch.record_opt_out(self.cid, source="staff", evidence_ref="TEST-ONLY decision 1", actor="staff-a",
                                decision_key="STAFF-TEST-1", now=M2_NOW + DAY)
        self.assertEqual(counts(self.cid), base)
        # conflicting reuse: other actor, other evidence
        for kwargs in ({"actor": "staff-b", "evidence_ref": "TEST-ONLY decision 1"},
                       {"actor": "staff-a", "evidence_ref": "TEST-ONLY decision 2"}):
            with self.subTest(**kwargs), self.assertRaises(dispatch.WithdrawalRefused), transaction.atomic():
                dispatch.record_opt_out(self.cid, source="staff", decision_key="STAFF-TEST-1", now=M2_NOW, **kwargs)
        self.assertEqual(counts(self.cid), base)
        # identical text without identity is a distinct decision, never inferred as a duplicate
        dispatch.record_opt_out(self.cid, source="staff", evidence_ref="TEST-ONLY decision 1", actor="staff-a",
                                now=M2_NOW + DAY)
        self.assertEqual(counts(self.cid)[:2], (base[0] + 1, base[1] + 1))
        # identities are not shared between withdrawals and renewals
        with self.assertRaises(dispatch.RenewalRefused), transaction.atomic():
            submit(self.cid, dict(capture_renewal(self.cid, "STAFF-TEST-1")))
        submit(self.cid, capture_renewal(self.cid, "R-SVC-1"))
        with self.assertRaises(dispatch.WithdrawalRefused), transaction.atomic():
            dispatch.record_opt_out(self.cid, source="staff", evidence_ref="TEST-ONLY decision 3", actor="staff-a",
                                    decision_key="R-SVC-1", now=M2_NOW + 4 * DAY)
        self.assertFalse(suppressed(self.cid))
        with self.assertRaises(ValueError):
            dispatch.record_opt_out(self.cid, source="staff", evidence_ref="x", decision_key="bad key!", now=M2_NOW)


# --- 2. historical evidence freshness ------------------------------------------
@override_settings(INTEGRATION_SIMULATOR_SECRET=SIM)
class HistoricalFreshness(Base, TestCase):
    def test_c5_held_evidence_cannot_manufacture_a_newer_withdrawal(self):
        held = self.held_after_renewal()
        staff = staff_client("staff-a")
        admin_withdraw(staff, [self.cid], rendered_decision(staff))  # a later, authoritative withdrawal
        self.assertTrue(suppressed(self.cid))
        fresh = capture_renewal(self.cid, "R-C5")  # obtained after that withdrawal
        before = counts(self.cid)
        r = self.api("opt_out", held.reference)
        self.assertEqual((r.status_code, r.json()["code"]), (409, "EVIDENCE_REVIEW_REQUIRED"))
        self.assertEqual(counts(self.cid), before, "held evidence wrote a newer withdrawal")
        self.assertEqual(row(held), ("", stop_intent.HELD))
        renewed = submit(self.cid, fresh)
        self.assertIsNone(renewed.opted_out_at, "fresh renewal evidence was invalidated")
        held.refresh_from_db()
        self.assertEqual(held.consumed_action, "review_resolved")
        self.assertEqual(held.resolved_by_consent, latest(self.cid))

    def test_c6_genuine_new_stop_stays_authoritative_beside_held_evidence(self):
        held = self.held_after_renewal()
        later = m2_deal(M2_NOW + DAY, phone=Customer.objects.get(pk=self.cid).phone_e164)
        before = counts(self.cid)
        new = self.stop("CC-C6-NEW", text="Unsubscribe")
        self.assertTrue(suppressed(self.cid))
        self.assertEqual(counts(self.cid)[:2], (before[0] + 1, before[1] + 1))
        self.assertEqual(Deal.objects.get(pk=later.pk).status, DealStatus.OPTED_OUT)
        self.assertEqual(row(new), ("opt_out", ""))
        self.assertEqual(row(held), ("", stop_intent.HELD))
        self.assertEqual(BusinessEvent.objects.filter(kind="consent.stop_review_required",
                                                      detail__inbound=held.reference).count(), 1)
        submit(self.cid, capture_renewal(self.cid, "R-C6"))
        self.assertEqual(row(held)[0], "review_resolved")
        self.assertEqual(row(new)[0], "opt_out")

    def test_c7_suppression_alone_does_not_make_historical_evidence_current(self):
        dispatch.record_opt_out(self.cid, source="staff", evidence_ref="TEST-ONLY call note", now=M2_NOW)
        old, = legacy(self.conv)
        fresh = capture_renewal(self.cid, "R-C7")  # obtained after the withdrawal
        before = counts(self.cid)
        processed = stop_intent.reconcile_pending_stops(M2_NOW + DAY)
        self.assertEqual(processed, [(old.pk, "uncertain")])
        self.assertEqual(row(old), ("", stop_intent.HELD))
        self.assertEqual(counts(self.cid), before)
        self.assertIsNone(submit(self.cid, fresh).opted_out_at)
        self.assertEqual(row(old)[0], "review_resolved")


# --- 3. bounded reconciliation -----------------------------------------------
class BoundedReconciliation(Base, TestCase):
    def test_c8_each_cycle_processes_exactly_its_selection(self):
        deal, conv = make_conversation()
        rows = legacy(conv, n=3)
        processed, sizes = [], []
        for _ in range(4):
            processed.append(stop_intent.reconcile_pending_stops(M2_NOW + DAY, limit=1))
            sizes.append(scan_set_size())
        self.assertEqual([len(p) for p in processed], [1, 1, 1, 0])
        self.assertEqual(sizes, [2, 1, 0, 0])
        self.assertEqual(processed[:3], [[(rows[0].pk, "honored")], [(rows[1].pk, "uncertain")],
                                         [(rows[2].pk, "uncertain")]])
        self.assertEqual(counts(deal.customer_id)[:2], (1, 1))

    def test_c9_worker_does_not_revisit_held_evidence(self):
        held = self.held_after_renewal()
        dispatch.record_opt_out(self.cid, source="staff", evidence_ref="TEST-ONLY second call", now=M2_NOW + 2 * DAY)
        new, = legacy(self.conv, text="Stop messaging me")
        before = counts(self.cid)
        cycle = dispatch.run_cycle(transport=SimulatedTransport(), now=M2_NOW + 2 * DAY)
        self.assertEqual(cycle["stops_reconciled"], 1)
        self.assertEqual(row(held), ("", stop_intent.HELD))
        self.assertEqual(row(new), ("", stop_intent.HELD))
        self.assertEqual(counts(self.cid), before, "the worker applied held historical evidence")
        self.assertEqual(scan_set_size(), 0)

    def test_c10_dispatch_checks_stay_exhaustive(self):
        held = self.held_after_renewal()
        due = m2_deal(M2_NOW + DAY, phone=Customer.objects.get(pk=self.cid).phone_e164)
        for n in range(3):  # due and its quotation valid throughout
            dispatch.run_cycle(transport=SimulatedTransport(), now=M2_NOW + 2 * DAY + n * DAY // 4)
        self.assertFalse(RecoveryAttempt.objects.filter(deal=due).exists())
        self.assertEqual(dispatch.eligibility(Deal.objects.get(pk=due.pk), M2_NOW + 2 * DAY + DAY // 2)[1],
                         "stop_pending_review")
        self.assertEqual(row(held), ("", stop_intent.HELD))
        # send-start: evidence that appears after authorization, behind a backlog
        y_deal, y = make_conversation()
        dispatch.record_opt_out(y_deal.customer_id, source="staff", evidence_ref="TEST-ONLY y", now=M2_NOW)
        submit(y_deal.customer_id, capture_renewal(y_deal.customer_id, "R-Y"), now=M2_NOW + DAY)
        y_due = m2_deal(M2_NOW + DAY, phone=Customer.objects.get(pk=y_deal.customer_id).phone_e164)
        attempt = [a for a in dispatch.claim_due_deals(now=M2_NOW + 3 * DAY, transport=SimulatedTransport())
                   if a.deal_id == y_due.pk][0]
        _, noise = make_conversation()
        legacy(noise, "When will it ship", n=5)
        legacy(y)
        stop_intent.reconcile_pending_stops(M2_NOW + 3 * DAY, limit=2)  # the worker has not reached it
        self.assertIsNone(dispatch._start_send(attempt.pk, M2_NOW + 3 * DAY))
        attempt.refresh_from_db()
        self.assertEqual((attempt.state, attempt.detail), (AttemptState.CANCELLED, "stop_pending_review"))
        self.assertFalse(suppressed(y_deal.customer_id))


# --- concurrency (independent connections, deterministic gates) -------------------
@override_settings(INTEGRATION_SIMULATOR_SECRET=SIM)
class ContractConcurrency(Base, TransactionTestCase):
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

    def staff_records(self):
        return ConsentRecord.objects.filter(customer_id=self.cid, kind="opt_out", source="staff").count()

    def test_k1_double_submitted_admin_decision_has_one_effect(self):
        one, two = staff_client("staff-a"), Client()
        two.force_login(User.objects.get(username="staff-a"))
        decision = rendered_decision(one)
        run = self.race("one", lambda: admin_withdraw(one, [self.cid], decision).status_code,
                        "optout.customer_locked",
                        "two", lambda: admin_withdraw(two, [self.cid], decision).status_code)
        self.assertEqual(run.errors, {}, run.errors)
        self.assertEqual((run.results["one"], run.results["two"]), (302, 302))
        self.assertEqual(self.staff_records(), 1)
        self.assertEqual(BusinessEvent.objects.filter(customer_id=self.cid, kind="consent.opt_out").count(), 1)

    def test_k2a_admin_withdrawal_commits_before_older_renewal_evidence(self):
        self.stop("CC-K2A-S")
        evidence = capture_renewal(self.cid, "R-K2A")
        staff = staff_client("staff-a")
        decision = rendered_decision(staff)
        run = self.race("admin", lambda: admin_withdraw(staff, [self.cid], decision).status_code,
                        "optout.customer_locked", "renew", lambda: submit(self.cid, evidence))
        self.assertNotIn("admin", run.errors)
        self.assertIsInstance(run.errors.get("renew"), dispatch.RenewalRefused, run.errors)
        self.assertTrue(suppressed(self.cid))
        self.assertEqual(self.staff_records(), 1)

    def test_k2b_renewal_commits_before_the_admin_withdrawal(self):
        self.stop("CC-K2B-S")
        evidence = capture_renewal(self.cid, "R-K2B")
        staff = staff_client("staff-a")
        decision = rendered_decision(staff)
        run = self.race("renew", lambda: submit(self.cid, evidence), "renewal.customer_locked",
                        "admin", lambda: admin_withdraw(staff, [self.cid], decision).status_code)
        self.assertEqual(run.errors, {}, run.errors)
        self.assertTrue(suppressed(self.cid), "the withdrawal after the renewal was lost")
        self.assertEqual(counts(self.cid), (2, 2, 2))

    def test_k3_reconciliation_does_not_reprocess_a_row_taken_by_the_api(self):
        l, = legacy(self.conv)
        run = self.race("api", lambda: self.api("opt_out", l.reference).status_code, "stop.evidence_locked",
                        "reconcile", lambda: stop_intent.reconcile_pending_stops(M2_NOW + DAY))
        self.assertEqual(run.errors, {}, run.errors)
        self.assertEqual(run.results["api"], 200)
        self.assertEqual(run.results["reconcile"], [])
        self.assertEqual(row(l), ("opt_out", ""))
        self.assertEqual(counts(self.cid)[:2], (1, 1))

    def test_k4_reconciliation_processes_only_its_selection_during_intake(self):
        l, = legacy(self.conv)
        run = self.race("reconcile", lambda: stop_intent.reconcile_pending_stops(M2_NOW + DAY),
                        "reconcile.customer_locked",
                        "intake", lambda: self.stop("CC-K4-NEW", text="Unsubscribe").pk)
        self.assertEqual(run.errors, {}, run.errors)
        self.assertEqual(run.results["reconcile"], [(l.pk, "honored")])
        self.assertEqual(row(l), ("opt_out", ""))
        self.assertEqual(SimulatedInboundMessage.objects.get(pk=run.results["intake"]).consumed_action, "opt_out")
        self.assertEqual(counts(self.cid)[:2], (2, 2))
        self.assertEqual(Deal.objects.get(pk=self.deal.pk).status, DealStatus.OPTED_OUT)

"""M2-F2: resolving a case takes the shared lock order Customer -> Deal ->
EscalationCase. Before the fix the admin action locked the case first, which
deadlocks against escalate/record_handoff_result (customer -> deal -> case)."""
from django.db import connection
from django.test import TestCase, TransactionTestCase

from recovery.models import BusinessEvent, EscalationCase
from recovery.providers import HandoffResult
from recovery.providers.simulated import SimulatedTransport
from recovery.services import _hooks, escalation
from recovery.tests.helpers import DAY, M2_NOW, m2_deal
from recovery.tests.test_m2_concurrency import Gate, Runner, wait_for_lock_waiter


class ResolveCaseUnit(TestCase):
    def setUp(self):
        self.deal = m2_deal(M2_NOW - DAY)
        self.case, _ = escalation.escalate(self.deal.pk, reason="complaint", source="staff",
                                           transport=SimulatedTransport(), now=M2_NOW)

    def test_resolves_open_case_and_records_event(self):
        later = M2_NOW.replace(hour=9)
        case = escalation.resolve_case(self.case.pk, actor="staff-a", now=later)
        self.assertEqual((case.status, case.resolved_at, case.updated_at), ("resolved", later, later))
        event = BusinessEvent.objects.get(kind="escalation.resolved")
        self.assertEqual((event.deal_id, event.customer_id, event.source), (self.deal.pk, self.deal.customer_id, "staff"))
        self.assertEqual(event.detail, {"case": self.case.reference, "by": "staff-a"})

    def test_already_resolved_case_is_unchanged_and_not_re_audited(self):
        escalation.resolve_case(self.case.pk, actor="a", now=M2_NOW)
        again = escalation.resolve_case(self.case.pk, actor="b", now=M2_NOW.replace(hour=10))
        self.assertEqual(again.resolved_at, M2_NOW)
        self.assertEqual(BusinessEvent.objects.filter(kind="escalation.resolved").count(), 1)


class ResolveCaseRaces(TransactionTestCase):
    def setUp(self):
        self.deal = m2_deal(M2_NOW - DAY)
        self.case, _ = escalation.escalate(self.deal.pk, reason="complaint", source="staff",
                                           transport=SimulatedTransport(), now=M2_NOW, request_handoff=False)

    def race(self, first, first_fn, hook, second, second_fn):
        gate, run = Gate(first), Runner()
        with _hooks.installed(**{hook: gate}):
            run.start(first, first_fn)
            self.assertTrue(gate.reached.wait(10), "%s never reached %s" % (first, hook))
            run.start(second, second_fn)
            wait_for_lock_waiter()
            gate.release.set()
            run.join()
        self.assertEqual(run.errors, {}, run.errors)
        self.assertNotEqual(run.pids[first], run.pids[second])

    def final(self):
        case = EscalationCase.objects.get(pk=self.case.pk)
        self.assertEqual(case.status, "resolved")
        self.assertIsNotNone(case.resolved_at)
        self.assertEqual(BusinessEvent.objects.filter(kind="escalation.resolved").count(), 1)
        return case

    def test_resolve_versus_handoff_result_both_orders(self):
        result = HandoffResult("confirmed")
        handoff = lambda: escalation.record_handoff_result(self.case.pk, result, simulated=True, now=M2_NOW)  # noqa
        resolve = lambda: escalation.resolve_case(self.case.pk, actor="staff-a", now=M2_NOW)  # noqa
        # handoff holds customer+deal+case locks; resolve waits, then resolves.
        self.race("handoff", handoff, "handoff.locked", "resolve", resolve)
        case = self.final()
        self.assertEqual(case.handoff_status, "simulated")

    def test_resolve_first_then_handoff_result(self):
        result = HandoffResult("confirmed")
        handoff = lambda: escalation.record_handoff_result(self.case.pk, result, simulated=True, now=M2_NOW)  # noqa
        resolve = lambda: escalation.resolve_case(self.case.pk, actor="staff-a", now=M2_NOW)  # noqa
        self.race("resolve", resolve, "resolve.locked", "handoff", handoff)
        case = self.final()
        self.assertEqual(case.handoff_status, "simulated")

    def test_resolve_versus_duplicate_escalation_no_deadlock(self):
        esc = lambda: escalation.escalate(self.deal.pk, reason="complaint", source="agent_function",  # noqa
                                          transport=SimulatedTransport(), now=M2_NOW, request_handoff=False)
        resolve = lambda: escalation.resolve_case(self.case.pk, actor="staff-a", now=M2_NOW)  # noqa
        self.race("esc", esc, "escalate.deal_locked", "resolve", resolve)
        self.assertEqual(self.final().pk, self.case.pk)
        self.assertEqual(EscalationCase.objects.filter(deal=self.deal).count(), 1)

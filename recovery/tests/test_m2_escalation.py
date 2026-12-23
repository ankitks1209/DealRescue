"""M2: human escalation and native handoff tracking (simulated only)."""
from django.db import IntegrityError, transaction
from django.test import TestCase

from recovery.models import AttemptState, Deal, DealStatus, EscalationCase, RecoveryAttempt
from recovery.providers.simulated import SimulatedTransport
from recovery.services import dispatch, escalation
from recovery.tests.helpers import DAY, M2_NOW, SECOND, m2_deal

NOW = M2_NOW


def escalate(deal, transport=None, **kw):
    args = dict(reason="price_concession", summary="TEST-ONLY: customer wants a lower price",
                constraints={"budget_paise": 5_400_000}, source="agent_function",
                transport=transport or SimulatedTransport(), now=NOW)
    args.update(kw)
    return escalation.escalate(deal.pk, **args)


class EscalationCases(TestCase):
    def test_case_persists_context_and_stops_automation_atomically(self):
        deal = m2_deal(NOW - DAY)
        dispatch.claim_due_deals(now=NOW)  # authorized, not yet sent
        t = SimulatedTransport()
        case, created = escalate(deal, transport=t)
        self.assertTrue(created)
        case.refresh_from_db()
        self.assertEqual((case.status, case.reason, case.source), ("open", "price_concession", "agent_function"))
        self.assertEqual(case.customer_id, deal.customer_id)
        self.assertEqual(case.constraints, {"budget_paise": 5_400_000})
        self.assertEqual(case.quote_context["reference"], deal.original_quote.reference)
        self.assertEqual(case.quote_context["total_payable_paise"], 6_500_000)
        self.assertNotIn("unit_net_cost_paise", str(case.quote_context))
        deal.refresh_from_db()
        self.assertEqual(deal.status, DealStatus.ESCALATED)
        self.assertEqual(RecoveryAttempt.objects.get(deal=deal).state, AttemptState.CANCELLED)
        later = SimulatedTransport()
        dispatch.run_cycle(transport=later, now=NOW + SECOND)
        self.assertEqual(later.sent, [])
        self.assertTrue(deal.events.filter(kind="escalation.created").exists())

    def test_duplicate_escalation_returns_existing_case(self):
        deal = m2_deal(NOW - DAY)
        t = SimulatedTransport()
        first, created1 = escalate(deal, transport=t)
        second, created2 = escalate(deal, transport=t, summary="TEST-ONLY repeat")
        self.assertEqual((created1, created2), (True, False))
        self.assertEqual(first.pk, second.pk)
        self.assertEqual(EscalationCase.objects.filter(deal=deal).count(), 1)
        self.assertEqual(t.handoffs, [first.pk])  # handoff requested once

    def test_database_rejects_second_open_case(self):
        deal = m2_deal(NOW - DAY)
        case, _ = escalate(deal)
        with self.assertRaises(IntegrityError), transaction.atomic():
            EscalationCase.objects.create(reference="CASE-DUP", deal=deal, customer=deal.customer, reason="other",
                                          source="staff", created_at=NOW, updated_at=NOW)

    def test_new_case_allowed_after_resolution(self):
        deal = m2_deal(NOW - DAY)
        case, _ = escalate(deal)
        EscalationCase.objects.filter(pk=case.pk).update(status="resolved", resolved_at=NOW)
        second, created = escalate(deal)
        self.assertTrue(created)
        self.assertNotEqual(second.pk, case.pk)


class NativeHandoff(TestCase):
    def test_simulated_handoff_is_never_confirmed(self):
        case, _ = escalate(m2_deal(NOW - DAY))
        case.refresh_from_db()
        self.assertEqual((case.handoff_status, case.handoff_simulated), ("simulated", True))
        with self.assertRaises(IntegrityError), transaction.atomic():
            EscalationCase.objects.filter(pk=case.pk).update(handoff_status="confirmed", handoff_evidence_ref="x")

    def test_failed_handoff_keeps_case_and_backend_suppression(self):
        deal = m2_deal(NOW - DAY)
        case, _ = escalate(deal, transport=SimulatedTransport(handoff="failed"))
        case.refresh_from_db()
        self.assertEqual((case.status, case.handoff_status), ("open", "failed"))
        deal.refresh_from_db()
        self.assertEqual(deal.status, DealStatus.ESCALATED)
        t = SimulatedTransport()
        dispatch.run_cycle(transport=t, now=NOW + SECOND)
        self.assertEqual(t.sent, [])

    def test_uncertain_handoff_recorded_as_uncertain(self):
        case, _ = escalate(m2_deal(NOW - DAY), transport=SimulatedTransport(handoff="uncertain"))
        case.refresh_from_db()
        self.assertEqual(case.handoff_status, "uncertain")

    def test_handoff_transport_error_recorded_as_failed(self):
        class Broken(SimulatedTransport):
            def request_handoff(self, case):
                raise RuntimeError("TEST-ONLY transport error")

        case, created = escalate(m2_deal(NOW - DAY), transport=Broken())
        case.refresh_from_db()
        self.assertTrue(created)
        self.assertEqual((case.status, case.handoff_status), ("open", "failed"))

    def test_worker_escalations_do_not_request_handoff(self):
        deal = m2_deal(NOW - DAY)
        t = SimulatedTransport(send="reject")
        dispatch.run_cycle(transport=t, now=NOW)
        case = EscalationCase.objects.get(deal=deal)
        self.assertEqual((case.source, case.handoff_status), ("worker", "not_requested"))
        self.assertEqual(t.handoffs, [])

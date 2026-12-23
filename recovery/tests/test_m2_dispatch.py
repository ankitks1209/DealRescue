"""M2: dispatch integrity. Uses the SIMULATED transport only; no network."""
import io
from datetime import timedelta

from django.conf import settings
from django.core.management import call_command
from django.test import TestCase

from recovery.models import (
    AttemptState, Deal, DealStatus, EscalationCase, RecoveryAttempt, SimulatedMessage,
)
from recovery.providers.simulated import SimulatedTransport
from recovery.services import dispatch
from recovery.tests.helpers import DAY, M2_NOW, SECOND, m2_deal

NOW = M2_NOW
LOOKUP = timedelta(seconds=settings.RECOVERY["LOOKUP_INTERVAL_SECONDS"])
STALE = timedelta(seconds=settings.RECOVERY["SEND_STALE_SECONDS"])


def attempt_of(deal):
    return RecoveryAttempt.objects.get(deal=deal)


class SendOutcomes(TestCase):
    def test_accepted_then_delivered_are_separate_states(self):
        deal = m2_deal(NOW - DAY)
        t = SimulatedTransport(send="accept", delivery="delivered")
        dispatch.run_cycle(transport=t, now=NOW)
        a = attempt_of(deal)
        self.assertEqual(a.state, AttemptState.PROVIDER_ACCEPTED)
        self.assertTrue(a.provider_message_id.startswith("SIM-MSG-"))
        self.assertEqual(a.delivery_status, "unknown")  # accepted is not delivered
        dispatch.run_cycle(transport=t, now=NOW + LOOKUP)
        self.assertEqual(attempt_of(deal).delivery_status, "delivered")
        self.assertEqual(t.sent, [str(a.attempt_key)])

    def test_repeated_cycles_never_resend(self):
        deal = m2_deal(NOW - DAY)
        t = SimulatedTransport()
        for i in range(6):
            dispatch.run_cycle(transport=t, now=NOW + i * LOOKUP)
        self.assertEqual(len(t.sent), 1)
        self.assertEqual(SimulatedMessage.objects.filter(conversation__deal=deal).count(), 1)
        self.assertEqual(RecoveryAttempt.objects.filter(deal=deal).count(), 1)

    def test_rejection_is_confirmed_failure_for_staff_review(self):
        deal = m2_deal(NOW - DAY)
        t = SimulatedTransport(send="reject")
        dispatch.run_cycle(transport=t, now=NOW)
        dispatch.run_cycle(transport=t, now=NOW + LOOKUP)
        self.assertEqual(attempt_of(deal).state, AttemptState.PROVIDER_REJECTED)
        case = EscalationCase.objects.get(deal=deal)
        self.assertEqual((case.reason, case.status, case.handoff_status), ("dispatch_failed", "open", "not_requested"))
        deal.refresh_from_db()
        self.assertEqual(deal.status, DealStatus.ESCALATED)
        self.assertEqual(len(t.sent), 1)

    def test_delivery_failure_recorded_and_escalated(self):
        deal = m2_deal(NOW - DAY)
        t = SimulatedTransport(delivery="failed")
        dispatch.run_cycle(transport=t, now=NOW)
        dispatch.run_cycle(transport=t, now=NOW + LOOKUP)
        a = attempt_of(deal)
        self.assertEqual((a.state, a.delivery_status), (AttemptState.PROVIDER_ACCEPTED, "failed"))
        self.assertEqual(EscalationCase.objects.get(deal=deal).reason, "delivery_failed")


class AmbiguousOutcomes(TestCase):
    def test_timeout_is_uncertain_then_reconciled_as_sent(self):
        deal = m2_deal(NOW - DAY)
        t = SimulatedTransport(send="timeout")
        dispatch.run_cycle(transport=t, now=NOW)
        self.assertEqual(attempt_of(deal).state, AttemptState.UNCERTAIN)
        dispatch.run_cycle(transport=t, now=NOW + LOOKUP)
        a = attempt_of(deal)
        self.assertEqual(a.state, AttemptState.PROVIDER_ACCEPTED)
        self.assertTrue(a.provider_message_id)
        self.assertEqual(len(t.sent), 1)

    def test_timeout_not_received_reconciled_as_not_sent_and_never_resent(self):
        deal = m2_deal(NOW - DAY)
        t = SimulatedTransport(send="timeout_not_received")
        for i in range(4):
            dispatch.run_cycle(transport=t, now=NOW + i * LOOKUP)
        self.assertEqual(attempt_of(deal).state, AttemptState.NOT_SENT)
        self.assertEqual(EscalationCase.objects.get(deal=deal).reason, "dispatch_failed")
        self.assertEqual(len(t.sent), 1)

    def test_unsupported_lookup_escalates_after_three_lookups(self):
        deal = m2_deal(NOW - DAY)
        t = SimulatedTransport(send="timeout", lookup=False)
        dispatch.run_cycle(transport=t, now=NOW)
        for i in range(1, 3):
            dispatch.run_cycle(transport=t, now=NOW + i * LOOKUP)
            self.assertFalse(EscalationCase.objects.filter(deal=deal).exists())
        dispatch.run_cycle(transport=t, now=NOW + 3 * LOOKUP)
        a = attempt_of(deal)
        self.assertEqual((a.state, a.lookup_count), (AttemptState.UNCERTAIN, 3))
        self.assertEqual(EscalationCase.objects.get(deal=deal).reason, "dispatch_uncertain")
        dispatch.run_cycle(transport=t, now=NOW + 10 * LOOKUP)
        self.assertEqual(attempt_of(deal).lookup_count, 3)
        self.assertEqual(len(t.sent), 1)

    def test_lookups_are_spaced(self):
        deal = m2_deal(NOW - DAY)
        t = SimulatedTransport(send="timeout", lookup=False)
        dispatch.run_cycle(transport=t, now=NOW)
        dispatch.run_cycle(transport=t, now=NOW + LOOKUP)
        dispatch.run_cycle(transport=t, now=NOW + LOOKUP + SECOND)
        self.assertEqual(attempt_of(deal).lookup_count, 1)


class RestartSafety(TestCase):
    def test_crash_after_authorization_before_send_sends_exactly_once_on_restart(self):
        deal = m2_deal(NOW - DAY)
        dispatch.claim_due_deals(now=NOW)  # worker dies here
        restarted = SimulatedTransport()
        dispatch.run_cycle(transport=restarted, now=NOW + SECOND)
        dispatch.run_cycle(transport=restarted, now=NOW + LOOKUP)
        self.assertEqual(len(restarted.sent), 1)
        self.assertEqual(attempt_of(deal).state, AttemptState.PROVIDER_ACCEPTED)

    def test_crash_during_send_is_never_blindly_resent(self):
        deal = m2_deal(NOW - DAY)
        dispatch.claim_due_deals(now=NOW)
        RecoveryAttempt.objects.filter(deal=deal).update(state="sending", send_started_at=NOW)
        restarted = SimulatedTransport(lookup=False)
        dispatch.run_cycle(transport=restarted, now=NOW + STALE - SECOND)
        self.assertEqual(attempt_of(deal).state, AttemptState.SENDING)  # may still be in flight elsewhere
        dispatch.run_cycle(transport=restarted, now=NOW + STALE)
        self.assertEqual(attempt_of(deal).state, AttemptState.UNCERTAIN)
        for i in range(1, 5):
            dispatch.run_cycle(transport=restarted, now=NOW + STALE + i * LOOKUP)
        self.assertEqual(restarted.sent, [])
        self.assertEqual(EscalationCase.objects.get(deal=deal).reason, "dispatch_uncertain")

    def test_crash_after_provider_accepted_reconciles_without_resend(self):
        deal = m2_deal(NOW - DAY)
        dispatch.claim_due_deals(now=NOW)
        first = SimulatedTransport(send="timeout")  # provider got it; outcome never recorded
        RecoveryAttempt.objects.filter(deal=deal).update(state="sending", send_started_at=NOW)
        from recovery.providers import OutreachMessage

        a = attempt_of(deal)
        first.send_initial_outreach(OutreachMessage(str(a.attempt_key), deal.customer.phone_e164, "t", "b",
                                                    deal.pk, deal.customer_id))
        restarted = SimulatedTransport()
        dispatch.run_cycle(transport=restarted, now=NOW + STALE)
        dispatch.run_cycle(transport=restarted, now=NOW + STALE + LOOKUP)
        self.assertEqual(attempt_of(deal).state, AttemptState.PROVIDER_ACCEPTED)
        self.assertEqual(restarted.sent, [])
        self.assertEqual(SimulatedMessage.objects.count(), 1)


class StopsBeforeSend(TestCase):
    def test_opt_out_after_authorization_cancels_unsent_attempt(self):
        deal = m2_deal(NOW - DAY)
        dispatch.claim_due_deals(now=NOW)
        dispatch.record_opt_out(deal.customer_id, source="staff", evidence_ref="TEST-ONLY call note", now=NOW)
        t = SimulatedTransport()
        dispatch.run_cycle(transport=t, now=NOW + SECOND)
        self.assertEqual(t.sent, [])
        self.assertEqual(attempt_of(deal).state, AttemptState.CANCELLED)
        deal.refresh_from_db()
        self.assertEqual(deal.status, DealStatus.OPTED_OUT)
        self.assertIsNotNone(deal.customer.opted_out_at)

    def test_quote_expiry_closes_active_recovery(self):
        deal = m2_deal(NOW - DAY)
        dispatch.run_cycle(transport=SimulatedTransport(), now=NOW)
        dispatch.run_cycle(transport=SimulatedTransport(), now=deal.original_quote.expires_at)
        deal.refresh_from_db()
        self.assertEqual(deal.status, DealStatus.EXPIRED)


class WorkerCommand(TestCase):
    def test_process_recoveries_once_uses_simulated_transport(self):
        # The command runs at wall-clock time, so the deal must be issued
        # relative to it (a fixed date expires after 72 h of calendar time).
        from django.utils import timezone

        deal = m2_deal(timezone.now() - 2 * DAY)
        out = io.StringIO()
        call_command("process_recoveries", "--once", stdout=out)
        a = attempt_of(deal)
        self.assertEqual(a.state, AttemptState.PROVIDER_ACCEPTED)
        self.assertTrue(a.is_simulated)
        self.assertIn('"simulated": true', out.getvalue())

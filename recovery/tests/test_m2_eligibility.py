"""M2: deal eligibility, idle boundaries, caps and worker claims."""
from datetime import timedelta

from django.test import TestCase, override_settings
from django.conf import settings

from recovery.models import (
    AttemptState, Customer, Deal, DealStatus, Quote, RecoveryAttempt, RecoveryControl, normalize_phone,
)
from recovery.services import dispatch
from recovery.services.deals import line_tax
from recovery.tests.helpers import DAY, M2_NOW, SECOND, m2_deal

NOW = M2_NOW


def demo_recovery(**over):
    cfg = dict(settings.RECOVERY, IDLE_SECONDS=15, SCAN_INTERVAL_SECONDS=5, LOOKUP_INTERVAL_SECONDS=5)
    cfg.update(over)
    return override_settings(RECOVERY=cfg)


class PhoneAndQuote(TestCase):
    def test_phone_normalization(self):
        for raw in ("9876543210", "09876543210", "919876543210", "+91 98765-43210", "0091 98765 43210"):
            self.assertEqual(normalize_phone(raw), "+919876543210", raw)
        for bad in ("12345", "+91 5876543210", "98765432101", "+0123456789", "phone", "+९१९८७६५४३२१०"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                normalize_phone(bad)

    def test_original_quote_snapshot_matches_independent_arithmetic(self):
        deal = m2_deal(NOW)
        quote = deal.original_quote
        independent = sum(
            l.quantity * l.unit_net_price_paise + (l.quantity * l.unit_net_price_paise * l.tax_bps + 5000) // 10000
            for l in quote.lines.all())
        self.assertEqual(quote.total_payable_paise, independent)
        self.assertEqual(quote.total_payable_paise, 6_500_000)  # synthetic INR 65,000 original
        self.assertEqual(quote.expires_at - quote.issued_at, timedelta(hours=72))
        self.assertEqual(line_tax(1000, 1800), 180)


class Eligibility(TestCase):
    def test_due_exactly_at_idle_threshold_not_one_second_before(self):
        due = m2_deal(NOW - DAY)
        early = m2_deal(NOW - DAY + SECOND)
        self.assertEqual(dispatch.eligibility(due, NOW), (True, "eligible"))
        self.assertEqual(dispatch.eligibility(early, NOW), (False, "not_idle"))

    def test_quote_expiry_is_exclusive(self):
        expired = m2_deal(NOW - timedelta(hours=72))
        valid = m2_deal(NOW - timedelta(hours=72) + SECOND)
        self.assertEqual(dispatch.eligibility(expired, NOW), (False, "quote_expired"))
        self.assertEqual(dispatch.eligibility(valid, NOW), (True, "eligible"))

    def test_missing_consent_and_opt_out(self):
        self.assertEqual(dispatch.eligibility(m2_deal(NOW - DAY, consent=False), NOW), (False, "no_consent"))
        self.assertEqual(dispatch.eligibility(m2_deal(NOW - DAY, opted_out=True), NOW), (False, "opted_out"))

    def test_stopped_statuses_are_ineligible(self):
        for status in ("escalated", "declined", "opted_out", "expired", "recovery_active"):
            deal = m2_deal(NOW - DAY)
            Deal.objects.filter(pk=deal.pk).update(status=status)
            deal.refresh_from_db()
            with self.subTest(status=status):
                self.assertEqual(dispatch.eligibility(deal, NOW), (False, "status_%s" % status))

    def test_activity_resets_idle_clock(self):
        deal = m2_deal(NOW - DAY - timedelta(hours=1))
        dispatch.record_activity(deal.pk, source="retailer_contact", now=NOW - timedelta(hours=1))
        deal.refresh_from_db()
        self.assertEqual(dispatch.eligibility(deal, NOW), (False, "not_idle"))

    def test_demo_threshold_is_15_seconds(self):
        with demo_recovery():
            self.assertEqual(dispatch.eligibility(m2_deal(NOW - timedelta(seconds=15)), NOW), (True, "eligible"))
            self.assertEqual(dispatch.eligibility(m2_deal(NOW - timedelta(seconds=14)), NOW), (False, "not_idle"))

    def test_ordinary_threshold_is_24_hours(self):
        self.assertEqual(settings.RECOVERY["IDLE_SECONDS"], 86400)
        self.assertEqual(dispatch.eligibility(m2_deal(NOW - timedelta(seconds=15)), NOW), (False, "not_idle"))


class Claims(TestCase):
    def test_claim_authorizes_one_durable_attempt(self):
        deal = m2_deal(NOW - DAY)
        claimed = dispatch.claim_due_deals(now=NOW)
        self.assertEqual(len(claimed), 1)
        attempt = RecoveryAttempt.objects.get(deal=deal)
        self.assertEqual(attempt.state, AttemptState.AUTHORIZED)
        self.assertTrue(attempt.is_simulated)
        self.assertEqual(attempt.transport, "simulated")
        deal.refresh_from_db()
        self.assertEqual(deal.status, DealStatus.RECOVERY_ACTIVE)
        self.assertEqual(dispatch.claim_due_deals(now=NOW + DAY), [])
        self.assertEqual(RecoveryAttempt.objects.filter(deal=deal).count(), 1)
        self.assertTrue(deal.events.filter(kind="recovery.authorized").exists())

    def test_ineligible_deals_never_claimed(self):
        m2_deal(NOW - DAY + SECOND)
        m2_deal(NOW - timedelta(hours=72))
        m2_deal(NOW - DAY, consent=False)
        m2_deal(NOW - DAY, opted_out=True)
        escalated = m2_deal(NOW - DAY)
        Deal.objects.filter(pk=escalated.pk).update(status="escalated")
        self.assertEqual(dispatch.claim_due_deals(now=NOW), [])
        self.assertFalse(RecoveryAttempt.objects.exists())

    def test_one_active_recovery_per_normalized_phone(self):
        first = m2_deal(NOW - DAY - SECOND, phone="+919811111111")
        second = m2_deal(NOW - DAY, phone="+919811111111")
        claimed = dispatch.claim_due_deals(now=NOW)
        self.assertEqual([a.deal_id for a in claimed], [first.pk])
        second.refresh_from_db()
        self.assertEqual(dispatch.eligibility(second, NOW), (False, "other_active_recovery"))

    def test_batch_of_five(self):
        for i in range(7):
            m2_deal(NOW - DAY - i * SECOND)
        self.assertEqual(len(dispatch.claim_due_deals(now=NOW)), 5)
        self.assertEqual(len(dispatch.claim_due_deals(now=NOW)), 2)

    def test_maximum_twenty_active(self):
        for i in range(22):
            m2_deal(NOW - DAY - i * SECOND)
        for _ in range(6):
            dispatch.claim_due_deals(now=NOW)
        self.assertEqual(Deal.objects.filter(status="recovery_active").count(), 20)
        self.assertEqual(RecoveryAttempt.objects.count(), 20)
        # Closing one active recovery frees exactly one slot.
        active = Deal.objects.filter(status="recovery_active").first()
        dispatch.record_decline(active.pk, source="staff", evidence_ref="TEST-ONLY decline note", now=NOW)
        self.assertEqual(len(dispatch.claim_due_deals(now=NOW)), 1)
        self.assertEqual(Deal.objects.filter(status="recovery_active").count(), 20)

    def test_kill_switch_stops_claims(self):
        m2_deal(NOW - DAY)
        RecoveryControl.objects.update_or_create(id=1, defaults={"automation_enabled": False})
        self.assertEqual(dispatch.claim_due_deals(now=NOW), [])
        RecoveryControl.objects.filter(id=1).update(automation_enabled=True)
        self.assertEqual(len(dispatch.claim_due_deals(now=NOW)), 1)

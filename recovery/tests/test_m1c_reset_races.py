"""M1-L closure: demo reset versus concurrent verification, and reset versus
existing M2 records.

Two real PostgreSQL connections (one per thread), deterministic gates,
bounded waits. Invariant in every order: a reset without
--force-discard-evidence never discards a verification that committed.
"""
import threading
import time

from django.db import IntegrityError, OperationalError, connection, transaction
from django.test import TestCase, TransactionTestCase

from recovery import seeding
from recovery.models import CompatibilityConfiguration, ConfigStatus, Customer, Deal, Product, Quote
from recovery.services import _hooks
from recovery.tests.helpers import DAY, M2_NOW, m2_deal, mark_verified_for_test
from recovery.tests.test_m2_concurrency import Gate, Runner

KEY_A512 = "CASE-1:1|CPU-A1:1|MB-A1:1|PSU-1:1|RAM-16:1|SSD-512:1"


def wait_blocked_or_done(thread, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not thread.is_alive():
            return False
        with connection.cursor() as cur:
            cur.execute("SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
                        "AND wait_event_type = 'Lock'")
            if cur.fetchone()[0]:
                return True
        time.sleep(0.02)
    return False


class ResetVersusVerification(TransactionTestCase):
    def setUp(self):
        seeding.load_all()
        self.cfg_pk = CompatibilityConfiguration.objects.get(canonical_key=KEY_A512).pk

    def verify(self):
        with transaction.atomic():
            mark_verified_for_test(CompatibilityConfiguration.objects.get(pk=self.cfg_pk))
            _hooks.checkpoint("verify.done")

    def reset(self, force=False):
        return lambda: seeding.reset_and_reload(force_discard_evidence=force)

    def race(self, first_name, first_fn, hook, second_name, second_fn):
        gate, run = Gate(first_name), Runner()
        with _hooks.installed(**{hook: gate}):
            run.start(first_name, first_fn)
            self.assertTrue(gate.reached.wait(10), "first thread never reached %s" % hook)
            t2 = run.start(second_name, second_fn)
            blocked = wait_blocked_or_done(t2)
            gate.release.set()
            run.join()
        return run, blocked

    def assert_invariant(self, run):
        verify_committed = "verify" not in run.errors
        if verify_committed:
            self.assertIn("reset", run.errors, "reset discarded a committed verification")
            self.assertIsInstance(run.errors["reset"], seeding.SeedError)
            self.assertTrue(CompatibilityConfiguration.objects.offerable().exists())
        else:
            self.assertIsInstance(run.errors["verify"], (IntegrityError, OperationalError))
            self.assertNotIn("reset", run.errors)

    def test_reset_checks_first_then_verification_commits(self):
        run, blocked = self.race("reset", self.reset(), "reset.checked", "verify", self.verify)
        self.assert_invariant(run)
        self.assertTrue(blocked, "verification was not serialized against the in-progress reset")

    def test_verification_holds_first_then_reset(self):
        run, blocked = self.race("verify", self.verify, "verify.done", "reset", self.reset())
        self.assert_invariant(run)
        self.assertTrue(blocked, "reset did not wait for the in-progress verification")
        self.assertEqual(list(run.errors), ["reset"])

    def test_forced_reset_checks_first_still_serialized(self):
        run, blocked = self.race("reset", self.reset(force=True), "reset.checked", "verify", self.verify)
        self.assertTrue(blocked)
        self.assertNotIn("reset", run.errors)
        self.assertIsInstance(run.errors.get("verify"), (IntegrityError, OperationalError))
        self.assertFalse(CompatibilityConfiguration.objects.offerable().exists())


class ResetVersusM2Records(TestCase):
    def test_reset_refuses_clearly_when_m2_quotes_reference_catalogue(self):
        deal = m2_deal(M2_NOW - DAY)
        before = seeding.snapshot()
        with self.assertRaises(seeding.SeedError) as ctx:
            seeding.reset_and_reload()
        self.assertIn("M2 records", str(ctx.exception))
        self.assertEqual(seeding.snapshot(), before)
        self.assertTrue(Deal.objects.filter(pk=deal.pk).exists())
        self.assertEqual(Quote.objects.get(deal=deal).lines.count(), 7)

    def test_plain_reseed_keeps_m2_records_and_quote_snapshots(self):
        deal = m2_deal(M2_NOW - DAY)
        total = deal.original_quote.total_payable_paise
        Product.objects.filter(sku="CPU-A1").update(net_unit_price_paise=1)  # catalogue drift
        seeding.load_all()
        self.assertEqual(Quote.objects.get(deal=deal).total_payable_paise, total)
        self.assertNotEqual(Product.objects.get(sku="CPU-A1").net_unit_price_paise, 1)
        self.assertEqual(Customer.objects.count(), 1)

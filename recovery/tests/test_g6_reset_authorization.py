"""M1-G6: destructive catalogue resets authorize their own target and are
serialized against M2 quotation issuance.

* ``seeding.reset_all`` and ``seeding.reset_and_reload`` verify the
  connection identity themselves (not only the seed_demo command): only the
  demo database (env demo, purpose demo) or the disposable test database.
  Only ``db_guard.fetch_identity`` is mocked to report another target; the
  writes would land in the disposable database, and the tests assert none
  happened.
* ``reset_and_reload`` locks the configuration, quote and quote line tables
  before its checks, so a quotation committed first makes the reset refuse,
  and a reset that checked first makes quotation issuance wait.
"""
import time
from unittest import mock

from django.db import IntegrityError, connection, transaction
from django.test import TransactionTestCase

from recovery import db_guard, seeding
from recovery.models import CompatibilityConfiguration, Deal, Product, Quote, QuoteLine, Scenario
from recovery.services import _hooks
from recovery.services.deals import create_deal_with_original_quote, register_customer
from recovery.tests.helpers import M2_NOW
from recovery.tests.test_f2_component_insertion import wait_blocked_or_done
from recovery.tests.test_m2_concurrency import Gate, Runner


class ResetTargetAuthorization(TransactionTestCase):
    def setUp(self):
        seeding.load_all()
        self.real = db_guard.fetch_identity(connection)
        self.before = seeding.snapshot()

    def refuses(self, fn, **identity):
        fake = dict(self.real, **identity)
        with mock.patch.object(db_guard, "fetch_identity", return_value=fake):
            with self.assertRaises(db_guard.DatabaseTargetError):
                fn()
        self.assertEqual(seeding.snapshot(), self.before, "rows changed although the target was refused")

    def test_reset_all_refuses_other_targets_before_any_delete(self):
        cases = {
            "dev": dict(database="dealrescue_dev", purpose="dev", session_purpose="dev"),
            "permanent test": dict(database="dealrescue_test", purpose="test", session_purpose="test"),
            "postgres": dict(database="postgres", purpose=None, session_purpose=None),
            "other cluster": dict(cluster_id="another-cluster"),
            "session override": dict(session_purpose="demo"),
        }
        for name, identity in cases.items():
            for fn in (seeding.reset_all, seeding.reset_and_reload):
                with self.subTest(target=name, fn=fn.__name__):
                    self.refuses(fn, **identity)

    def test_disposable_database_is_allowed(self):
        self.assertEqual(self.real["database"], db_guard.DISPOSABLE_TEST_DB_NAME)
        seeding.reset_and_reload()
        self.assertEqual(seeding.snapshot(), self.before)


class ResetVersusQuotation(TransactionTestCase):
    """Real PostgreSQL transactions on independent connections."""

    def setUp(self):
        seeding.load_all()
        brief = Scenario.objects.get(key="primary_delivered_54000").brief
        # Product objects are read before the race, as a caller holding them would.
        self.lines = [(Product.objects.get(sku=line["sku"]), line["qty"]) for line in brief["original_lines"]]
        self.catalogue = seeding.snapshot()
        self.stage = {}

    def issue(self, hold):
        def body():
            with transaction.atomic():
                customer = register_customer("+919800099901", display_name="TEST-ONLY G6",
                                             opt_in_evidence="TEST-ONLY consent", now=M2_NOW)
                self.stage["issuer"] = "issuing"
                create_deal_with_original_quote(customer, "DR-G6-0001", self.lines, now=M2_NOW)
                self.stage["issuer"] = "issued"
                if hold:
                    _hooks.checkpoint("g6.hold")
            self.stage["issuer"] = "committed"
        return body

    def race(self, first, first_fn, hook, second, second_fn):
        gate, run = Gate(first), Runner()
        with _hooks.installed(**{hook: gate}):
            t1 = run.start(first, first_fn)
            deadline = time.monotonic() + 10
            while not gate.reached.is_set() and t1.is_alive() and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(gate.reached.is_set(), "%s never reached %s" % (first, hook))
            t2 = run.start(second, second_fn)
            blocked = wait_blocked_or_done(t2)
            gate.release.set()
            run.join()
        self.assertNotEqual(run.pids[first], run.pids[second], "connections were not independent")
        self.outcome = "errors=%r; deal committed=%s; products=%d" % (
            {k: "%s: %s" % (type(v).__name__, str(v).splitlines()[0][:120]) for k, v in run.errors.items()},
            Deal.objects.filter(reference="DR-G6-0001").exists(), Product.objects.count())
        return run, blocked

    def assert_no_orphans(self):
        self.assertFalse(Quote.objects.filter(lines__isnull=True).exists(), "quotation without lines")
        self.assertFalse(QuoteLine.objects.exclude(product_id__in=Product.objects.values("pk")).exists())
        self.assertEqual(Deal.objects.count(), Quote.objects.count())

    def test_quotation_committed_first_makes_the_reset_refuse(self):
        run, blocked = self.race("issuer", self.issue(hold=True), "g6.hold",
                                 "reset", lambda: seeding.reset_and_reload())
        self.assertTrue(blocked, "reset did not wait for the in-progress quotation; " + self.outcome)
        self.assertNotIn("issuer", run.errors, repr(run.errors.get("issuer")))
        self.assertIsInstance(run.errors.get("reset"), seeding.SeedError, repr(run.errors.get("reset")))
        self.assertIn("M2 records", str(run.errors["reset"]))
        deal = Deal.objects.get(reference="DR-G6-0001")
        self.assertEqual(QuoteLine.objects.filter(quote__deal=deal).count(), 7)
        self.assertEqual(seeding.snapshot(), self.catalogue, "catalogue changed although the reset refused")
        self.assert_no_orphans()

    def test_reset_checked_first_makes_quotation_wait(self):
        run, blocked = self.race("reset", lambda: seeding.reset_and_reload(), "reset.checked",
                                 "issuer", self.issue(hold=False))
        self.assertTrue(blocked, "quotation issuance did not wait for the reset; " + self.outcome)
        self.assertNotIn("reset", run.errors, repr(run.errors.get("reset")))
        if "issuer" in run.errors:
            # It referenced products the reset replaced: rolled back as a whole.
            self.assertIsInstance(run.errors["issuer"], IntegrityError, repr(run.errors["issuer"]))
            self.assertFalse(Deal.objects.filter(reference="DR-G6-0001").exists())
        else:
            deal = Deal.objects.get(reference="DR-G6-0001")
            self.assertEqual(QuoteLine.objects.filter(quote__deal=deal).count(), 7)
        self.assertEqual(Product.objects.count(), 11)
        self.assertEqual(CompatibilityConfiguration.objects.count(), self.catalogue["counts"]["configs"])
        self.assert_no_orphans()

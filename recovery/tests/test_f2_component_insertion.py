"""F2 (strengthened in targeted finding 8): a component can only be inserted
into (or moved to) a configuration that exists and can be locked, so a
verified configuration never commits with items outside its evidence
binding.

Real PostgreSQL transactions on independent connections (one per thread,
different backend PIDs), deterministic gates, bounded waits. Each race
asserts all of:
  * the legitimate transaction committed (no error), so a test cannot pass
    because both sides failed;
  * the loser failed at the component statement itself (recorded stage),
    with SQLSTATE 23503 raised by the parent-existence guard, not later at
    COMMIT through the deferred foreign key;
  * the exact surviving configuration: verified, exactly the six core SKUs;
  * a moved component is still in its original configuration.

Mutation check (evidence only): DEALRESCUE_F2_MUTATION=1 reinstalls the 0004
item guard (no parent-existence rule) in the disposable database before each
test; these tests must then fail.
"""
import importlib
import os
import time

from django.db import IntegrityError, connection, transaction
from django.test import TransactionTestCase

from recovery import seeding
from recovery.db_guard import DISPOSABLE_TEST_DB_NAME
from recovery.models import CompatibilityConfiguration, ConfigStatus, ConfigurationItem, Product
from recovery.services import _hooks
from recovery.tests.helpers import mark_verified_for_test
from recovery.tests.test_m2_concurrency import Gate, Runner

CORE = ["CASE-1", "CPU-A1", "MB-A1", "PSU-1", "RAM-16", "SSD-512"]
KEY = "CASE-1:1|CPU-A1:1|MB-A1:1|PSU-1:1|RAM-16:1|SSD-512:1"
X = 910001  # explicit id of the configuration under attack
Y = 910002  # an unverified configuration an item can be moved out of
PARENT_GUARD_MESSAGE = "does not exist or is not committed"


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


def pid(sku):
    return Product.objects.get(sku=sku).pk


class Base(TransactionTestCase):
    def setUp(self):
        self.assertEqual(connection.settings_dict["NAME"], DISPOSABLE_TEST_DB_NAME)
        if os.environ.get("DEALRESCUE_F2_MUTATION") == "1":
            m0011 = importlib.import_module("recovery.migrations.0011_item_parent_must_exist")
            with connection.cursor() as cur:
                cur.execute(m0011.ITEM_FREEZE_0004)
        seeding.load_all()
        CompatibilityConfiguration.objects.all().delete()  # seeded rows are unverified; free their keys
        self.stage = {}

    def tearDown(self):
        for cfg in CompatibilityConfiguration.objects.filter(status=ConfigStatus.VERIFIED):
            self.assertEqual(cfg.verification_problems(), [],
                             "verified configuration %s committed with items outside its binding" % cfg.pk)

    def race(self, first_name, first_fn, second_name, second_fn):
        gate, run = Gate(first_name), Runner()
        with _hooks.installed(**{"f2.hold": gate}):
            t1 = run.start(first_name, first_fn)
            # The first transaction either reaches its gate (holding its
            # locks) or is rejected before it; both are bounded.
            deadline = time.monotonic() + 10
            while not gate.reached.is_set() and t1.is_alive() and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(gate.reached.is_set() or not t1.is_alive(), "first transaction neither held nor ended")
            t2 = run.start(second_name, second_fn)
            blocked = wait_blocked_or_done(t2)
            gate.release.set()
            run.join()
        self.assertNotEqual(run.pids[first_name], run.pids[second_name], "connections were not independent")
        return run, blocked

    # assertions ------------------------------------------------------------
    def assert_committed(self, run, name):
        self.assertNotIn(name, run.errors, "the legitimate transaction %s failed: %r" % (name, run.errors.get(name)))
        self.assertEqual(self.stage.get(name), "done")

    def assert_rejected_at_statement(self, run, name):
        self.assertIn(name, run.errors, "%s was accepted" % name)
        exc = run.errors[name]
        self.assertIsInstance(exc, IntegrityError, repr(exc))
        self.assertEqual(getattr(exc.__cause__, "sqlstate", None), "23503", repr(exc))
        self.assertIn(PARENT_GUARD_MESSAGE, str(exc))
        self.assertEqual(self.stage.get(name), "statement",
                         "%s failed after its component statement (stage %r), e.g. at COMMIT"
                         % (name, self.stage.get(name)))

    def assert_survivor(self, label=None):
        cfg = CompatibilityConfiguration.objects.get(pk=X)
        self.assertEqual(cfg.status, ConfigStatus.VERIFIED)
        if label:
            self.assertEqual(cfg.label, label)
        skus = sorted(ConfigurationItem.objects.filter(configuration_id=X).values_list("product__sku", flat=True))
        self.assertEqual(skus, sorted(CORE))
        self.assertEqual(cfg.verification_problems(), [])

    # transaction bodies -----------------------------------------------------
    def create_verified_x(self, name, hold):
        def body():
            self.stage[name] = "creating"
            with transaction.atomic():
                cfg = CompatibilityConfiguration.objects.create(id=X, canonical_key=KEY, label="F2",
                                                                status=ConfigStatus.UNVERIFIED)
                for sku in CORE:
                    ConfigurationItem.objects.create(configuration=cfg, product_id=pid(sku))
                mark_verified_for_test(cfg)
                if hold:
                    _hooks.checkpoint("f2.hold")
                self.stage[name] = "committing"
            self.stage[name] = "done"
        return body

    def insert_extra_into_x(self, name, hold):
        def body():
            with transaction.atomic():
                self.stage[name] = "statement"
                ConfigurationItem.objects.create(configuration_id=X, product_id=pid("SSD-1T"))
                self.stage[name] = "after_statement"
                if hold:
                    _hooks.checkpoint("f2.hold")
                self.stage[name] = "committing"
            self.stage[name] = "done"
        return body


class ConcurrentParentCreation(Base):
    def test_extra_item_while_parent_is_created_and_verified(self):
        run, _ = self.race("creator", self.create_verified_x("creator", hold=True),
                           "attacker", self.insert_extra_into_x("attacker", hold=False))
        self.assert_committed(run, "creator")
        self.assert_rejected_at_statement(run, "attacker")
        self.assert_survivor()

    def test_item_inserted_before_parent_commit_then_parent_verified(self):
        run, _ = self.race("attacker", self.insert_extra_into_x("attacker", hold=True),
                           "creator", self.create_verified_x("creator", hold=False))
        self.assert_rejected_at_statement(run, "attacker")
        self.assert_committed(run, "creator")
        self.assert_survivor()


class Movement(Base):
    def test_move_item_into_concurrently_created_parent(self):
        y = CompatibilityConfiguration.objects.create(id=Y, canonical_key="Y-KEY", label="Y",
                                                      status=ConfigStatus.UNVERIFIED)
        item = ConfigurationItem.objects.create(configuration=y, product_id=pid("SSD-1T"))

        def move():
            with transaction.atomic():
                self.stage["mover"] = "statement"
                moved = ConfigurationItem.objects.filter(pk=item.pk).update(configuration_id=X)
                self.stage["mover"] = "after_statement"
                self.stage["mover_rows"] = moved
            self.stage["mover"] = "done"

        run, _ = self.race("creator", self.create_verified_x("creator", hold=True), "mover", move)
        self.assert_committed(run, "creator")
        self.assert_rejected_at_statement(run, "mover")
        self.assertNotIn("mover_rows", self.stage)
        self.assertEqual(ConfigurationItem.objects.get(pk=item.pk).configuration_id, Y)
        self.assertEqual(ConfigurationItem.objects.filter(configuration_id=Y).count(), 1)
        self.assert_survivor()


class SameIdParentReplacement(Base):
    def test_item_insert_racing_same_id_parent_replacement(self):
        cfg = CompatibilityConfiguration.objects.create(id=X, canonical_key=KEY, label="old",
                                                        status=ConfigStatus.UNVERIFIED)
        for sku in CORE:
            ConfigurationItem.objects.create(configuration=cfg, product_id=pid(sku))

        def replace_and_verify():
            self.stage["replacer"] = "replacing"
            with transaction.atomic():
                with connection.cursor() as cur:
                    cur.execute("DELETE FROM recovery_compatibilityconfiguration WHERE id = %s", [X])
                new = CompatibilityConfiguration.objects.create(id=X, canonical_key=KEY, label="new",
                                                                status=ConfigStatus.UNVERIFIED)
                mark_verified_for_test(new)  # adopts the existing items under the same id
                _hooks.checkpoint("f2.hold")
                self.stage["replacer"] = "committing"
            self.stage["replacer"] = "done"

        run, blocked = self.race("replacer", replace_and_verify,
                                 "attacker", self.insert_extra_into_x("attacker", hold=False))
        self.assertTrue(blocked, "attacker should wait for the replaced parent row")
        self.assert_committed(run, "replacer")
        self.assert_rejected_at_statement(run, "attacker")
        self.assert_survivor(label="new")


class DeferredForeignKey(Base):
    def test_item_before_parent_in_one_transaction_rejected_at_the_statement(self):
        with transaction.atomic():
            # A savepoint does not check deferred constraints, so only a
            # statement-level rejection can satisfy assertRaises here.
            with self.assertRaises(IntegrityError) as ctx:
                with transaction.atomic():
                    ConfigurationItem.objects.create(configuration_id=X, product_id=pid("SSD-1T"))
            self.assertEqual(getattr(ctx.exception.__cause__, "sqlstate", None), "23503")
            self.assertIn(PARENT_GUARD_MESSAGE, str(ctx.exception))
            CompatibilityConfiguration.objects.create(id=X, canonical_key="SSD-1T:1", label="late parent",
                                                      status=ConfigStatus.UNVERIFIED)
        self.assertTrue(CompatibilityConfiguration.objects.filter(pk=X).exists())
        self.assertFalse(ConfigurationItem.objects.filter(configuration_id=X).exists())

    def test_legitimate_parent_then_items_in_one_transaction(self):
        self.create_verified_x("creator", hold=False)()
        self.assertEqual(self.stage["creator"], "done")
        self.assert_survivor()

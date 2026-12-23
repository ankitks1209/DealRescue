"""M1-L environment, database-target and schema-constraint tests.

Critical behaviours covered (risk-based TDD):
- fail-closed database target verification (cluster identity, not just port)
- the test runner refuses non-test environments
- live mode is disabled
- schema constraints: non-negative money, reserved <= on_hand, a
  configuration can only be VERIFIED with complete evidence, offerable()
  returns only VERIFIED configurations
"""
import os
from unittest import mock

from django.conf import settings
from django.db import IntegrityError, connection, transaction
from django.test import SimpleTestCase, TestCase

from recovery import db_guard
from recovery.models import (
    BusinessPolicy,
    CompatibilityConfiguration,
    ConfigStatus,
    ConfigurationItem,
    DeliveryZone,
    Inventory,
    Product,
)
from recovery.runner import GuardedTestRunner
from recovery.tests.helpers import CORE_ROLES, make_core_config, mark_verified_for_test

EXPECTED = {
    "env": "demo",
    "pg_major": 18,
    "data_dir": "/data/dealrescue",
    "cluster_id": "cluster-123",
    "port": 5433,
    "db_name": "dealrescue_demo",
    "test_db_name": "dealrescue_test_run",
    "role": "dealrescue_demo",
}

GOOD = {
    "database": "dealrescue_demo",
    "role": "dealrescue_demo",
    "server_addr": "127.0.0.1",
    "version_num": 180007,
    "data_dir": "/data/dealrescue",
    "port": 5433,
    "cluster_id": "cluster-123",
    "purpose": "demo",
    "session_purpose": "demo",
    "marker_overrides": 0,
}


class DbGuardEvaluationTests(SimpleTestCase):
    """Pure identity evaluation: every mismatch must fail closed."""

    def problems(self, **override):
        identity = dict(GOOD, **override)
        with mock.patch("os.path.realpath", side_effect=lambda p: p):
            return db_guard.evaluate_identity(identity, EXPECTED)

    def test_matching_identity_has_no_problems(self):
        self.assertEqual(self.problems(), [])

    def test_wrong_port_only_is_rejected(self):
        self.assertTrue(self.problems(port=5432))

    def test_same_port_but_other_cluster_is_rejected(self):
        # Port 5433 alone is not cluster identity.
        self.assertTrue(self.problems(cluster_id="some-other-cluster"))

    def test_missing_cluster_marker_is_rejected(self):
        self.assertTrue(self.problems(cluster_id=None))

    def test_wrong_data_directory_is_rejected(self):
        self.assertTrue(self.problems(data_dir="/opt/homebrew/var/postgresql@18"))

    def test_wrong_major_version_is_rejected(self):
        self.assertTrue(self.problems(version_num=160004))

    def test_wrong_role_is_rejected(self):
        self.assertTrue(self.problems(role="dealrescue_dev"))

    def test_wrong_database_is_rejected(self):
        self.assertTrue(self.problems(database="dealrescue_dev", purpose="dev"))

    def test_wrong_purpose_marker_is_rejected(self):
        self.assertTrue(self.problems(purpose="dev"))

    def test_missing_purpose_marker_on_named_database_is_rejected(self):
        self.assertTrue(self.problems(purpose=None))

    def test_non_loopback_server_address_is_rejected(self):
        self.assertTrue(self.problems(server_addr="10.1.2.3"))

    def test_postgres_maintenance_db_only_allowed_for_test_env(self):
        self.assertTrue(self.problems(database="postgres", purpose=None, session_purpose=None))
        test_expected = dict(EXPECTED, env="test", role="dealrescue_test", db_name="dealrescue_test",
                             allow_maintenance_db=True)
        identity = dict(GOOD, database="postgres", role="dealrescue_test", purpose=None, session_purpose=None)
        with mock.patch("os.path.realpath", side_effect=lambda p: p):
            self.assertEqual(db_guard.evaluate_identity(identity, test_expected), [])

    def test_destructive_operations_only_on_demo(self):
        for env in ("dev", "test"):
            expected = dict(EXPECTED, env=env)
            with self.assertRaises(db_guard.DatabaseTargetError):
                db_guard.assert_destructive_allowed(dict(GOOD, purpose=env), expected)
        with self.assertRaises(db_guard.DatabaseTargetError):
            db_guard.assert_destructive_allowed(dict(GOOD, purpose="dev"), EXPECTED)
        db_guard.assert_destructive_allowed(GOOD, EXPECTED)  # demo/demo passes


class DbGuardLiveConnectionTests(TestCase):
    def test_current_connection_identity_matches_expected_cluster(self):
        identity = db_guard.fetch_identity(connection)
        # The test runner uses the test environment's owner role (it creates
        # and migrates the disposable database); runtime privileges are
        # checked separately in test_m1c_privileges.
        self.assertEqual(identity["role"], "dealrescue_test_owner")
        self.assertEqual(identity["database"], settings.TEST_DB_NAME)
        self.assertEqual(db_guard.evaluate_identity(identity, settings.DEALRESCUE_EXPECTED), [])

    def test_guard_blocks_new_connection_to_unexpected_cluster(self):
        bad = dict(settings.DEALRESCUE_EXPECTED, cluster_id="not-this-cluster")
        with mock.patch.object(settings, "DEALRESCUE_EXPECTED", bad):
            with self.assertRaises(db_guard.DatabaseTargetError):
                db_guard.guard_on_connection(None, connection)


class SettingsAndRunnerTests(SimpleTestCase):
    def test_live_mode_is_disabled(self):
        self.assertIs(settings.LIVE_MODE_ENABLED, False)

    def test_live_mode_cannot_be_enabled_from_environment(self):
        with mock.patch.dict(os.environ, {"LIVE_MODE_ENABLED": "1", "DEALRESCUE_LIVE": "1"}):
            self.assertIs(settings.LIVE_MODE_ENABLED, False)

    def test_runner_refuses_non_test_environment(self):
        for env in ("dev", "demo"):
            with mock.patch.object(settings, "DEALRESCUE_ENV", env):
                with self.assertRaises(RuntimeError):
                    GuardedTestRunner()

    def test_runner_allows_test_environment(self):
        with mock.patch.object(settings, "DEALRESCUE_ENV", "test"):
            GuardedTestRunner()

    def test_this_run_is_the_test_environment(self):
        self.assertEqual(settings.DEALRESCUE_ENV, "test")
        self.assertEqual(settings.DATABASES["default"]["USER"], "dealrescue_test_owner")
        self.assertEqual(settings.DEALRESCUE_RUNTIME_DB["USER"], "dealrescue_test")


class HostCheckTests(SimpleTestCase):
    """Non-local DB hosts are rejected by configuration, before any connect."""

    def test_loopback_hosts_allowed(self):
        from config.hostcheck import require_local_db_host

        for host in ("127.0.0.1", "localhost", "::1"):
            self.assertEqual(require_local_db_host(host), host)

    def test_non_local_hosts_rejected(self):
        from django.core.exceptions import ImproperlyConfigured

        from config.hostcheck import require_local_db_host

        for host in ("10.255.255.1", "db.example.com", "0.0.0.0", "", "127.0.0.1.evil.com", "/tmp/sock"):
            with self.assertRaises(ImproperlyConfigured):
                require_local_db_host(host)


def make_product(sku="P-1", **kw):
    data = dict(
        sku=sku, name=sku, role="cpu", net_unit_price_paise=100000,
        tax_bps=1800, net_unit_cost_paise=90000,
    )
    data.update(kw)
    return Product.objects.create(**data)


class SchemaConstraintTests(TestCase):
    def assertRejected(self, func):
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                func()

    def test_unique_sku(self):
        make_product("DUP")
        self.assertRejected(lambda: make_product("DUP"))

    def test_price_must_be_positive_and_cost_nonnegative(self):
        self.assertRejected(lambda: make_product("A", net_unit_price_paise=0))
        self.assertRejected(lambda: make_product("B", net_unit_price_paise=-1))
        self.assertRejected(lambda: make_product("C", net_unit_cost_paise=-1))

    def test_tax_basis_points_range(self):
        self.assertRejected(lambda: make_product("A", tax_bps=-1))
        self.assertRejected(lambda: make_product("B", tax_bps=10001))
        make_product("Z", tax_bps=0)  # explicit zero rate is allowed

    def test_inventory_reserved_cannot_exceed_on_hand(self):
        p = make_product()
        self.assertRejected(lambda: Inventory.objects.create(product=p, on_hand=2, reserved=3))

    def test_inventory_nonnegative(self):
        p = make_product()
        self.assertRejected(lambda: Inventory.objects.create(product=p, on_hand=-1, reserved=0))
        p2 = make_product("P-2")
        self.assertRejected(lambda: Inventory.objects.create(product=p2, on_hand=1, reserved=-1))

    def test_inventory_update_cannot_break_invariant(self):
        p = make_product()
        # Corrected fixture (integrity cycle, I1): reserved must equal the active reservation lines, so the row
        # starts with none; the rejected update is unchanged.
        inv = Inventory.objects.create(product=p, on_hand=2, reserved=0)
        inv.reserved = 5
        self.assertRejected(inv.save)

    def test_policy_margin_bounds_and_unique_key(self):
        self.assertRejected(lambda: BusinessPolicy.objects.create(key="a", min_gross_margin_bps=-1))
        self.assertRejected(lambda: BusinessPolicy.objects.create(key="b", min_gross_margin_bps=10001))
        BusinessPolicy.objects.create(key="ok", min_gross_margin_bps=800)
        self.assertRejected(lambda: BusinessPolicy.objects.create(key="ok", min_gross_margin_bps=900))

    def test_delivery_zone_rules(self):
        base = dict(net_fee_paise=100, tax_bps=1200, net_cost_paise=50, lead_time_terms="x")
        self.assertRejected(lambda: DeliveryZone.objects.create(pin_code="12345", **base))
        self.assertRejected(lambda: DeliveryZone.objects.create(pin_code="12345a", **base))
        self.assertRejected(lambda: DeliveryZone.objects.create(pin_code="123456", **dict(base, net_fee_paise=-1)))
        self.assertRejected(lambda: DeliveryZone.objects.create(pin_code="123456", **dict(base, net_cost_paise=-1)))
        DeliveryZone.objects.create(pin_code="123456", **base)
        self.assertRejected(lambda: DeliveryZone.objects.create(pin_code="123456", **base))

    def test_enabled_zone_requires_retailer_backing(self):
        base = dict(net_fee_paise=100, tax_bps=1200, net_cost_paise=50, lead_time_terms="x")
        self.assertRejected(
            lambda: DeliveryZone.objects.create(pin_code="123456", enabled=True, retailer_backed=False, **base)
        )

    def test_configuration_item_quantity_bounds_and_uniqueness(self):
        p = make_product()
        cfg = CompatibilityConfiguration.objects.create(
            canonical_key="P-1:1", label="c", status=ConfigStatus.UNVERIFIED
        )
        self.assertRejected(lambda: ConfigurationItem.objects.create(configuration=cfg, product=p, quantity=0))
        self.assertRejected(lambda: ConfigurationItem.objects.create(configuration=cfg, product=p, quantity=11))
        ConfigurationItem.objects.create(configuration=cfg, product=p, quantity=1)
        self.assertRejected(lambda: ConfigurationItem.objects.create(configuration=cfg, product=p, quantity=2))

    def test_canonical_key_unique(self):
        CompatibilityConfiguration.objects.create(canonical_key="K", label="a", status="unverified")
        self.assertRejected(
            lambda: CompatibilityConfiguration.objects.create(canonical_key="K", label="b", status="unverified")
        )


class ConfigurationEvidenceTests(TestCase):
    """A configuration may only be VERIFIED with complete evidence, and only
    VERIFIED configurations may ever feed a customer offer."""

    def assertRejected(self, func):
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                func()

    def with_items(self, prefix):
        """Unverified complete-core configuration (C2-R2: a CPU-only
        configuration can no longer be verified) with a key derived from its
        items. Verification needs items, so it is applied afterwards."""
        return make_core_config({role: "%s-%s" % (prefix, role.upper()) for role in CORE_ROLES})

    def test_verified_with_complete_evidence_is_accepted(self):
        mark_verified_for_test(self.with_items("OK-1"))

    def test_verified_without_each_evidence_field_is_rejected(self):
        for i, field in enumerate(("evidence_reference", "evidence_revision", "verified_by", "verified_at")):
            blank = "" if field in ("evidence_reference", "verified_by") else None
            cfg = self.with_items("X-%d" % i)
            self.assertRejected(lambda c=cfg, f=field, b=blank: mark_verified_for_test(c, **{f: b}))

    def test_verified_requires_nonempty_coverage(self):
        cfg = self.with_items("C-1")
        self.assertRejected(lambda: mark_verified_for_test(cfg, coverage={}))

    def test_unsupported_requires_a_reason(self):
        self.assertRejected(
            lambda: CompatibilityConfiguration.objects.create(
                canonical_key="U", label="u", status=ConfigStatus.UNSUPPORTED, notes=""
            )
        )

    def test_unknown_status_rejected(self):
        self.assertRejected(
            lambda: CompatibilityConfiguration.objects.create(canonical_key="S", label="s", status="maybe")
        )

    def test_offerable_returns_only_verified(self):
        CompatibilityConfiguration.objects.create(canonical_key="A", label="a", status="unverified")
        CompatibilityConfiguration.objects.create(
            canonical_key="B", label="b", status="unsupported", notes="socket mismatch (synthetic attribute)"
        )
        verified = mark_verified_for_test(self.with_items("C-1"))
        keys = list(CompatibilityConfiguration.objects.offerable().values_list("canonical_key", flat=True))
        self.assertEqual(keys, [verified.canonical_key])

    def test_canonical_key_is_sorted_and_quantity_aware(self):
        key = CompatibilityConfiguration.build_canonical_key([("B-2", 1), ("A-1", 2)])
        self.assertEqual(key, "A-1:2|B-2:1")
        self.assertEqual(
            CompatibilityConfiguration.build_canonical_key([("A-1", 2), ("B-2", 1)]), key
        )

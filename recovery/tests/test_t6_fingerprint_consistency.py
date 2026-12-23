"""Targeted finding 6: one comparison semantics for the component state.

The evidence fingerprint hashes the jsonb *text* of product attributes, so
'650' and '650.0' give different fingerprints although jsonb equality says
they are equal. The product guard, the READ COMMITTED guard and the
Admin/ModelForm mirror must therefore treat any change of that text as a
change; otherwise a verified configuration keeps a stale fingerprint.
"""
import psycopg
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import IntegrityError, connection, transaction
from django.test import TransactionTestCase

from recovery import seeding
from recovery.models import CompatibilityConfiguration, ConfigStatus, Product
from recovery.tests.helpers import mark_verified_for_test

KEY = "CASE-1:1|CPU-A1:1|MB-A1:1|PSU-1:1|RAM-16:1|SSD-512:1"
REWRITE = """UPDATE recovery_product SET attributes = '{"rated_watts": 650.0}'::jsonb WHERE sku = 'PSU-1'"""


class Base(TransactionTestCase):
    def setUp(self):
        seeding.load_all()
        self.cfg = mark_verified_for_test(CompatibilityConfiguration.objects.get(canonical_key=KEY))

    def tearDown(self):
        for cfg in CompatibilityConfiguration.objects.filter(status=ConfigStatus.VERIFIED):
            self.assertEqual(cfg.verified_component_fingerprint, cfg.current_component_fingerprint(),
                             "verified configuration %s kept an inconsistent fingerprint" % cfg.pk)


class JsonbTextSemantics(Base):
    def test_the_two_values_are_jsonb_equal_but_fingerprint_different(self):
        with connection.cursor() as cur:
            cur.execute("""SELECT '{"rated_watts": 650}'::jsonb = '{"rated_watts": 650.0}'::jsonb,
                                  '{"rated_watts": 650}'::jsonb::text = '{"rated_watts": 650.0}'::jsonb::text""")
            self.assertEqual(cur.fetchone(), (True, False))

    def test_numerically_equal_rewrite_of_a_verified_component_is_rejected(self):
        before = self.cfg.current_component_fingerprint()
        with self.assertRaises(IntegrityError):
            with transaction.atomic(), connection.cursor() as cur:
                cur.execute(REWRITE)
        self.assertEqual(Product.objects.get(sku="PSU-1").attributes, {"rated_watts": 650})
        self.assertEqual(self.cfg.current_component_fingerprint(), before)

    def runtime_connection(self):
        """The restricted application role (M1-G8), not the owner the suite runs as."""
        db = settings.DATABASES["default"]
        creds = settings.DEALRESCUE_RUNTIME_DB
        return psycopg.connect(host=db["HOST"], port=db["PORT"], user=creds["USER"], password=creds["PASSWORD"],
                               dbname=connection.settings_dict["NAME"])

    def test_rewrite_is_refused_outside_read_committed_too(self):
        with self.runtime_connection() as conn:
            self.assertEqual(conn.execute("SELECT current_user").fetchone()[0], "dealrescue_test")
            conn.rollback()
            conn.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
            with self.assertRaises(psycopg.errors.InvalidTransactionState):
                with conn.transaction(force_rollback=True):
                    conn.execute(REWRITE)

    def test_rewrite_is_refused_for_the_runtime_role_under_read_committed(self):
        with self.runtime_connection() as conn:
            self.assertEqual(conn.execute("SELECT current_user").fetchone()[0], "dealrescue_test")
            conn.rollback()
            conn.isolation_level = psycopg.IsolationLevel.READ_COMMITTED
            with self.assertRaises(psycopg.errors.CheckViolation):
                with conn.transaction(force_rollback=True):
                    conn.execute(REWRITE)

    def test_identical_text_and_unrelated_fields_still_writable(self):
        with connection.cursor() as cur:
            cur.execute("UPDATE recovery_product SET attributes = attributes WHERE sku = 'PSU-1'")
            cur.execute("""UPDATE recovery_product SET attributes = '{ "rated_watts" :650 }'::jsonb WHERE sku = 'PSU-1'""")
        Product.objects.filter(sku="PSU-1").update(net_unit_price_paise=535715)
        self.assertEqual(Product.objects.get(sku="PSU-1").net_unit_price_paise, 535715)

    def test_admin_mirror_treats_the_rewrite_as_a_change(self):
        psu = Product.objects.get(sku="PSU-1")
        psu.attributes = {"rated_watts": 650.0}
        with self.assertRaises(ValidationError):
            psu.clean()
        psu.attributes = {"rated_watts": 650}
        psu.clean()

    def test_unrepresentable_attributes_are_a_validation_error_not_a_crash(self):
        psu = Product.objects.get(sku="PSU-1")
        for value in ({"rated_watts": float("nan")}, {"rated_watts": object()}, {"rated_watts": float("inf")}):
            with self.subTest(value=repr(value)):
                psu.attributes = value
                with self.assertRaises(ValidationError) as ctx:
                    psu.clean()
                self.assertIn("attributes", ctx.exception.message_dict)
        # The connection is still usable afterwards (the failed comparison did not abort it).
        self.assertEqual(Product.objects.get(sku="PSU-1").attributes, {"rated_watts": 650})

    def test_unverified_component_can_still_change_representation(self):
        CompatibilityConfiguration.objects.filter(pk=self.cfg.pk).update(status=ConfigStatus.UNVERIFIED)
        with connection.cursor() as cur:
            cur.execute(REWRITE)
        self.assertEqual(Product.objects.get(sku="PSU-1").attributes, {"rated_watts": 650.0})


class Migration0015PreCheck(TransactionTestCase):
    """At 0014 the rewrite is accepted (the defect); upgrading to 0015 then
    refuses until the stale verification is revoked. Disposable database only."""

    def test_upgrade_refused_while_a_verified_fingerprint_is_stale(self):
        from recovery.db_guard import DISPOSABLE_TEST_DB_NAME
        from recovery.tests.test_migration_reversal import leaf, migrate_to

        self.assertEqual(connection.settings_dict["NAME"], DISPOSABLE_TEST_DB_NAME)
        head = leaf()[1]
        # Seed with the head models first: the Product model has columns
        # (0016) that do not exist at 0014. Configuration rows are unchanged.
        seeding.load_all()
        try:
            migrate_to("0014_require_read_committed")
            cfg = mark_verified_for_test(CompatibilityConfiguration.objects.get(canonical_key=KEY))
            with connection.cursor() as cur:
                cur.execute(REWRITE)  # accepted under the 0014 guards
            self.assertNotEqual(cfg.current_component_fingerprint(), cfg.verified_component_fingerprint)
            with self.assertRaisesRegex(RuntimeError, "0015: verified configurations whose stored fingerprint"):
                migrate_to("0015_component_text_comparison")
            CompatibilityConfiguration.objects.filter(pk=cfg.pk).update(status=ConfigStatus.UNVERIFIED)
            migrate_to("0015_component_text_comparison")
        finally:
            migrate_to(head)

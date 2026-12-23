"""M1-G3: a product referenced by an issued quotation keeps its identity.

Foreign keys are DEFERRABLE INITIALLY DEFERRED, so without a guard the
restricted runtime role could delete a quoted product and insert different
hardware under the same id in one transaction (or change its sku/role in
place), silently rebinding a historical quotation. The product is quoted but
in no verified configuration, so the verified-component freeze does not
apply. Price, name and unverified attribute changes stay allowed.
"""
import psycopg
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import connection
from django.test import TransactionTestCase

from recovery import seeding
from recovery.models import CompatibilityConfiguration, ConfigStatus, Product, QuoteLine
from recovery.tests.helpers import DAY, M2_NOW, m2_deal

REINSERT = """
INSERT INTO recovery_product (id, sku, name, role, family, attributes, is_synthetic, is_optional, active,
                              delivery_eligible, net_unit_price_paise, tax_bps, net_unit_cost_paise)
VALUES (%s, 'FAKE-HW', 'different hardware', 'gpu', '', '{}', true, false, true, true, 100, 1800, 90)
"""


def runtime_connection(isolation=psycopg.IsolationLevel.READ_COMMITTED):
    db = settings.DATABASES["default"]
    creds = settings.DEALRESCUE_RUNTIME_DB
    conn = psycopg.connect(host=db["HOST"], port=db["PORT"], user=creds["USER"], password=creds["PASSWORD"],
                           dbname=connection.settings_dict["NAME"])
    assert conn.execute("SELECT current_user").fetchone()[0] == "dealrescue_test"
    conn.rollback()
    conn.isolation_level = isolation
    return conn


class QuotedProductIdentity(TransactionTestCase):
    def setUp(self):
        seeding.load_all()
        self.deal = m2_deal(M2_NOW - DAY)
        self.assertFalse(CompatibilityConfiguration.objects.filter(status=ConfigStatus.VERIFIED).exists())
        self.mon = Product.objects.get(sku="MON-1")  # quoted, in no configuration
        self.cpu = Product.objects.get(sku="CPU-A1")  # quoted, in unverified configurations
        self.lines = dict(QuoteLine.objects.filter(quote__deal=self.deal).values_list("product_id", "sku_snapshot"))

    def tearDown(self):
        # Every historical line still points at the product it was issued for.
        for product_id, sku in QuoteLine.objects.values_list("product_id", "sku_snapshot"):
            self.assertEqual(Product.objects.get(pk=product_id).sku, sku, "a quotation line was rebound")

    def assert_refused(self, statements, params, expected, isolation=psycopg.IsolationLevel.READ_COMMITTED):
        with runtime_connection(isolation) as conn:
            with self.assertRaises(psycopg.Error) as ctx:
                with conn.transaction():
                    for stmt, args in zip(statements, params):
                        conn.execute(stmt, args)
            self.assertIsInstance(ctx.exception, expected, repr(ctx.exception))
        return ctx.exception

    def test_delete_and_same_id_reinsert_of_a_quoted_product_is_refused(self):
        exc = self.assert_refused(["DELETE FROM recovery_product WHERE id = %s", REINSERT],
                                  [[self.mon.pk], [self.mon.pk]], psycopg.errors.CheckViolation)
        self.assertEqual(exc.sqlstate, "23514")
        self.assertIn("referenced by an issued quotation", str(exc))
        self.assertEqual(Product.objects.get(pk=self.mon.pk).sku, "MON-1")

    def test_sku_or_role_change_of_a_quoted_product_is_refused(self):
        for stmt in ("UPDATE recovery_product SET sku = 'FAKE-HW' WHERE id = %s",
                     "UPDATE recovery_product SET role = 'gpu' WHERE id = %s"):
            for product in (self.mon, self.cpu):
                with self.subTest(stmt=stmt, sku=product.sku):
                    exc = self.assert_refused([stmt], [[product.pk]], psycopg.errors.CheckViolation)
                    self.assertEqual(exc.sqlstate, "23514")

    def test_refused_outside_read_committed(self):
        exc = self.assert_refused(["DELETE FROM recovery_product WHERE id = %s"], [[self.mon.pk]],
                                  psycopg.errors.InvalidTransactionState,
                                  isolation=psycopg.IsolationLevel.REPEATABLE_READ)
        self.assertEqual(exc.sqlstate, "25000")

    def test_price_name_and_unverified_attributes_stay_editable(self):
        with runtime_connection() as conn:
            with conn.transaction():
                conn.execute("UPDATE recovery_product SET net_unit_price_paise = net_unit_price_paise + 1, "
                             "name = 'renamed', attributes = '{\"panel\": \"SYN-PANEL-2\"}' WHERE id = %s",
                             [self.mon.pk])
                conn.execute("UPDATE recovery_product SET attributes = '{\"socket\": \"SYN-SOCKET-1\", "
                             "\"integrated_graphics\": true, \"cooler_included\": true}' WHERE id = %s", [self.cpu.pk])
        self.assertEqual(Product.objects.get(pk=self.mon.pk).name, "renamed")

    def test_admin_mirror_refuses_sku_and_role_changes_of_quoted_products(self):
        for field, value in (("sku", "FAKE-HW"), ("role", "gpu")):
            with self.subTest(field=field):
                product = Product.objects.get(pk=self.mon.pk)
                setattr(product, field, value)
                with self.assertRaises(ValidationError):
                    product.clean()
        product = Product.objects.get(pk=self.mon.pk)
        product.net_unit_price_paise += 1
        product.clean()

"""M1-L closure: product and configuration identity cannot change under a
verified configuration.

Foreign keys are DEFERRABLE INITIALLY DEFERRED, so inside one transaction a
referenced product row can be deleted (or its primary key moved) and a
different row inserted under the old id before COMMIT. A verified
configuration would then silently point at a different product. These
tests COMMIT for real (TransactionTestCase) in the disposable test DB and
check the committed state.
"""
from django.contrib.auth.models import User
from django.db import IntegrityError, connection, transaction
from django.db.models.deletion import ProtectedError
from django.test import Client, TransactionTestCase

from recovery import seeding
from recovery.models import CompatibilityConfiguration, ConfigStatus, ConfigurationItem, Product
from recovery.tests.helpers import mark_verified_for_test

KEY_A512 = "CASE-1:1|CPU-A1:1|MB-A1:1|PSU-1:1|RAM-16:1|SSD-512:1"


def assert_no_stale_verification(test):
    for cfg in CompatibilityConfiguration.objects.filter(status=ConfigStatus.VERIFIED):
        test.assertEqual(cfg.verification_problems(), [], "stale verification committed for %s" % cfg.canonical_key)


def product_row(sku):
    with connection.cursor() as cur:
        cur.execute("SELECT * FROM recovery_product WHERE sku = %s", [sku])
        cols = [c.name for c in cur.description]
        return dict(zip(cols, cur.fetchone()))


def raw_insert_product(row):
    cols = list(row)
    with connection.cursor() as cur:
        cur.execute("INSERT INTO recovery_product (%s) VALUES (%s)" % (
            ", ".join(cols), ", ".join(["%s"] * len(cols))),
            [__import__("json").dumps(row[c]) if c == "attributes" else row[c] for c in cols])


class Base(TransactionTestCase):
    def setUp(self):
        seeding.load_all()
        self.cfg = mark_verified_for_test(CompatibilityConfiguration.objects.get(canonical_key=KEY_A512))

    def attempt(self, fn):
        """Run fn in one transaction and COMMIT; return the exception, if any."""
        try:
            with transaction.atomic():
                fn()
        except (IntegrityError, ProtectedError) as exc:
            return exc
        return None

    def tearDown(self):
        assert_no_stale_verification(self)
        self.assertEqual(CompatibilityConfiguration.objects.get(pk=self.cfg.pk).status, ConfigStatus.VERIFIED)


class ProductDeletion(Base):
    def test_orm_delete_of_component_refused(self):
        self.assertIsNotNone(self.attempt(lambda: Product.objects.filter(sku="SSD-512").delete()))

    def test_raw_delete_and_reinsert_in_one_transaction_refused(self):
        row = product_row("SSD-512")

        def swap():
            with connection.cursor() as cur:
                cur.execute("DELETE FROM recovery_product WHERE id = %s", [row["id"]])
            raw_insert_product(dict(row, sku="SSD-FAKE", attributes={"storage_interface": "OTHER"}))

        self.assertIsNotNone(self.attempt(swap), "delete-and-reinsert was committed")
        self.assertEqual(Product.objects.get(pk=row["id"]).sku, "SSD-512")

    def test_admin_delete_of_component_refused(self):
        User.objects.create_superuser("admin", password="TEST-ONLY-admin-pass")
        client = Client()
        client.login(username="admin", password="TEST-ONLY-admin-pass")
        pid = Product.objects.get(sku="SSD-512").pk
        client.post("/admin/recovery/product/", {"action": "delete_selected", "_selected_action": [pid],
                                                 "post": "yes"})
        self.assertTrue(Product.objects.filter(pk=pid).exists())


class PrimaryKeyModification(Base):
    def test_component_primary_key_move_and_reinsert_refused(self):
        row = product_row("SSD-512")

        def move():
            with connection.cursor() as cur:
                cur.execute("UPDATE recovery_product SET id = id + 100000 WHERE id = %s", [row["id"]])
                cur.execute("UPDATE recovery_product SET sku = 'SSD-MOVED' WHERE id = %s", [row["id"] + 100000])
            raw_insert_product(dict(row, sku="SSD-SWAP"))

        self.assertIsNotNone(self.attempt(move), "primary-key move and reinsert was committed")
        self.assertEqual(Product.objects.get(pk=row["id"]).sku, "SSD-512")

    def test_queryset_primary_key_update_refused_for_any_product(self):
        mon = Product.objects.get(sku="MON-1")  # not in any verified configuration
        self.assertIsNotNone(self.attempt(lambda: Product.objects.filter(pk=mon.pk).update(id=999999)))
        self.assertTrue(Product.objects.filter(pk=mon.pk).exists())


class SkuAndComponentReplacement(Base):
    def test_sku_replacement_refused(self):
        self.assertIsNotNone(self.attempt(lambda: Product.objects.filter(sku="SSD-512").update(sku="SSD-OTHER")))

    def test_component_replacement_refused(self):
        item = ConfigurationItem.objects.get(configuration=self.cfg, product__sku="SSD-512")
        other = Product.objects.get(sku="SSD-1T")
        self.assertIsNotNone(self.attempt(lambda: ConfigurationItem.objects.filter(pk=item.pk).update(product=other)))

    def test_item_delete_and_reinsert_refused(self):
        item = ConfigurationItem.objects.get(configuration=self.cfg, product__sku="SSD-512")

        def swap():
            with connection.cursor() as cur:
                cur.execute("DELETE FROM recovery_configurationitem WHERE id = %s", [item.pk])
            ConfigurationItem.objects.create(configuration=self.cfg, product=Product.objects.get(sku="SSD-1T"))

        self.assertIsNotNone(self.attempt(swap))


class VerifiedConfigurationDeletion(Base):
    def test_raw_delete_of_verified_configuration_requires_revocation(self):
        def drop():
            with connection.cursor() as cur:
                cur.execute("DELETE FROM recovery_compatibilityconfiguration WHERE id = %s", [self.cfg.pk])
                cur.execute("DELETE FROM recovery_configurationitem WHERE configuration_id = %s", [self.cfg.pk])

        self.assertIsNotNone(self.attempt(drop), "verified configuration deleted without revocation")

    def test_orm_delete_of_verified_configuration_refused(self):
        self.assertIsNotNone(self.attempt(lambda: CompatibilityConfiguration.objects.filter(pk=self.cfg.pk).delete()))

    def test_admin_refuses_deleting_verified_configuration_cleanly(self):
        User.objects.create_superuser("admin", password="TEST-ONLY-admin-pass")
        client = Client(raise_request_exception=False)
        client.login(username="admin", password="TEST-ONLY-admin-pass")
        r = client.post("/admin/recovery/compatibilityconfiguration/%d/delete/" % self.cfg.pk, {"post": "yes"})
        self.assertEqual(r.status_code, 403)


class ExplicitRevocationPath(TransactionTestCase):
    def test_revoke_change_and_reverify_is_allowed(self):
        seeding.load_all()
        cfg = mark_verified_for_test(CompatibilityConfiguration.objects.get(canonical_key=KEY_A512))
        CompatibilityConfiguration.objects.filter(pk=cfg.pk).update(status=ConfigStatus.UNVERIFIED)
        Product.objects.filter(sku="SSD-512").update(sku="SSD-512B")
        cfg = CompatibilityConfiguration.objects.get(pk=cfg.pk)
        cfg.canonical_key = cfg.derived_component_key()
        mark_verified_for_test(cfg, evidence_revision=2)
        assert_no_stale_verification(self)
        CompatibilityConfiguration.objects.filter(pk=cfg.pk).update(status=ConfigStatus.UNVERIFIED)
        CompatibilityConfiguration.objects.filter(pk=cfg.pk).delete()  # revoked first: deletion allowed
        self.assertFalse(CompatibilityConfiguration.objects.filter(pk=cfg.pk).exists())

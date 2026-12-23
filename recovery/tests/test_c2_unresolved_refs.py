"""C2-R4: verification must reject unresolved component references.

Django creates foreign keys DEFERRABLE INITIALLY DEFERRED. Inside one
transaction an item can reference a product id that does not exist yet. An
INNER JOIN in the verification trigger silently drops that item, so a key
describing only the resolved items would verify. If the product is then
created before COMMIT, the deferred FK check passes and a verified
configuration whose real item set is larger than its evidence binding is
committed.

These tests really COMMIT (TransactionTestCase) in the disposable test DB.
"""
from django.core.exceptions import ValidationError
from django.db import IntegrityError, connection, transaction
from django.test import TransactionTestCase

from recovery import seeding
from recovery.models import CompatibilityConfiguration, ConfigStatus, ConfigurationItem, Product
from recovery.tests.helpers import complete_coverage, mark_verified_for_test

KEY_A512 = "CASE-1:1|CPU-A1:1|MB-A1:1|PSU-1:1|RAM-16:1|SSD-512:1"


class UnresolvedReferenceAtVerification(TransactionTestCase):
    def setUp(self):
        seeding.load_all()
        self.cfg = CompatibilityConfiguration.objects.get(canonical_key=KEY_A512)
        with connection.cursor() as cur:
            cur.execute("SELECT COALESCE(MAX(id), 0) + 1000 FROM recovery_product")
            self.ghost_id = cur.fetchone()[0]

    def ghost_product(self):
        return Product.objects.create(
            id=self.ghost_id, sku="GHOST-1", name="TEST-ONLY ghost", role="storage",
            net_unit_price_paise=1, tax_bps=0, net_unit_cost_paise=0,
        )

    def test_unresolved_item_cannot_be_omitted_then_resolved_before_commit(self):
        verified_inside = False
        try:
            with transaction.atomic():
                ConfigurationItem.objects.create(configuration=self.cfg, product_id=self.ghost_id)
                mark_verified_for_test(self.cfg)  # key covers only the 6 resolved items
                verified_inside = True
                self.ghost_product()  # resolves the deferred FK before COMMIT
        except IntegrityError:
            pass
        self.assertFalse(verified_inside, "verification accepted an unresolved component reference")
        cfg = CompatibilityConfiguration.objects.get(pk=self.cfg.pk)
        self.assertEqual(cfg.status, ConfigStatus.UNVERIFIED)
        self.assertEqual(cfg.items.count(), 6)
        self.assertFalse(Product.objects.filter(pk=self.ghost_id).exists())

    def test_committed_state_never_has_verified_config_with_unbound_items(self):
        try:
            with transaction.atomic():
                ConfigurationItem.objects.create(configuration=self.cfg, product_id=self.ghost_id)
                mark_verified_for_test(self.cfg)
                self.ghost_product()
        except IntegrityError:
            pass
        for cfg in CompatibilityConfiguration.objects.filter(status=ConfigStatus.VERIFIED):
            self.assertEqual(cfg.derived_component_key(), cfg.canonical_key)

    def test_unresolved_reference_alone_still_fails_at_commit(self):
        # Foreign-key integrity is preserved: an item that never resolves
        # cannot be committed even without any verification.
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                ConfigurationItem.objects.create(configuration=self.cfg, product_id=self.ghost_id)
        self.assertEqual(ConfigurationItem.objects.filter(configuration=self.cfg).count(), 6)

    def test_python_validation_reports_unresolved_reference(self):
        with transaction.atomic():
            ConfigurationItem.objects.create(configuration=self.cfg, product_id=self.ghost_id)
            cfg = CompatibilityConfiguration.objects.get(pk=self.cfg.pk)
            for name, value in {
                "status": ConfigStatus.VERIFIED, "evidence_reference": "TEST-ONLY", "evidence_revision": 1,
                "verified_by": "test-suite", "verified_component_key": KEY_A512,
                "coverage": complete_coverage(),
            }.items():
                setattr(cfg, name, value)
            with self.assertRaises(ValidationError) as ctx:
                cfg.clean()
            self.assertIn("unresolved", " ".join(ctx.exception.messages))
            transaction.set_rollback(True)

    def test_resolved_verification_still_commits(self):
        with transaction.atomic():
            mark_verified_for_test(self.cfg)
        self.assertTrue(CompatibilityConfiguration.objects.offerable().filter(pk=self.cfg.pk).exists())

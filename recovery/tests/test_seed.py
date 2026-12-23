"""Seed loader and seed_demo command: repeatability, honesty, fail-closed."""
import json
import tempfile
from pathlib import Path
from unittest import mock

from django.conf import settings
from django.core.management import CommandError, call_command
from django.test import TestCase
from recovery import db_guard, seeding
from recovery.models import (
    BusinessPolicy,
    CompatibilityConfiguration,
    ConfigStatus,
    ConfigurationItem,
    DeliveryZone,
    Inventory,
    Product,
    Scenario,
)
from recovery.tests.helpers import mark_verified_for_test


class SeedLoaderTests(TestCase):
    def test_load_creates_expected_synthetic_records(self):
        seeding.load_all()
        self.assertEqual(BusinessPolicy.objects.get(key="default").min_gross_margin_bps, 800)
        self.assertEqual(Product.objects.count(), 11)
        self.assertFalse(Product.objects.filter(is_synthetic=False).exists())
        self.assertEqual(Inventory.objects.count(), 11)
        self.assertEqual(CompatibilityConfiguration.objects.count(), 5)
        self.assertEqual(Scenario.objects.count(), 2)
        self.assertEqual(DeliveryZone.objects.count(), 2)

    def test_seed_is_repeatable(self):
        seeding.load_all()
        first = seeding.snapshot()
        counts = (Product.objects.count(), ConfigurationItem.objects.count())
        seeding.load_all()
        self.assertEqual(seeding.snapshot(), first)
        self.assertEqual(counts, (Product.objects.count(), ConfigurationItem.objects.count()))

    def test_seed_never_creates_verified_configurations(self):
        seeding.load_all()
        self.assertFalse(CompatibilityConfiguration.objects.offerable().exists())
        self.assertEqual(
            set(CompatibilityConfiguration.objects.values_list("status", flat=True)),
            {ConfigStatus.UNVERIFIED, ConfigStatus.UNSUPPORTED},
        )

    def test_canonical_keys_derive_from_items(self):
        seeding.load_all()
        for cfg in CompatibilityConfiguration.objects.prefetch_related("items__product"):
            pairs = [(i.product.sku, i.quantity) for i in cfg.items.all()]
            self.assertEqual(cfg.canonical_key, CompatibilityConfiguration.build_canonical_key(pairs))

    def test_loader_refuses_fixture_that_claims_verification(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.copy_fixtures(tmp)
            comp = json.loads((Path(tmp) / "compatibility.json").read_text())
            comp["configurations"][0]["status"] = "verified"
            (Path(tmp) / "compatibility.json").write_text(json.dumps(comp))
            with self.assertRaises(seeding.SeedError):
                seeding.load_all(Path(tmp))
        self.assertEqual(Product.objects.count(), 0)  # nothing written

    def test_loader_refuses_config_missing_a_core_role(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.copy_fixtures(tmp)
            comp = json.loads((Path(tmp) / "compatibility.json").read_text())
            comp["configurations"][0]["items"] = comp["configurations"][0]["items"][:3]
            (Path(tmp) / "compatibility.json").write_text(json.dumps(comp))
            with self.assertRaises(seeding.SeedError):
                seeding.load_all(Path(tmp))
        self.assertEqual(Product.objects.count(), 0)

    def test_reseed_preserves_real_verification_evidence(self):
        seeding.load_all()
        cfg = CompatibilityConfiguration.objects.filter(status="unverified").first()
        mark_verified_for_test(cfg, evidence_revision=3)
        seeding.load_all()
        cfg.refresh_from_db()
        self.assertEqual(cfg.status, ConfigStatus.VERIFIED)
        self.assertEqual(cfg.evidence_revision, 3)

    def test_reseed_resets_drifted_catalogue_values(self):
        seeding.load_all()
        Product.objects.filter(sku="CPU-A1").update(net_unit_price_paise=1)
        seeding.load_all()
        self.assertNotEqual(Product.objects.get(sku="CPU-A1").net_unit_price_paise, 1)

    def copy_fixtures(self, tmp):
        for name in ("catalogue.json", "compatibility.json", "delivery.json", "scenarios.json"):
            (Path(tmp) / name).write_text((seeding.FIXTURES_DIR / name).read_text())


class SeedCommandTests(TestCase):
    def test_command_refuses_outside_demo_environment_and_writes_nothing(self):
        with self.assertRaises(CommandError):
            call_command("seed_demo")
        with self.assertRaises(CommandError):
            call_command("seed_demo", reset=True)
        self.assertEqual(Product.objects.count(), 0)

    def test_command_refuses_when_database_identity_is_not_demo(self):
        demo_expected = dict(settings.DEALRESCUE_EXPECTED, env="demo", role="dealrescue_demo")
        with mock.patch.object(settings, "DEALRESCUE_ENV", "demo"), mock.patch.object(
            settings, "DEALRESCUE_EXPECTED", demo_expected
        ):
            with self.assertRaises(db_guard.DatabaseTargetError):
                call_command("seed_demo")
        self.assertEqual(Product.objects.count(), 0)

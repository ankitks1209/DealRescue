"""R2: demo reset is atomic with replacement loading, and the repeatability
digest covers every deterministic fixture field.

The command is exercised inside the disposable test database. Only the
connection-identity lookup is mocked (the test DB is not the demo DB); the
real demo-only destructive guard still runs.
"""
import io
import json
import tempfile
from contextlib import ExitStack
from pathlib import Path
from unittest import mock

from django.conf import settings
from django.core.management import CommandError, call_command
from django.db import transaction
from django.test import TestCase
from django.utils import timezone

from recovery import seeding
from recovery.models import (
    BusinessPolicy,
    CompatibilityConfiguration,
    ConfigStatus,
    DeliveryZone,
    Inventory,
    Product,
    Scenario,
)
from recovery.tests.helpers import mark_verified_for_test

FIXTURE_NAMES = ("catalogue.json", "compatibility.json", "delivery.json", "scenarios.json")


class _Rollback(Exception):
    pass


class AtomicDemoReset(TestCase):
    def setUp(self):
        seeding.load_all()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        for name in FIXTURE_NAMES:
            (Path(self.tmp.name) / name).write_text((seeding.FIXTURES_DIR / name).read_text())

    def edit_fixture(self, name, mutate):
        path = Path(self.tmp.name) / name
        data = json.loads(path.read_text())
        mutate(data)
        path.write_text(json.dumps(data))

    def run_demo_seed(self, **options):
        demo_expected = dict(settings.DEALRESCUE_EXPECTED, env="demo")
        with ExitStack() as stack:
            stack.enter_context(mock.patch.object(settings, "DEALRESCUE_ENV", "demo"))
            stack.enter_context(mock.patch.object(settings, "DEALRESCUE_EXPECTED", demo_expected))
            stack.enter_context(mock.patch(
                "recovery.management.commands.seed_demo.db_guard.check_connection",
                return_value={"purpose": "demo"},
            ))
            stack.enter_context(mock.patch.object(seeding, "FIXTURES_DIR", Path(self.tmp.name)))
            call_command("seed_demo", stdout=io.StringIO(), **options)

    def assertSeedFails(self, *reasons, **options):
        """The command must fail with CommandError naming the intended reason
        (not merely 'some exception')."""
        with self.assertRaises(Exception) as ctx:
            self.run_demo_seed(**options)
        self.assertIsInstance(ctx.exception, CommandError, repr(ctx.exception))
        for reason in reasons:
            self.assertIn(reason, str(ctx.exception))

    def test_validation_failure_rolls_back_entire_reset(self):
        Inventory.objects.filter(product__sku="CPU-A1").update(on_hand=2)
        before = seeding.snapshot()
        self.edit_fixture("compatibility.json",
                          lambda d: d["configurations"][0].update(status="verified"))
        self.assertSeedFails("Seed rejected", "may not set status 'verified'", "no changes were committed",
                             reset=True)
        self.assertEqual(seeding.snapshot(), before)
        self.assertEqual(Product.objects.count(), 11)
        self.assertEqual(Inventory.objects.get(product__sku="CPU-A1").on_hand, 2)

    def test_database_error_during_replacement_rolls_back_entire_reset(self):
        # Passes loader validation but violates a DB constraint mid-load.
        before = seeding.snapshot()
        self.edit_fixture("catalogue.json",
                          lambda d: d["products"][-1].update(net_unit_price_paise=-1))
        self.assertSeedFails("Seed failed in the database (IntegrityError)", "no changes were committed",
                             reset=True)
        self.assertEqual(seeding.snapshot(), before)
        self.assertEqual(Product.objects.count(), 11)

    def test_snapshot_failure_rolls_back_reset_and_reports_failure(self):
        Inventory.objects.filter(product__sku="CPU-A1").update(on_hand=2)
        before = seeding.snapshot()
        with mock.patch.object(seeding, "snapshot", side_effect=RuntimeError("TEST-ONLY digest failure")):
            with self.assertRaises(Exception) as ctx:
                self.run_demo_seed(reset=True)
        # Data first: a failed command must not have committed the reset.
        self.assertEqual(Inventory.objects.get(product__sku="CPU-A1").on_hand, 2,
                         "reset was committed although the command failed")
        self.assertEqual(seeding.snapshot(), before)
        self.assertIsInstance(ctx.exception, CommandError, repr(ctx.exception))
        self.assertIn("Seed digest failed (RuntimeError)", str(ctx.exception))
        self.assertIn("no changes were committed", str(ctx.exception))

    def test_failed_forced_reset_preserves_verification_evidence(self):
        cfg = CompatibilityConfiguration.objects.filter(status="unverified").order_by("canonical_key").first()
        verified = mark_verified_for_test(cfg)
        self.edit_fixture("scenarios.json",
                          lambda d: d["scenarios"][0]["brief"]["original_lines"].append({"sku": "NOPE", "qty": 1}))
        self.assertSeedFails("Seed rejected", "unknown SKU NOPE", "no changes were committed",
                             reset=True, force_discard_evidence=True)
        again = CompatibilityConfiguration.objects.get(pk=verified.pk)
        self.assertEqual(again.status, ConfigStatus.VERIFIED)
        self.assertEqual(again.evidence_reference, verified.evidence_reference)
        self.assertEqual(again.evidence_revision, verified.evidence_revision)
        self.assertEqual(again.coverage, verified.coverage)

    def test_successful_reset_restores_fixture_state(self):
        expected = seeding.snapshot()
        Product.objects.filter(sku="CPU-A1").update(attributes={"socket": "drifted"})
        Inventory.objects.filter(product__sku="CPU-A1").update(on_hand=1)
        self.run_demo_seed(reset=True)
        self.assertEqual(seeding.snapshot(), expected)

    def test_forced_reset_with_valid_fixtures_discards_evidence_explicitly(self):
        cfg = CompatibilityConfiguration.objects.filter(status="unverified").first()
        mark_verified_for_test(cfg)
        self.run_demo_seed(reset=True, force_discard_evidence=True)
        self.assertFalse(CompatibilityConfiguration.objects.offerable().exists())
        self.assertEqual(Product.objects.count(), 11)

    def test_reset_still_refuses_verified_evidence_without_force(self):
        cfg = CompatibilityConfiguration.objects.filter(status="unverified").first()
        mark_verified_for_test(cfg)
        self.assertSeedFails("Verified compatibility evidence exists", "--force-discard-evidence", reset=True)
        self.assertTrue(CompatibilityConfiguration.objects.offerable().exists())


class DigestCoversDeterministicFields(TestCase):
    """Each mutation changes a deterministic seed field; the digest must change."""

    def setUp(self):
        seeding.load_all()
        self.base = seeding.snapshot()["sha256"]

    def assertDigestChanges(self, mutate):
        changed = None
        try:
            with transaction.atomic():
                mutate()
                changed = seeding.snapshot()["sha256"]
                raise _Rollback
        except _Rollback:
            pass
        self.assertNotEqual(changed, self.base)

    def test_digest_covers_all_deterministic_fields(self):
        cpu = Product.objects.filter(sku="CPU-A1")
        cfg = CompatibilityConfiguration.objects.filter(status="unverified").order_by("canonical_key")[:1]
        zone = DeliveryZone.objects.filter(pin_code="999001")
        mutations = {
            "product.attributes": lambda: cpu.update(attributes={"socket": "SYN-SOCKET-9"}),
            "product.is_synthetic": lambda: cpu.update(is_synthetic=False),
            "product.manufacturer": lambda: cpu.update(manufacturer="SYNTHETIC-2"),
            "product.hardware_model": lambda: cpu.update(hardware_model="SYN-CPU-A1-2"),
            "product.part_number": lambda: cpu.update(part_number="SYN-PN-CPU-A1-2"),
            "product.active": lambda: cpu.update(active=False),
            "product.delivery_eligible": lambda: cpu.update(delivery_eligible=False),
            "config.label": lambda: CompatibilityConfiguration.objects.filter(pk__in=cfg).update(label="changed"),
            "config.family": lambda: CompatibilityConfiguration.objects.filter(pk__in=cfg).update(family="Z"),
            "config.notes": lambda: CompatibilityConfiguration.objects.filter(pk__in=cfg).update(notes="changed"),
            "config.coverage": lambda: CompatibilityConfiguration.objects.filter(pk__in=cfg).update(coverage={"x": "y"}),
            "config.evidence_revision": lambda: CompatibilityConfiguration.objects.filter(pk__in=cfg).update(evidence_revision=9),
            "config.verified_by": lambda: CompatibilityConfiguration.objects.filter(pk__in=cfg).update(verified_by="someone"),
            "config.verified_at": lambda: CompatibilityConfiguration.objects.filter(pk__in=cfg).update(verified_at=timezone.now()),
            "zone.lead_time_terms": lambda: zone.update(lead_time_terms="changed"),
            "zone.revision": lambda: zone.update(revision=2),
            "scenario.label": lambda: Scenario.objects.filter(key="primary_delivered_54000").update(label="changed"),
            "policy.revision": lambda: BusinessPolicy.objects.update(revision=2),
        }
        for name, mutate in mutations.items():
            with self.subTest(field=name):
                self.assertDigestChanges(mutate)

"""F3: verification is bound to the compatibility-relevant state of the exact
component set, not only to SKUs and quantities.

Evidence is "prepared" against a fingerprint of the component state
(identity, quantity, role, optional flag, attributes). Submitting that
evidence after the state changed must fail, even if SKUs and quantities are
the same; the binding is never regenerated at submission time.
"""
import json

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.test import TestCase, TransactionTestCase

from recovery import seeding
from recovery.models import CompatibilityConfiguration, ConfigStatus, Inventory, Product
from recovery.services import _hooks
from recovery.tests.helpers import mark_verified_for_test, verification_fields
from recovery.tests.test_m2_concurrency import Gate, Runner

KEY_A512 = "CASE-1:1|CPU-A1:1|MB-A1:1|PSU-1:1|RAM-16:1|SSD-512:1"


def prepare(cfg):
    """What a retailer's evidence package records before submission."""
    return verification_fields(cfg)


def submit(cfg_pk, prepared, **over):
    cfg = CompatibilityConfiguration.objects.get(pk=cfg_pk)
    for name, value in dict(prepared, **over).items():
        setattr(cfg, name, value)
    cfg.save()
    return cfg


def set_attr(sku, **attrs):
    p = Product.objects.get(sku=sku)
    Product.objects.filter(pk=p.pk).update(attributes=dict(p.attributes, **attrs))


class Base(TestCase):
    def setUp(self):
        seeding.load_all()
        self.cfg = CompatibilityConfiguration.objects.get(canonical_key=KEY_A512)

    def assertRejected(self, func):
        with self.assertRaises(IntegrityError), transaction.atomic():
            func()

    def assertCleanRejects(self, prepared):
        cfg = CompatibilityConfiguration.objects.get(pk=self.cfg.pk)
        for name, value in prepared.items():
            setattr(cfg, name, value)
        with self.assertRaises(ValidationError):
            cfg.full_clean()


class StaleEvidence(Base):
    def test_cpu_socket_only_change_invalidates_prepared_evidence(self):
        prepared = prepare(self.cfg)
        set_attr("CPU-A1", socket="SYN-SOCKET-9")  # same SKU, same quantity
        self.assertEqual(CompatibilityConfiguration.objects.get(pk=self.cfg.pk).derived_component_key(), KEY_A512)
        self.assertRejected(lambda: submit(self.cfg.pk, prepared))
        self.assertCleanRejects(prepared)

    def test_other_compatibility_attribute_changes_invalidate(self):
        for sku, attrs in (("SSD-512", {"storage_interface": "SYN-STOR-9"}), ("RAM-16", {"memory_type": "SYN-MEM-9"}),
                           ("PSU-1", {"rated_watts": 450}), ("CASE-1", {"form_factor": "SYN-FORM-9"}),
                           ("MB-A1", {"memory_type": "SYN-MEM-2"})):
            with self.subTest(sku=sku):
                sid = transaction.savepoint()
                try:
                    prepared = prepare(self.cfg)
                    set_attr(sku, **attrs)
                    self.assertRejected(lambda: submit(self.cfg.pk, prepared))
                finally:
                    transaction.savepoint_rollback(sid)

    def test_revocation_then_stale_resubmission_rejected(self):
        prepared = prepare(self.cfg)
        submit(self.cfg.pk, prepared)  # genuine verification
        CompatibilityConfiguration.objects.filter(pk=self.cfg.pk).update(status=ConfigStatus.UNVERIFIED)
        set_attr("CPU-A1", socket="SYN-SOCKET-9")
        # Re-enable with the evidence (and binding) still stored on the row.
        self.assertRejected(lambda: CompatibilityConfiguration.objects.filter(pk=self.cfg.pk).update(
            status=ConfigStatus.VERIFIED))
        self.assertRejected(lambda: submit(self.cfg.pk, prepared))

    def test_genuine_reverification_after_modification(self):
        submit(self.cfg.pk, prepare(self.cfg))
        CompatibilityConfiguration.objects.filter(pk=self.cfg.pk).update(status=ConfigStatus.UNVERIFIED)
        set_attr("CPU-A1", socket="SYN-SOCKET-9")
        fresh = prepare(CompatibilityConfiguration.objects.get(pk=self.cfg.pk))
        cfg = submit(self.cfg.pk, fresh, evidence_revision=2, evidence_reference="TEST-ONLY-EVIDENCE-rev2")
        self.assertEqual(cfg.status, ConfigStatus.VERIFIED)
        self.assertEqual(cfg.verification_problems(), [])

    def test_binding_is_required_and_never_regenerated(self):
        for bad in ("", "0" * 64, "x" * 64, "ABC"):
            with self.subTest(fingerprint=bad):
                self.assertRejected(lambda b=bad: submit(self.cfg.pk, prepare(self.cfg),
                                                         verified_component_fingerprint=b))
        self.assertEqual(CompatibilityConfiguration.objects.get(pk=self.cfg.pk).status, ConfigStatus.UNVERIFIED)


class LegitimateChanges(Base):
    def test_price_cost_tax_name_active_and_stock_do_not_affect_binding(self):
        before = self.cfg.current_component_fingerprint()
        submit(self.cfg.pk, prepare(self.cfg))
        Product.objects.filter(sku="CPU-A1").update(net_unit_price_paise=123456, net_unit_cost_paise=100000,
                                                    tax_bps=500, name="SYNTHETIC renamed", active=False)
        # Corrected fixture (integrity cycle, I1): ``reserved`` belongs to reservations and cannot be written
        # directly any more; the stock change exercised here is on_hand.
        Inventory.objects.filter(product__sku="CPU-A1").update(on_hand=1)
        cfg = CompatibilityConfiguration.objects.get(pk=self.cfg.pk)
        self.assertEqual(cfg.current_component_fingerprint(), before)
        self.assertEqual(cfg.status, ConfigStatus.VERIFIED)
        self.assertEqual(cfg.verification_problems(), [])

    def test_fingerprint_tracks_every_relevant_field(self):
        base = self.cfg.current_component_fingerprint()
        self.assertRegex(base, r"^[0-9a-f]{64}$")
        changes = {
            "attributes": lambda: set_attr("CPU-A1", socket="SYN-SOCKET-9"),
            "role": lambda: Product.objects.filter(sku="SSD-512").update(role="gpu"),
            "optional": lambda: Product.objects.filter(sku="RAM-16").update(is_optional=True),
            "quantity": lambda: self.cfg.items.filter(product__sku="SSD-512").update(quantity=2),
        }
        for name, change in changes.items():
            with self.subTest(change=name):
                sid = transaction.savepoint()
                try:
                    change()
                    self.assertNotEqual(CompatibilityConfiguration.objects.get(pk=self.cfg.pk)
                                        .current_component_fingerprint(), base)
                finally:
                    transaction.savepoint_rollback(sid)


class ConcurrentModificationAfterPreparation(TransactionTestCase):
    def test_change_committed_between_preparation_and_submission(self):
        seeding.load_all()
        cfg_pk = CompatibilityConfiguration.objects.get(canonical_key=KEY_A512).pk
        gate, run = Gate("verifier"), Runner()

        def verifier():
            prepared = prepare(CompatibilityConfiguration.objects.get(pk=cfg_pk))
            _hooks.checkpoint("f3.prepared")  # evidence package handed to the retailer
            with transaction.atomic():
                submit(cfg_pk, prepared)

        with _hooks.installed(**{"f3.prepared": gate}):
            run.start("verifier", verifier)
            self.assertTrue(gate.reached.wait(10))
            run.start("editor", lambda: set_attr("CPU-A1", socket="SYN-SOCKET-9"))
            run.threads[-1].join(10)
            self.assertNotIn("editor", run.errors)
            gate.release.set()
            run.join()
        self.assertIsInstance(run.errors.get("verifier"), IntegrityError)
        self.assertEqual(CompatibilityConfiguration.objects.get(pk=cfg_pk).status, ConfigStatus.UNVERIFIED)
        self.assertNotEqual(run.pids["verifier"], run.pids["editor"])

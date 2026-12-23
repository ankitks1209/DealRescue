"""R3: complete, bound compatibility evidence.

A configuration can be VERIFIED only when:
- every coverage area has evidence or an explicit not-applicable justification,
- the evidence fields are meaningful (not blank or whitespace, revision >= 1),
- the evidence is bound to the exact canonical SKU/quantity set it has now.
While verified, its component set cannot change by any persistence path
(save, queryset update, bulk create, delete, SKU rename), so a modified
configuration can never inherit verification.

All evidence below is TEST-ONLY and exists only in the disposable test DB.
"""
import json

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.forms import modelform_factory
from django.test import TestCase

from recovery import seeding
from recovery.models import (
    COVERAGE_AREAS,
    CompatibilityConfiguration,
    ConfigStatus,
    ConfigurationItem,
    Product,
)
from recovery.tests.helpers import complete_coverage, mark_verified_for_test, verification_fields

KEY_A512 = "CASE-1:1|CPU-A1:1|MB-A1:1|PSU-1:1|RAM-16:1|SSD-512:1"
KEY_A1T = "CASE-1:1|CPU-A1:1|MB-A1:1|PSU-1:1|RAM-16:1|SSD-1T:1"


class Base(TestCase):
    def setUp(self):
        seeding.load_all()
        self.cfg = CompatibilityConfiguration.objects.get(canonical_key=KEY_A512)
        self.other = CompatibilityConfiguration.objects.get(canonical_key=KEY_A1T)

    def assertRejected(self, func):
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                func()

    def try_verify(self, **override):
        return lambda: mark_verified_for_test(
            CompatibilityConfiguration.objects.get(pk=self.cfg.pk), **override
        )


class ValidCompleteEvidence(Base):
    def test_complete_bound_evidence_is_accepted_and_offerable(self):
        verified = mark_verified_for_test(self.cfg)
        self.assertEqual(verified.status, ConfigStatus.VERIFIED)
        self.assertEqual(verified.verified_component_key, KEY_A512)
        self.assertEqual(list(CompatibilityConfiguration.objects.offerable()), [verified])

    def test_reseed_keeps_verified_record_and_its_items(self):
        mark_verified_for_test(self.cfg)
        seeding.load_all()
        cfg = CompatibilityConfiguration.objects.get(pk=self.cfg.pk)
        self.assertEqual(cfg.status, ConfigStatus.VERIFIED)
        self.assertEqual(cfg.items.count(), 6)


class IncompleteOrInvalidCoverage(Base):
    def test_each_missing_area_is_rejected(self):
        for area in COVERAGE_AREAS:
            coverage = complete_coverage()
            del coverage[area]
            with self.subTest(area=area):
                self.assertRejected(self.try_verify(coverage=coverage))

    def test_invalid_entries_are_rejected(self):
        bad_entries = {
            "unknown status": {"status": "maybe", "detail": "x"},
            "empty detail": {"status": "evidence", "detail": ""},
            "whitespace detail": {"status": "evidence", "detail": "   "},
            "missing detail": {"status": "evidence"},
            "unjustified not_applicable": {"status": "not_applicable", "detail": ""},
            "bare string": "ok",
            "null": None,
        }
        for label, entry in bad_entries.items():
            coverage = complete_coverage()
            coverage["thermal"] = entry
            with self.subTest(entry=label):
                self.assertRejected(self.try_verify(coverage=coverage))

    def test_unknown_extra_area_is_rejected(self):
        coverage = complete_coverage()
        coverage["benchmark"] = {"status": "evidence", "detail": "x"}
        self.assertRejected(self.try_verify(coverage=coverage))

    def test_invalid_evidence_fields_are_rejected(self):
        for label, override in {
            "whitespace reference": {"evidence_reference": "   "},
            "whitespace verifier": {"verified_by": "  "},
            "revision zero": {"evidence_revision": 0},
        }.items():
            with self.subTest(case=label):
                self.assertRejected(self.try_verify(**override))


class BindingToExactComponentSet(Base):
    def test_binding_key_must_equal_canonical_key(self):
        self.assertRejected(self.try_verify(verified_component_key=""))
        self.assertRejected(self.try_verify(verified_component_key=KEY_A1T))

    def test_canonical_key_must_match_actual_items(self):
        # Consistent keys that do not describe this configuration's items.
        fake = "CASE-1:1|CPU-B1:1|MB-B1:1|PSU-1:1|RAM-16:1|SSD-512:1-x"
        self.assertRejected(self.try_verify(canonical_key=fake, verified_component_key=fake))

    def test_configuration_without_items_cannot_be_verified(self):
        empty = CompatibilityConfiguration.objects.create(
            canonical_key="EMPTY", label="empty", status=ConfigStatus.UNVERIFIED
        )
        def verify():
            for k, v in verification_fields(empty).items():
                setattr(empty, k, v)
            empty.save()
        self.assertRejected(verify)

    def test_cannot_be_inserted_already_verified(self):
        self.assertRejected(lambda: CompatibilityConfiguration.objects.create(
            canonical_key="NEW", label="n", **dict(verification_fields(self.cfg), verified_component_key="NEW")
        ))


class VerifiedConfigurationCannotChange(Base):
    def setUp(self):
        super().setUp()
        self.cfg = mark_verified_for_test(self.cfg)
        self.ssd = self.cfg.items.get(product__sku="SSD-512")

    def test_add_item_rejected(self):
        mon = Product.objects.get(sku="MON-1")
        self.assertRejected(lambda: ConfigurationItem.objects.create(configuration=self.cfg, product=mon))
        self.assertRejected(lambda: ConfigurationItem.objects.bulk_create(
            [ConfigurationItem(configuration=self.cfg, product=mon)]))

    def test_change_quantity_rejected(self):
        def change():
            self.ssd.quantity = 2
            self.ssd.save()
        self.assertRejected(change)
        self.assertRejected(lambda: self.cfg.items.update(quantity=2))

    def test_swap_product_rejected(self):
        ssd1t = Product.objects.get(sku="SSD-1T")
        self.assertRejected(lambda: ConfigurationItem.objects.filter(pk=self.ssd.pk).update(product=ssd1t))

    def test_remove_item_rejected(self):
        self.assertRejected(lambda: ConfigurationItem.objects.filter(pk=self.ssd.pk).delete())

    def test_move_item_out_rejected(self):
        self.assertRejected(lambda: ConfigurationItem.objects.filter(pk=self.ssd.pk).update(configuration=self.other))

    def test_change_canonical_key_rejected(self):
        self.assertRejected(lambda: CompatibilityConfiguration.objects.filter(pk=self.cfg.pk).update(
            canonical_key=KEY_A512 + "-x"))
        self.assertRejected(lambda: CompatibilityConfiguration.objects.filter(pk=self.cfg.pk).update(
            canonical_key=KEY_A512 + "-x", verified_component_key=KEY_A512 + "-x"))

    def test_rename_component_sku_rejected(self):
        self.assertRejected(lambda: Product.objects.filter(sku="SSD-512").update(sku="SSD-512B"))

    def test_unrelated_sku_rename_allowed(self):
        Product.objects.filter(sku="MON-1").update(sku="MON-1B")

    def test_noop_item_save_is_not_a_change(self):
        self.ssd.save()

    def test_modified_configuration_does_not_inherit_verification(self):
        # Explicit revocation is the only way to edit components.
        CompatibilityConfiguration.objects.filter(pk=self.cfg.pk).update(status=ConfigStatus.UNVERIFIED)
        ConfigurationItem.objects.filter(pk=self.ssd.pk).update(product=Product.objects.get(sku="SSD-1T"))
        # Old evidence and old binding cannot be re-applied to the new set.
        self.assertRejected(lambda: CompatibilityConfiguration.objects.filter(pk=self.cfg.pk).update(
            status=ConfigStatus.VERIFIED))

    def test_revocation_then_rebinding_to_new_set_is_explicit(self):
        CompatibilityConfiguration.objects.filter(pk=self.cfg.pk).update(status=ConfigStatus.UNVERIFIED)
        self.cfg.items.filter(product__sku="SSD-512").delete()
        mon_free_ssd = Product.objects.get(sku="SSD-1T")
        ConfigurationItem.objects.create(configuration=self.cfg, product=mon_free_ssd)
        # The new set equals another existing record's key; give this one a distinct key.
        CompatibilityConfiguration.objects.filter(pk=self.other.pk).delete()
        cfg = CompatibilityConfiguration.objects.get(pk=self.cfg.pk)
        cfg.canonical_key = KEY_A1T
        mark_verified_for_test(cfg, evidence_revision=2)


class AdministrativeFormPath(Base):
    """Django Admin uses ModelForm validation; it must reject the same cases
    before saving."""

    ConfigForm = modelform_factory(CompatibilityConfiguration, fields="__all__")
    ItemForm = modelform_factory(ConfigurationItem, fields="__all__")

    def form_data(self, cfg, **override):
        data = {
            "canonical_key": cfg.canonical_key, "label": cfg.label, "family": cfg.family,
            "notes": cfg.notes,
        }
        fields = verification_fields(cfg)
        fields["coverage"] = json.dumps(fields["coverage"])
        data.update(fields)
        data.update(override)
        return data

    def test_form_rejects_incomplete_coverage(self):
        coverage = complete_coverage()
        del coverage["power"]
        form = self.ConfigForm(self.form_data(self.cfg, coverage=json.dumps(coverage)),
                               instance=self.cfg)
        self.assertFalse(form.is_valid())

    def test_form_rejects_binding_to_other_component_set(self):
        form = self.ConfigForm(self.form_data(self.cfg, verified_component_key=KEY_A1T,
                                              canonical_key=KEY_A1T + "-x"), instance=self.cfg)
        self.assertFalse(form.is_valid())

    def test_form_rejects_canonical_key_not_matching_items(self):
        fake = KEY_A512 + "-x"
        form = self.ConfigForm(self.form_data(self.cfg, canonical_key=fake, verified_component_key=fake),
                               instance=self.cfg)
        self.assertFalse(form.is_valid())

    def test_form_accepts_complete_bound_evidence(self):
        form = self.ConfigForm(self.form_data(self.cfg), instance=self.cfg)
        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        self.assertTrue(CompatibilityConfiguration.objects.offerable().filter(pk=self.cfg.pk).exists())

    def test_item_form_rejects_edit_of_verified_configuration(self):
        mark_verified_for_test(self.cfg)
        item = self.cfg.items.get(product__sku="SSD-512")
        form = self.ItemForm({"configuration": self.cfg.pk, "product": item.product_id, "quantity": 2},
                             instance=item)
        self.assertFalse(form.is_valid())

    def test_model_full_clean_rejects_unbound_verification(self):
        cfg = CompatibilityConfiguration.objects.get(pk=self.cfg.pk)
        for k, v in verification_fields(cfg, verified_component_key="").items():
            setattr(cfg, k, v)
        with self.assertRaises(ValidationError):
            cfg.full_clean()

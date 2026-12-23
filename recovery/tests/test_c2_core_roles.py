"""C2-R2: a verified configuration must be a complete desktop-PC core.

Mandatory roles: cpu, motherboard, ram, storage, psu, case.
Conditional roles (approved design: "GPU if required, cooling if required"):
- graphics: a gpu item is required unless every CPU has integrated_graphics=true;
- cooling: a cooling item is required unless every CPU has cooler_included=true.
A missing attribute fails closed (the item is then required).
Optional accessories (is_optional products, or the accessory role 'monitor')
may not be part of a verified core.
Once verified, the role, optional flag and attributes of its component
products are frozen, so verification cannot survive a change that would
break core coverage.

All products here are TEST-ONLY and exist only in the disposable test DB.
"""
import json

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.forms import modelform_factory
from django.test import TestCase

from recovery.models import CompatibilityConfiguration, ConfigStatus, Product
from recovery.tests.helpers import (
    CORE_ROLES,
    make_core_config,
    make_test_product,
    mark_verified_for_test,
    verification_fields,
)

FULL = {"cpu": "T-CPU", "motherboard": "T-MB", "ram": "T-RAM", "storage": "T-SSD", "psu": "T-PSU",
        "case": "T-CASE"}
NO_IGPU = {"T-CPU": {"attributes": {"integrated_graphics": False, "cooler_included": True}}}
NO_COOLER = {"T-CPU": {"attributes": {"integrated_graphics": True, "cooler_included": False}}}
UNKNOWN_CPU = {"T-CPU": {"attributes": {}}}


class Base(TestCase):
    def assertRejected(self, cfg):
        with self.assertRaises(IntegrityError), transaction.atomic():
            mark_verified_for_test(cfg)
        fresh = CompatibilityConfiguration.objects.get(pk=cfg.pk)
        for name, value in verification_fields(fresh).items():
            setattr(fresh, name, value)
        with self.assertRaises(ValidationError):
            fresh.full_clean()

    def assertAccepted(self, cfg):
        fresh = CompatibilityConfiguration.objects.get(pk=cfg.pk)
        for name, value in verification_fields(fresh).items():
            setattr(fresh, name, value)
        fresh.full_clean()
        verified = mark_verified_for_test(cfg)
        self.assertEqual(verified.status, ConfigStatus.VERIFIED)
        return verified


class MandatoryCore(Base):
    def test_cpu_only_configuration_rejected(self):
        self.assertRejected(make_core_config({"cpu": "T-CPU"}))

    def test_each_missing_mandatory_role_rejected(self):
        for role in CORE_ROLES:
            with self.subTest(missing=role):
                skus = {r: "%s-%s" % (s, role) for r, s in FULL.items() if r != role}
                self.assertRejected(make_core_config(skus))

    def test_complete_core_accepted(self):
        self.assertAccepted(make_core_config(FULL))

    def test_multiple_storage_items_accepted(self):
        self.assertAccepted(make_core_config(FULL, extra=[("T-SSD2", "storage", {})]))


class OptionalAccessoriesExcluded(Base):
    def test_optional_monitor_in_core_rejected(self):
        self.assertRejected(make_core_config(FULL, extra=[("T-MON", "monitor", {"is_optional": True})]))

    def test_accessory_role_rejected_even_if_not_flagged_optional(self):
        self.assertRejected(make_core_config(FULL, extra=[("T-MON", "monitor", {"is_optional": False})]))

    def test_optional_flagged_core_role_product_rejected(self):
        self.assertRejected(make_core_config(FULL, extra=[("T-SSD2", "storage", {"is_optional": True})]))

    def test_unknown_role_rejected_by_database(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            make_test_product("T-X", "speaker")


class ConditionalGraphicsAndCooling(Base):
    def test_cpu_without_integrated_graphics_needs_gpu(self):
        self.assertRejected(make_core_config(FULL, overrides=NO_IGPU))

    def test_cpu_without_integrated_graphics_with_gpu_accepted(self):
        self.assertAccepted(make_core_config(FULL, overrides=NO_IGPU, extra=[("T-GPU", "gpu", {})]))

    def test_cpu_without_cooler_needs_cooling(self):
        self.assertRejected(make_core_config(FULL, overrides=NO_COOLER))

    def test_cpu_without_cooler_with_cooling_accepted(self):
        self.assertAccepted(make_core_config(FULL, overrides=NO_COOLER, extra=[("T-COOL", "cooling", {})]))

    def test_unknown_cpu_attributes_fail_closed(self):
        self.assertRejected(make_core_config(FULL, overrides=UNKNOWN_CPU))
        self.assertAccepted(make_core_config(
            {r: s + "-B" for r, s in FULL.items()},
            overrides={"T-CPU-B": {"attributes": {}}},
            extra=[("T-GPU-B", "gpu", {}), ("T-COOL-B", "cooling", {})],
        ))

    def test_non_object_cpu_attributes_fail_closed(self):
        # JSON that is not an object must be treated as "attribute missing".
        self.assertRejected(make_core_config(FULL, overrides={"T-CPU": {"attributes": ["integrated_graphics"]}}))

    def test_gpu_allowed_when_not_required(self):
        self.assertAccepted(make_core_config(FULL, extra=[("T-GPU", "gpu", {})]))


class RoleChangesAfterVerification(Base):
    def setUp(self):
        self.cfg = self.assertAccepted(make_core_config(FULL))

    def assertFrozen(self, func):
        with self.assertRaises(IntegrityError), transaction.atomic():
            func()
        self.assertEqual(CompatibilityConfiguration.objects.get(pk=self.cfg.pk).status, ConfigStatus.VERIFIED)

    def test_component_role_change_rejected(self):
        self.assertFrozen(lambda: Product.objects.filter(sku="T-SSD").update(role="monitor"))
        self.assertFrozen(lambda: Product.objects.filter(sku="T-PSU").update(role="storage"))

    def test_component_becoming_optional_rejected(self):
        self.assertFrozen(lambda: Product.objects.filter(sku="T-RAM").update(is_optional=True))

    def test_component_attribute_change_rejected(self):
        self.assertFrozen(lambda: Product.objects.filter(sku="T-CPU").update(
            attributes={"integrated_graphics": False, "cooler_included": True}))

    def test_component_price_and_stock_fields_still_editable(self):
        Product.objects.filter(sku="T-CPU").update(net_unit_price_paise=123456, net_unit_cost_paise=100000)
        Product.objects.filter(sku="T-CPU").update(name="TEST-ONLY renamed", active=False)

    def test_unrelated_product_role_change_allowed(self):
        make_test_product("T-OTHER", "storage")
        Product.objects.filter(sku="T-OTHER").update(role="monitor", is_optional=True)

    def product_form(self, product, **changes):
        form_cls = modelform_factory(Product, fields=["sku", "name", "role", "is_optional", "attributes",
                                                      "net_unit_price_paise", "tax_bps", "net_unit_cost_paise"])
        data = {"sku": product.sku, "name": product.name, "role": product.role,
                "is_optional": product.is_optional, "attributes": json.dumps(product.attributes),
                "net_unit_price_paise": product.net_unit_price_paise, "tax_bps": product.tax_bps,
                "net_unit_cost_paise": product.net_unit_cost_paise}
        data.update(changes)
        return form_cls(data, instance=product)

    def test_admin_product_form_allows_price_change_control(self):
        cpu = Product.objects.get(sku="T-CPU")
        form = self.product_form(cpu, net_unit_price_paise=cpu.net_unit_price_paise + 100)
        self.assertTrue(form.is_valid(), form.errors)

    def test_admin_product_form_rejects_frozen_field_changes(self):
        cpu = Product.objects.get(sku="T-CPU")
        for label, changes in {
            "role": {"role": "monitor"},
            "optional": {"is_optional": True},
            "attributes": {"attributes": json.dumps({"integrated_graphics": False, "cooler_included": True})},
        }.items():
            with self.subTest(change=label):
                self.assertFalse(self.product_form(cpu, **changes).is_valid())

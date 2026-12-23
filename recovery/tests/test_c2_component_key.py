"""C2-R3: the canonical component key must be unambiguous.

The key format "SKU:qty|SKU:qty" stays unchanged. It becomes injective by
reserving ':' and '|' (and anything outside a small ASCII set) from SKUs at
the application and database levels, by validating quantities, and by
rejecting duplicate SKUs.
"""
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.test import TestCase

from recovery.models import CompatibilityConfiguration, Product
from recovery.tests.helpers import make_core_config, make_test_product, mark_verified_for_test

key = CompatibilityConfiguration.build_canonical_key

BAD_SKUS = ["A:1|B", "A:1", "A|B", "", " A1", "A1 ", "A B", "A1\n", "-A1", ".A1", "_A1",
            "CPU\u00c41", "A" * 41, "A;1", "A/1"]


class ReportedCollision(TestCase):
    def test_reported_collision_is_impossible(self):
        self.assertEqual(key([("A", 1), ("B", 1)]), "A:1|B:1")
        with self.assertRaises(ValueError):
            key([("A:1|B", 1)])

    def test_reserved_sku_rejected_by_database(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            make_test_product("A:1|B", "storage")


class InvalidIdentifiers(TestCase):
    def test_invalid_skus_rejected_by_key_builder(self):
        for sku in BAD_SKUS + [None, 1]:
            with self.subTest(sku=sku), self.assertRaises(ValueError):
                key([(sku, 1)])

    def test_invalid_skus_rejected_by_database(self):
        for sku in [s for s in BAD_SKUS if len(s) <= 40]:  # >40 is a column-length error
            with self.subTest(sku=sku):
                with self.assertRaises(IntegrityError), transaction.atomic():
                    make_test_product(sku, "storage")

    def unsaved(self, sku):
        return Product(sku=sku, name="x", role="storage", attributes={"synthetic": True},
                       net_unit_price_paise=1, tax_bps=0, net_unit_cost_paise=0)

    def test_model_validation_control_valid_sku_passes(self):
        self.unsaved("SSD-2T").full_clean()

    def test_invalid_skus_rejected_by_model_validation(self):
        for sku in BAD_SKUS:
            with self.subTest(sku=sku):
                with self.assertRaises(ValidationError) as ctx:
                    self.unsaved(sku).full_clean()
                self.assertIn("sku", ctx.exception.message_dict)

    def test_invalid_quantities_rejected(self):
        for qty in (0, 11, -1, True, "1", 1.0, None):
            with self.subTest(qty=qty), self.assertRaises(ValueError):
                key([("A1", qty)])

    def test_duplicate_sku_rejected(self):
        with self.assertRaises(ValueError):
            key([("A1", 1), ("A1", 1)])

    def test_valid_identifiers_accepted(self):
        self.assertEqual(key([("CPU-A1", 1), ("ram_16.v2", 2), ("0X", 10)]),
                         "0X:10|CPU-A1:1|ram_16.v2:2")


class EncodingProperties(TestCase):
    def test_order_independent(self):
        self.assertEqual(key([("B1", 1), ("A1", 2)]), key([("A1", 2), ("B1", 1)]))

    def test_quantity_change_changes_key(self):
        self.assertNotEqual(key([("A1", 1), ("B1", 1)]), key([("A1", 2), ("B1", 1)]))

    def test_sku_change_changes_key(self):
        self.assertNotEqual(key([("A1", 1), ("B1", 1)]), key([("A1", 1), ("B2", 1)]))


class ApplicationDatabaseAgreement(TestCase):
    """SKUs chosen so locale collation would order them differently from
    Python's code-point sort. The verification trigger derives the key in
    SQL; it must accept exactly the Python key."""

    SKUS = {"cpu": "a-z", "motherboard": "A_B", "ram": "AB", "storage": "a.b", "psu": "Z1", "case": "0x"}

    def test_python_key_matches_database_derivation(self):
        cfg = make_core_config(self.SKUS)
        self.assertEqual(cfg.canonical_key, "0x:1|AB:1|A_B:1|Z1:1|a-z:1|a.b:1")
        self.assertEqual(cfg.derived_component_key(), cfg.canonical_key)
        mark_verified_for_test(cfg)

    def test_database_rejects_any_other_ordering(self):
        cfg = make_core_config(self.SKUS)
        locale_like = "0x:1|AB:1|A_B:1|a.b:1|a-z:1|Z1:1"
        cfg.canonical_key = locale_like
        with self.assertRaises(IntegrityError), transaction.atomic():
            mark_verified_for_test(cfg)

    def test_quantity_is_part_of_database_derivation(self):
        cfg = make_core_config(self.SKUS, quantities={"AB": 2})
        self.assertIn("AB:2", cfg.canonical_key)
        mark_verified_for_test(cfg)

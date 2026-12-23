"""Independent fixture arithmetic (no application helpers imported).

The expected payable amounts below are derived from the raw JSON fixtures
with test-local integer arithmetic: net line amount = qty * net unit price;
tax = round-half-up(net * bps / 10000) per line; payable = sum(net + tax) plus
the delivery service line. Nothing is hardcoded in production code.
"""
import json
from pathlib import Path

from django.test import SimpleTestCase

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures"


def load(name):
    return json.loads((FIXTURES / name).read_text())


def tax(net, bps):
    return (net * bps + 5000) // 10000  # half-up on non-negative integers


class FixtureArithmetic(SimpleTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.cat = load("catalogue.json")
        cls.products = {p["sku"]: p for p in cls.cat["products"]}
        cls.comp = load("compatibility.json")
        cls.delivery = load("delivery.json")
        cls.scen = load("scenarios.json")
        cls.configs = {c["code"]: c for c in cls.comp["configurations"]}

    def lines(self, items):
        return [(self.products[i["sku"]], i["qty"]) for i in items]

    def merch_gross(self, items):
        total = 0
        for p, q in self.lines(items):
            net = q * p["net_unit_price_paise"]
            total += net + tax(net, p["tax_bps"])
        return total

    def merch_net_and_cost(self, items):
        net = sum(q * p["net_unit_price_paise"] for p, q in self.lines(items))
        cost = sum(q * p["net_unit_cost_paise"] for p, q in self.lines(items))
        return net, cost

    def delivery_line(self, pin="999001"):
        z = next(z for z in self.delivery["zones"] if z["pin_code"] == pin)
        return z["net_fee_paise"] + tax(z["net_fee_paise"], z["tax_bps"]), z

    def test_original_quote_is_65000_rupees(self):
        orig = self.scen["scenarios"][0]["brief"]["original_lines"]
        self.assertEqual(self.merch_gross(orig), 6_500_000)

    def test_delivery_gross_fee_is_exactly_250_rupees(self):
        gross, zone = self.delivery_line()
        self.assertEqual(gross, 25_000)
        self.assertTrue(zone["enabled"] and zone["retailer_backed"])

    def test_canonical_delivered_totals(self):
        fee, _ = self.delivery_line()
        expected = {
            "A-NO-MONITOR": 5_775_000,   # 57,750: monitor removal only
            "A-SSD512": 5_525_000,        # 55,250: + storage substitution
            "B-SWAP": 5_375_000,          # 53,750: + verified CPU/board swap
            "B-RAM8": 4_925_000,          # 49,250: cheaper but 8 GB RAM
        }
        for code, want in expected.items():
            items = self.configs[code]["items"]
            self.assertEqual(self.merch_gross(items) + fee, want, code)

    def test_only_swap_fits_the_54000_delivered_budget_with_16gb(self):
        fee, _ = self.delivery_line()
        budget = self.scen["scenarios"][0]["brief"]["budget_paise"]
        self.assertEqual(budget, 5_400_000)
        fits = []
        for code, cfg in self.configs.items():
            if cfg["status"] == "unsupported":
                continue
            ram_gb = sum(
                self.products[i["sku"]]["attributes"].get("capacity_gb", 0) * i["qty"]
                for i in cfg["items"] if self.products[i["sku"]]["role"] == "ram"
            )
            if ram_gb >= 16 and self.merch_gross(cfg["items"]) + fee <= budget:
                fits.append(code)
        self.assertEqual(fits, ["B-SWAP"])

    def test_every_config_meets_margin_floor_merchandise_and_combined(self):
        floor = self.cat["policy"]["min_gross_margin_bps"]
        _, zone = self.delivery_line()
        for code, cfg in self.configs.items():
            net, cost = self.merch_net_and_cost(cfg["items"])
            self.assertGreaterEqual((net - cost) * 10000, floor * net, code + " merchandise")
            cnet, ccost = net + zone["net_fee_paise"], cost + zone["net_cost_paise"]
            self.assertGreaterEqual((cnet - ccost) * 10000, floor * cnet, code + " combined")

    def test_secondary_scenario_pickup_58000_has_a_feasible_57500_option(self):
        sec = self.scen["scenarios"][1]["brief"]
        self.assertEqual(sec["budget_paise"], 5_800_000)
        self.assertEqual(sec["fulfilment"], "pickup")
        self.assertEqual(self.merch_gross(self.configs["A-NO-MONITOR"]["items"]), 5_750_000)

    def test_no_fixture_contains_expected_totals_or_verified_status(self):
        text = "".join((FIXTURES / n).read_text() for n in (
            "catalogue.json", "compatibility.json", "delivery.json", "scenarios.json"))
        for forbidden in ("5775000", "5525000", "5375000", "4925000", "expected_total", '"verified"'):
            self.assertNotIn(forbidden, text)

    def test_unsupported_config_is_marked_by_attribute_mismatch_only(self):
        mixed = self.configs["X-MIXED-SOCKET"]
        self.assertEqual(mixed["status"], "unsupported")
        sockets = {
            self.products[i["sku"]]["attributes"]["socket"]
            for i in mixed["items"] if self.products[i["sku"]]["role"] in ("cpu", "motherboard")
        }
        self.assertEqual(len(sockets), 2)  # synthetic socket labels differ

    def test_all_catalogue_attributes_are_synthetic(self):
        for p in self.cat["products"]:
            self.assertTrue(p["is_synthetic"], p["sku"])
            self.assertTrue(p["name"].startswith("SYNTHETIC"), p["sku"])

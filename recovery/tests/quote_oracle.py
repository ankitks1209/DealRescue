"""Independent exhaustive oracle for the small synthetic domain (F21).

Reads the fixture JSON files directly and enumerates every combination of a
verified configuration and a subset of the permitted optional removals with
its own arithmetic and rules. It imports nothing from recovery.services
(pricing, ranking or search) and nothing from the models, so a defect in
production arithmetic or ranking cannot be mirrored here. Its line amounts
are cross-checked against the hand-derived values in
fixtures/quote_expected.json.
"""
import itertools
import json
from pathlib import Path

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures"
EXPECTED = Path(__file__).resolve().parent / "fixtures" / "quote_expected.json"


def _load(name):
    return json.loads((FIXTURES / name).read_text())


def _half_up(net, bps):
    q, r = divmod(net * bps, 10000)
    return q + (1 if r * 2 >= 10000 else 0)


class Oracle:
    def __init__(self, verified_codes):
        cat = _load("catalogue.json")
        self.products = {p["sku"]: p for p in cat["products"]}
        self.floor = cat["policy"]["min_gross_margin_bps"]
        self.zones = {z["pin_code"]: z for z in _load("delivery.json")["zones"]}
        configs = _load("compatibility.json")["configurations"]
        self.configs = [c for c in configs if c["code"] in verified_codes]
        self.expected = json.loads(EXPECTED.read_text())

    def line(self, sku, qty=1):
        p = self.products[sku]
        net = qty * p["net_unit_price_paise"]
        return net, _half_up(net, p["tax_bps"]), qty * p["net_unit_cost_paise"]

    def self_check(self):
        """The oracle's arithmetic equals the hand-derived amounts."""
        for sku, payable in self.expected["line_payable_paise"].items():
            net, tax, _cost = self.line(sku)
            assert net + tax == payable, (sku, net + tax, payable)
        zone = self.zones["999001"]
        assert zone["net_fee_paise"] + _half_up(zone["net_fee_paise"], zone["tax_bps"]) == \
            self.expected["delivery_payable_paise"]

    def enumerate(self, original_lines, req, scope="expanded", overrides=None):
        """All combinations: ([feasible sorted by the approved ranking], [rejected]),
        or (None, None) where the scope cannot serve the request.
        Ranking (approved): full payable price, then more explicit measurable
        preferences met, then fewer changed roles (substituted core roles plus
        dropped accessories), then canonical SKU/quantity order.
        ``overrides``: {sku: {field: value}} applied to the fixture products."""
        products = {s: dict(p) for s, p in self.products.items()}
        for sku, fields in (overrides or {}).items():
            products[sku].update(fields)

        def line(sku, qty):
            p = products[sku]
            net = qty * p["net_unit_price_paise"]
            return net, _half_up(net, p["tax_bps"]), qty * p["net_unit_cost_paise"]

        if scope == "bounded" and req["fulfilment"] == "delivery":
            return None, None
        accessories = [(s, q) for s, q in original_lines if products[s]["is_optional"]]
        core_before = {(s, q) for s, q in original_lines if not products[s]["is_optional"]}
        family = next(products[s]["family"] for s, _q in original_lines if products[s]["role"] == "cpu")
        explicit = [(s, q) for s, q in accessories if s in req.get("remove_items", [])
                    or products[s]["role"] in req.get("owned_roles", [])]
        optional = [(s, q) for s, q in accessories if s in req.get("permitted_removals", []) and (s, q) not in explicit]
        retained = [a for a in accessories if a not in explicit and a not in optional]
        zone = self.zones.get(req.get("destination_pin")) if req["fulfilment"] == "delivery" else None
        allowed = req.get("permitted_substitution_roles")
        if scope == "bounded":
            allowed = sorted(set(allowed if allowed is not None else
                                 ["cpu", "motherboard", "ram", "storage", "psu", "case", "gpu", "cooling"])
                             - {"cpu", "motherboard"})
        prefs = req.get("preferences") or {}
        feasible, rejected = [], []
        for cfg in self.configs:
            core = [(i["sku"], i["qty"]) for i in cfg["items"]]
            if scope == "bounded" and cfg["family"] != family:
                continue
            if scope == "original_configuration" and set(core) != core_before:
                continue
            for size in range(len(optional) + 1):
                for dropped in itertools.combinations(optional, size):
                    lines = core + retained + [o for o in optional if o not in dropped]
                    net = tax = cost = 0
                    for sku, qty in lines:
                        n, t, c = line(sku, qty)
                        net, tax, cost = net + n, tax + t, cost + c
                    fee = fee_tax = fee_cost = 0
                    if zone is not None:
                        fee, fee_cost = zone["net_fee_paise"], zone["net_cost_paise"]
                        fee_tax = _half_up(fee, zone["tax_bps"])
                    total = net + tax + fee + fee_tax
                    changed = {products[s]["role"] for s, q in set(core) ^ core_before}
                    why = []
                    if allowed is not None and changed - set(allowed):
                        why.append("roles")
                    cap = {r: sum(q * products[s]["attributes"]["capacity_gb"] for s, q in core
                                  if products[s]["role"] == r) for r in ("ram", "storage")}
                    if req.get("min_ram_gb") and cap["ram"] < req["min_ram_gb"]:
                        why.append("ram")
                    if req.get("min_storage_gb") and cap["storage"] < req["min_storage_gb"]:
                        why.append("storage")
                    if any(products[s]["on_hand"] < q for s, q in lines):
                        why.append("stock")
                    measured = total if (zone is not None and req.get("budget_includes_delivery", True)) \
                        else net + tax
                    if req.get("budget_paise") is not None and measured > req["budget_paise"]:
                        why.append("budget")
                    if (net - cost) * 10000 < self.floor * net:
                        why.append("margin")
                    if zone is not None and (net + fee - cost - fee_cost) * 10000 < self.floor * (net + fee):
                        why.append("combined_margin")
                    met = sum(1 for k, r in (("ram_min_gb", "ram"), ("storage_min_gb", "storage"))
                              if k in prefs and cap[r] >= prefs[k])
                    key = "|".join("%s:%d" % (s, q) for s, q in sorted(lines))
                    row = {"key": key, "total": total, "why": why, "prefs": met,
                           "changes": len(changed) + len(dropped)}
                    (rejected if why else feasible).append(row)
        feasible.sort(key=lambda r: (r["total"], -r["prefs"], r["changes"], r["key"]))
        return feasible, rejected

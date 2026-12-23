"""Authoritative price arithmetic (M3). Integer paise; tax is computed per
line on the (discounted) net and rounded half up; delivery is a costed
service line, not an SKU. Nothing here accepts an amount from a caller:
prices come from catalogue rows, discounts only from staff-approved
``LineDiscount`` rows. Margins are tested on net amounts (revenue excluding
tax against net cost) with integer arithmetic only.
"""
import hashlib
import json

from .deals import line_tax


def price_lines(pairs, discounts=None):
    """pairs: iterable of (Product, quantity); discounts: {product_id:
    LineDiscount}. Returns per-line records (sorted by SKU) and totals."""
    discounts = discounts or {}
    lines, net, tax, cost = [], 0, 0, 0
    for product, qty in sorted(pairs, key=lambda pq: pq[0].sku):
        gross_net = qty * product.net_unit_price_paise
        discount = discounts.get(product.pk)
        off = discount.amount_net_paise if discount is not None and discount.amount_net_paise < gross_net else 0
        line_net = gross_net - off
        line_t = line_tax(line_net, product.tax_bps)
        lines.append({"product": product, "sku": product.sku, "name": product.name, "quantity": qty,
                      "unit_net": product.net_unit_price_paise, "tax_bps": product.tax_bps, "net": line_net,
                      "discount_net": off, "discount": discount if off else None,
                      "tax": line_t, "payable": line_net + line_t, "cost": qty * product.net_unit_cost_paise})
        net, tax, cost = net + line_net, tax + line_t, cost + qty * product.net_unit_cost_paise
    return {"lines": lines, "net": net, "tax": tax, "payable": net + tax, "cost": cost}


def delivery_service(zone):
    """The costed delivery service line of a retailer-backed zone."""
    tax = line_tax(zone.net_fee_paise, zone.tax_bps)
    return {"net": zone.net_fee_paise, "tax_bps": zone.tax_bps, "tax": tax, "payable": zone.net_fee_paise + tax,
            "cost": zone.net_cost_paise, "terms": zone.lead_time_terms, "pin": zone.pin_code,
            "revision": zone.revision}


def margin_passes(net_revenue, net_cost, floor_bps):
    """(revenue - cost) / revenue >= floor_bps / 10000, exactly."""
    return net_revenue > 0 and (net_revenue - net_cost) * 10000 >= floor_bps * net_revenue


def data_fingerprint(pairs, *, policy, zone=None, address=None, configuration=None, discounts=None):
    """sha256 over every authoritative input an offer decision used (stock
    excluded: it is rechecked under locks at confirmation)."""
    discounts = discounts or {}
    blob = {
        "lines": [[p.pk, p.sku, q, p.net_unit_price_paise, p.tax_bps, p.net_unit_cost_paise, p.active,
                   p.delivery_eligible, getattr(discounts.get(p.pk), "pk", None),
                   getattr(discounts.get(p.pk), "amount_net_paise", 0)]
                  for p, q in sorted(pairs, key=lambda pq: pq[0].sku)],
        "policy": [policy.key, policy.revision, policy.min_gross_margin_bps],
        "zone": None if zone is None else [zone.pin_code, zone.revision, zone.enabled, zone.retailer_backed,
                                           zone.net_fee_paise, zone.tax_bps, zone.net_cost_paise,
                                           zone.lead_time_terms],
        "address": None if address is None else [address.pk, address.pin_code, address.active],
        "configuration": None if configuration is None else [
            configuration.pk, configuration.status, configuration.evidence_revision,
            configuration.verified_component_fingerprint],
    }
    return hashlib.sha256(json.dumps(blob, sort_keys=True, default=str).encode()).hexdigest()

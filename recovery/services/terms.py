"""Shared commercial authorization for one quotation version (release
closure, §2 and §3d). Original, revised and discounted replacement quotes,
and every retry path, are checked by the same functions before presentation
and again at confirmation:

  * the customer's current confirmed requirement brief (the version must be
    bound to it, and its lines and total must satisfy it);
  * verified, unchanged configuration evidence for the exact core;
  * active, deliverable products and unchanged mandatory tax rates;
  * the delivery zone, its terms and tax, and the verified address;
  * staff discounts still active and bound to exactly these terms;
  * both margin tests on the committed net amounts against current costs
    and the current policy;
  * stock (advisory at presentation, under row locks at confirmation).

The committed selling price is never recomputed: a catalogue-price change
alone does not invalidate a presented version. A *prepared* (not yet
presented) revised version is additionally bound to its data fingerprint,
so it cannot be presented after any input changed.

``lock_terms`` takes FOR SHARE locks on the deciding rows in the shared
order: configuration -> policy -> delivery zone -> address -> discounts
(the search takes the same order; staff edits of these rows wait).
"""
from django.db import connection

from ..models import (
    BusinessPolicy, CompatibilityConfiguration, ConfigStatus, CORE_ROLES_ALLOWED, DeliveryZone, LineDiscount, Product,
    Quote, QuoteLine,
)
from . import pricing
from .errors import ApiRefused

CORE = frozenset(CORE_ROLES_ALLOWED)


def is_accessory(product):
    return product.is_optional or product.role not in CORE


def removable(product):
    """Retailer policy: only a non-core product the retailer marked optional
    may ever be dropped. A non-core product is not thereby removable, and the
    customer's permission alone never makes a product removable."""
    return bool(product.is_optional) and product.role not in CORE


def share(table, ids, order="id"):
    """FOR SHARE row locks (the ORM offers only FOR UPDATE)."""
    ids = sorted({i for i in ids if i is not None})
    if ids:
        with connection.cursor() as cur:
            cur.execute("SELECT id FROM %s WHERE id = ANY(%%s) ORDER BY %s FOR SHARE" % (table, order), [ids])


def lines_of(quote):
    return list(quote.lines.select_related("product", "discount").order_by("sku_snapshot"))


def core_key(lines):
    """Canonical SKU/quantity identity of the quoted core components. Role is
    frozen for quoted products; ``is_optional`` is mutable, so it is never
    used to exclude a compatibility-sensitive component. None if invalid."""
    core = [(l.sku_snapshot, l.quantity) for l in lines if l.product.role in CORE]
    try:
        return CompatibilityConfiguration.build_canonical_key(core)
    except ValueError:
        return None


def configuration_for(quote, lines):
    """The configuration row whose canonical key equals the quoted core.
    The candidate's row is not followed by id: it may have been edited or
    re-keyed since, so only the exact key identifies the evidence."""
    key = core_key(lines)
    if key is None:
        return None
    return CompatibilityConfiguration.objects.filter(canonical_key=key).first()


def lock_terms(quote, lines):
    """Caller holds customer -> deal -> quote. Returns the deciding rows."""
    cfg = configuration_for(quote, lines)
    share("recovery_compatibilityconfiguration", [cfg.pk if cfg else None])
    policy = BusinessPolicy.objects.filter(key="default").first()
    share("recovery_businesspolicy", [policy.pk if policy else None])
    zone = DeliveryZone.objects.filter(pin_code=quote.destination_pin).first() if quote.fulfilment == "delivery" else None
    share("recovery_deliveryzone", [zone.pk if zone else None])
    share("recovery_deliveryaddress", [quote.delivery_address_id])
    share("recovery_linediscount", [l.discount_id for l in lines])
    # re-read after the locks: these are the values the decision uses
    cfg = CompatibilityConfiguration.objects.filter(pk=cfg.pk).first() if cfg else None
    policy = BusinessPolicy.objects.filter(pk=policy.pk).first() if policy else None
    zone = DeliveryZone.objects.filter(pk=zone.pk).first() if zone else None
    return cfg, policy, zone


def latest_confirmed(deal):
    return deal.requirement_sets.filter(status="confirmed").order_by("-revision").first()


def _capacity(pairs, role):
    total = 0
    for product, qty in pairs:
        if product.role != role:
            continue
        cap = (product.attributes or {}).get("capacity_gb") if isinstance(product.attributes, dict) else None
        if type(cap) not in (int, float):
            return None
        total += qty * cap
    return total


def requirements_problem(deal, quote, lines, products):
    """The version must be bound to the current confirmed brief (revised) and
    its terms must satisfy that brief (every kind)."""
    brief = latest_confirmed(deal)
    if quote.requirements_id is not None and (brief is None or quote.requirements_id != brief.pk):
        return ApiRefused(409, "OFFER_EXPIRED_OR_SUPERSEDED",
                          {"offer_ref": quote.reference, "reason": "the customer's confirmed requirements changed"})
    data = brief.data if brief is not None else {}
    pairs = [(products[l.product_id], l.quantity) for l in lines]
    core = [(p, q) for p, q in pairs if not is_accessory(p)]
    unmet = []
    if brief is None and quote.kind == Quote.Kind.ORIGINAL:
        return None
    # Mandatory retention: every non-core line of the original quotation stays,
    # unless retailer policy makes it removable AND the customer authorized it.
    original = deal.quotes.filter(kind=Quote.Kind.ORIGINAL).first() if quote.kind != Quote.Kind.ORIGINAL else None
    if original is not None:
        kept = {(l.product_id, l.quantity) for l in lines}
        authorized = set(data.get("remove_items") or []) | set(data.get("permitted_removals") or [])
        owned = set(data.get("owned_roles") or [])
        for l in original.lines.select_related("product"):
            if is_accessory(l.product) and (l.product_id, l.quantity) not in kept and not (
                    removable(l.product) and (l.product.sku in authorized or l.product.role in owned)):
                unmet.append("retained")
                break
    if brief is None:
        return _unmet_refusal(quote, unmet)
    fulfilment = quote.fulfilment or "pickup"
    if data.get("fulfilment") and data["fulfilment"] != fulfilment:
        unmet.append("fulfilment")
    for key, role in (("min_ram_gb", "ram"), ("min_storage_gb", "storage")):
        if data.get(key):
            have = _capacity(core, role)
            if have is None:
                return ApiRefused(409, "UNSUPPORTED_DATA", {"reason": "%s capacity unknown" % role},
                                  escalate=("unsupported_requirement", "%s capacity of %s unknown at the final check"
                                            % (role, quote.reference)))
            if have < data[key]:
                unmet.append(key)
    removed = set(data.get("remove_items") or [])
    owned = set(data.get("owned_roles") or [])
    if any(p.sku in removed or p.role in owned for p, _q in pairs):
        unmet.append("removals")
    if data.get("budget_paise") is not None:
        delivery_payable = quote.delivery_net_paise + quote.delivery_tax_paise
        measured = quote.total_payable_paise if (fulfilment == "delivery" and data.get("budget_includes_delivery", True)) \
            else quote.total_payable_paise - delivery_payable
        if measured > data["budget_paise"]:
            unmet.append("budget_paise")
    return _unmet_refusal(quote, unmet)


def _unmet_refusal(quote, unmet):
    if unmet:
        return ApiRefused(409, "OFFER_EXPIRED_OR_SUPERSEDED", {
            "offer_ref": quote.reference, "unmet": unmet,
            "reason": "the offer does not meet the customer's confirmed requirements"})
    return None


def hard_terms_problem(deal, quote, lines, products, cfg, policy, zone, stock=None):
    """None, or the ApiRefused (with its retailer escalation) for the first
    failing hard rule. ``stock``: {product_id: Inventory} or None."""
    if cfg is None or cfg.canonical_key != core_key(lines) or cfg.status != ConfigStatus.VERIFIED \
            or cfg.verified_component_key != cfg.canonical_key \
            or cfg.current_component_fingerprint() != cfg.verified_component_fingerprint \
            or not CompatibilityConfiguration.objects.offerable().filter(pk=cfg.pk).exists():
        return ApiRefused(409, "UNSUPPORTED_DATA", {"reason": "configuration is not verified"},
                          escalate=("unsupported_requirement", "no valid verified configuration for %s" % quote.reference))
    for line in lines:
        product = products[line.product_id]
        if not product.active or (quote.fulfilment == "delivery" and not product.delivery_eligible):
            return ApiRefused(409, "BUSINESS_POLICY_CHANGED", {"reason": "product unavailable for this offer"},
                              escalate=("other", "product %s no longer sellable for %s" % (product.sku, quote.reference)))
        if line.tax_bps != product.tax_bps:
            return ApiRefused(409, "BUSINESS_POLICY_CHANGED", {"reason": "mandatory tax rate changed", "sku": product.sku},
                              escalate=("other", "tax rate of %s changed after %s was issued" % (product.sku,
                                                                                             quote.reference)))
        if line.discount_id is not None or line.discount_net_paise:
            d = LineDiscount.objects.filter(pk=line.discount_id).first() if line.discount_id is not None else None
            terms_key = CompatibilityConfiguration.build_canonical_key([(l.sku_snapshot, l.quantity) for l in lines])
            reused = d is not None and QuoteLine.objects.filter(discount_id=d.pk).exclude(quote_id=quote.pk).exists()
            if d is None or d.status != "active" or d.deal_id != deal.pk or d.source_quote_id != quote.replaces_id \
                    or d.product_id != line.product_id or d.amount_net_paise != line.discount_net_paise \
                    or d.replacement_total_paise != quote.total_payable_paise \
                    or d.fulfilment != (quote.fulfilment or "pickup") or d.destination_pin != quote.destination_pin \
                    or d.terms_key != terms_key or reused:
                return ApiRefused(409, "BUSINESS_POLICY_CHANGED", {"reason": "the approved discount was withdrawn"},
                                  escalate=("price_concession", "discount on %s withdrawn or no longer bound to %s"
                                            % (product.sku, quote.reference)))
    if policy is None:
        return ApiRefused(409, "UNSUPPORTED_DATA", {"reason": "no business policy"},
                          escalate=("other", "no business policy for %s" % quote.reference))
    merch_net = sum(l.line_net_paise for l in lines)
    merch_cost = sum(l.quantity * products[l.product_id].net_unit_cost_paise for l in lines)
    delivery_cost = 0
    if quote.fulfilment == "delivery":
        address = quote.delivery_address
        if address is not None:
            address.refresh_from_db()
        if zone is None or not zone.enabled or not zone.retailer_backed or address is None or not address.active \
                or address.pin_code != quote.destination_pin or zone.pin_code != quote.destination_pin \
                or zone.lead_time_terms != quote.delivery_terms \
                or zone.tax_bps != quote.delivery_tax_bps:
            return ApiRefused(409, "DELIVERY_UNSUPPORTED", {"reason": "delivery service, terms or verified address changed"},
                              escalate=("delivery_unsupported", "delivery terms of %s no longer valid" % quote.reference))
        delivery_cost = zone.net_cost_paise
    floor = policy.min_gross_margin_bps
    if not pricing.margin_passes(merch_net, merch_cost, floor) or (
            quote.fulfilment == "delivery" and not pricing.margin_passes(
                merch_net + quote.delivery_net_paise, merch_cost + delivery_cost, floor)):
        return ApiRefused(409, "BUSINESS_POLICY_CHANGED", {"reason": "margin policy or costs changed"},
                          escalate=("other", "committed price of %s no longer meets the margin policy" % quote.reference))
    problem = requirements_problem(deal, quote, lines, products)
    if problem is not None:
        return problem
    if stock is not None:
        short = [products[l.product_id].sku for l in lines
                 if l.product_id not in stock or stock[l.product_id].on_hand - stock[l.product_id].reserved < l.quantity]
        if short:
            return ApiRefused(409, "STOCK_CHANGED", {"skus": short},
                              escalate=("other", "insufficient stock for %s: %s" % (quote.reference, ", ".join(short))))
    return None


def quote_fingerprint(quote, lines=None):
    """Current-data fingerprint of a version's exact terms (same function as
    the candidate binding)."""
    lines = lines if lines is not None else lines_of(quote)
    products = Product.objects.in_bulk([l.product_id for l in lines])
    pairs = [(products[l.product_id], l.quantity) for l in lines]
    policy = BusinessPolicy.objects.filter(key="default").first()
    zone = DeliveryZone.objects.filter(pin_code=quote.destination_pin).first() if quote.fulfilment == "delivery" else None
    address = quote.delivery_address
    if address is not None:
        address.refresh_from_db()
    discounts = {l.product_id: l.discount for l in lines if l.discount_id}
    return pricing.data_fingerprint(pairs, policy=policy, zone=zone, address=address,
                                    configuration=configuration_for(quote, lines), discounts=discounts)


def stock_snapshot(product_ids):
    from ..models import Inventory

    return {i.product_id: i for i in Inventory.objects.filter(product_id__in=list(product_ids))}


def presentation_problem(deal, quote, now):
    """Everything a version needs before it may be presented (caller holds
    customer -> deal -> quote): the shared hard rules with advisory stock,
    and, for a prepared revised version, unchanged inputs."""
    lines = lines_of(quote)
    products = Product.objects.in_bulk([l.product_id for l in lines])
    cfg, policy, zone = lock_terms(quote, lines)
    problem = hard_terms_problem(deal, quote, lines, products, cfg, policy, zone,
                                 stock=stock_snapshot(products))
    # A prepared revised version without a binding (pre-0022) or with changed inputs is stale: fail closed.
    if problem is None and quote.kind == Quote.Kind.REVISED and quote.status == Quote.Status.PREPARED \
            and (not quote.data_fingerprint or quote_fingerprint(quote, lines) != quote.data_fingerprint):
        problem = ApiRefused(409, "OFFER_EXPIRED_OR_SUPERSEDED", {
            "offer_ref": quote.reference, "reason": "catalogue, policy, delivery or discount data changed since "
                                                    "the version was prepared; search again"})
    return problem

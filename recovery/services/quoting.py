"""Quotation optimization and revised quotes (M3; integrity cycle; release
closure §1, §4).

Customer authority (§1): requirement values supplied by the model, or
recorded by staff, are a *proposal*. The proposal is rendered as a complete
brief and presented to the customer through the transport; it becomes
authoritative only when the customer replies exactly "CONFIRM <brief
reference>" after that verified presentation (ordering established by the
presentation watermark, like offers). Only the latest confirmed brief
authorizes a search, candidates and offers. A staff entry is a proposal
too: an unrelated customer message never authorizes it.

Search domain: the retailer-verified whole-configuration allowlist times
every subset of the original accessories the customer *permits* to drop
(generated lazily). Explicit removals (``remove_items``, ``owned_roles``
of accessory roles) are always applied; other accessories are retained;
core components are only substituted by a verified configuration. An
omitted ``permitted_substitution_roles`` means any role; an explicitly empty
list means none, in every scope.

Snapshot (§4b): the deciding catalogue rows (configurations, policy, zone,
products) are locked FOR SHARE in the shared order before they are read,
so one search sees one coherent state. The 2 s bound covers the search and
the persistence of its result: past it the outcome is SEARCH_INCOMPLETE and
nothing is persisted.

Outcomes: OK; NO_FEASIBLE_OFFER (complete, every combination fails a hard
rule); UNSUPPORTED_DATA (a combination could only fail for missing
evidence, or nothing verified); SEARCH_INCOMPLETE; NEED_CLARIFICATION;
DELIVERY_UNSUPPORTED; REQUIREMENTS_UNCONFIRMED / REQUIREMENT_CHANGE_UNVERIFIED
(brief awaiting the customer). UNSUPPORTED_DATA, SEARCH_INCOMPLETE and
DELIVERY_UNSUPPORTED open a retailer case in the same transaction.

Ranking: full payable price, then explicit measurable preferences met, then
fewer changed roles (substituted core roles plus dropped accessories), then
canonical SKU/quantity order.

Lock order: Customer -> Deal -> [Quote] -> configuration -> policy -> zone ->
product (SKU) -> inventory.
"""
import itertools
import re
import time
import unicodedata
import uuid
from datetime import timedelta

from django.conf import settings
from django.db import connection, transaction
from django.utils import timezone

from ..models import (
    BusinessPolicy, CompatibilityConfiguration, ConfigurationItem, CORE_ROLES_ALLOWED, Customer, Deal, DealStatus,
    DeliveryAddress, DeliveryZone, Inventory, Product, ProviderInboundMessage, Quote, QuoteCandidate, QuoteLine,
    QuoteRequirements, Role, SKU_RE, SimulatedInboundMessage,
)
from . import delivery, pricing, stop_intent, terms
from .errors import ApiRefused
from .events import record_event

CORE = frozenset(CORE_ROLES_ALLOWED)
ACCESSORY_ROLES = frozenset(Role.values) - CORE
MAX_CANDIDATES = 3  # top candidate plus up to two relevant alternatives
SCOPES = ("expanded", "bounded", "original_configuration")
_ALLOWED_FIELDS = {"budget_paise", "budget_includes_delivery", "fulfilment", "destination_pin", "min_ram_gb",
                   "min_storage_gb", "remove_items", "permitted_removals", "owned_roles",
                   "permitted_substitution_roles", "preferences"}


class RequirementsInvalid(ValueError):
    """Malformed requirements (a validation error, not a domain outcome)."""


def decision_time(now):
    """The time of the guarded decision: call this after the locks are held.
    ``now`` may be a datetime (tests), a callable, or None (real clock)."""
    if callable(now):
        return now()
    return now or timezone.now()


def confirm_text_ok(text, reference):
    """True iff the whole message is CONFIRM <reference> (case-insensitive,
    surrounding space and one trailing . or ! tolerated)."""
    if not isinstance(text, str) or len(text) > 200:
        return False
    norm = unicodedata.normalize("NFKC", text).casefold()
    norm = re.sub(r"\s+", " ", norm).strip().rstrip(".!").strip()
    return norm == "confirm %s" % reference.casefold()


def _int(value, low, high):
    if type(value) is not int or not low <= value <= high:
        raise RequirementsInvalid("integer out of range")
    return value


def _list(value, limit, item_ok):
    if not isinstance(value, list) or len(value) > limit or not all(item_ok(v) for v in value):
        raise RequirementsInvalid("invalid list")
    return sorted(set(value))


def _skus(raw, key):
    return _list(raw.get(key) or [], 20, lambda s: isinstance(s, str) and bool(SKU_RE.match(s)))


def normalize_requirements(raw):
    """(normalized dict with every key present, [missing field names]).
    Unknown fields and wrong types raise RequirementsInvalid. An omitted
    ``permitted_substitution_roles`` stays None (any role); ``[]`` stays []
    (no substitution)."""
    if not isinstance(raw, dict) or set(raw) - _ALLOWED_FIELDS:
        raise RequirementsInvalid("unknown or malformed requirements")
    missing = []
    fulfilment = raw.get("fulfilment")
    if fulfilment is None:
        missing.append("fulfilment")
    elif fulfilment not in ("pickup", "delivery"):
        raise RequirementsInvalid("fulfilment")
    pin = raw.get("destination_pin") or ""
    if pin and (not isinstance(pin, str) or len(pin) != 6 or not pin.isascii() or not pin.isdigit()):
        raise RequirementsInvalid("destination_pin")
    budget = raw.get("budget_paise")
    if budget is not None:
        budget = _int(budget, 1, 1_000_000_000)
    includes = raw.get("budget_includes_delivery", True)
    if type(includes) is not bool:
        raise RequirementsInvalid("budget_includes_delivery")
    prefs = raw.get("preferences") or {}
    if not isinstance(prefs, dict) or set(prefs) - {"ram_min_gb", "storage_min_gb"}:
        raise RequirementsInvalid("preferences")
    subs = raw.get("permitted_substitution_roles")
    if subs is not None:
        subs = _list(subs, 8, lambda r: r in CORE)
    data = {
        "budget_paise": budget, "budget_includes_delivery": includes, "fulfilment": fulfilment,
        "destination_pin": pin if fulfilment == "delivery" else "",
        "min_ram_gb": None if raw.get("min_ram_gb") is None else _int(raw["min_ram_gb"], 1, 65536),
        "min_storage_gb": None if raw.get("min_storage_gb") is None else _int(raw["min_storage_gb"], 1, 1_000_000),
        "remove_items": _skus(raw, "remove_items"),
        "permitted_removals": _skus(raw, "permitted_removals"),
        "owned_roles": _list(raw.get("owned_roles") or [], 8, lambda r: r in Role.values),
        "permitted_substitution_roles": subs,
        "preferences": {k: _int(v, 1, 1_000_000) for k, v in sorted(prefs.items())},
    }
    return data, missing


def relaxations(old, new):
    """Hard requirements ``new`` relaxes compared with ``old`` (reported to
    the customer; any change needs the customer's confirmation)."""
    out = []
    if old.get("budget_paise") is not None and (new["budget_paise"] is None or new["budget_paise"] > old["budget_paise"]):
        out.append("budget_paise")
    if old.get("budget_paise") is not None and old.get("budget_includes_delivery", True) \
            and not new["budget_includes_delivery"]:
        out.append("budget_includes_delivery")
    for key in ("min_ram_gb", "min_storage_gb"):
        if old.get(key) is not None and (new[key] is None or new[key] < old[key]):
            out.append(key)
    for key in ("remove_items", "permitted_removals", "owned_roles"):
        if set(new.get(key) or []) - set(old.get(key) or []):
            out.append(key)
    old_subs, new_subs = old.get("permitted_substitution_roles"), new["permitted_substitution_roles"]
    if old_subs is not None and (new_subs is None or set(new_subs) - set(old_subs)):
        out.append("permitted_substitution_roles")
    return out


# --- requirement briefs -------------------------------------------------------------
def _inr(paise):
    return "INR {:,.2f}".format(paise / 100)


def brief_text(brief):
    """The complete, deterministic requirement brief the customer confirms."""
    d = brief.data
    address = delivery.active_address(brief.deal.customer_id) if d.get("fulfilment") == "delivery" else None
    subs = d.get("permitted_substitution_roles")
    prefs = d.get("preferences") or {}
    lines = ["Please confirm your requirements (%s):" % brief.reference,
             "- Budget: %s" % ("no limit" if d.get("budget_paise") is None else "up to %s%s" % (
                 _inr(d["budget_paise"]), " including delivery" if d.get("fulfilment") == "delivery"
                 and d.get("budget_includes_delivery", True) else "")),
             "- Fulfilment: %s" % ("delivery to %s, PIN %s" % (address.address_text if address else "(unverified)",
                                                              address.pin_code if address else d.get("destination_pin"))
                                   if d.get("fulfilment") == "delivery" else "store pickup"),
             "- Memory: %s" % ("at least %d GB RAM" % d["min_ram_gb"] if d.get("min_ram_gb") else "no minimum"),
             "- Storage: %s" % ("at least %d GB" % d["min_storage_gb"] if d.get("min_storage_gb") else "no minimum"),
             "- Remove: %s" % (", ".join(d.get("remove_items") or []) or "nothing"),
             "- You already own: %s" % (", ".join(d.get("owned_roles") or []) or "nothing listed"),
             "- May be dropped if cheaper: %s" % (", ".join(d.get("permitted_removals") or []) or "nothing"),
             "- Components that may be substituted: %s" % ("any" if subs is None else (", ".join(subs) or "none")),
             "- Preferences: %s" % (", ".join("%s %s" % (k, v) for k, v in sorted(prefs.items())) or "none"),
             "To confirm exactly these requirements reply: CONFIRM %s" % brief.reference]
    return "\n".join(lines)


def brief_current(brief):
    """True while what the customer was shown is still what the brief would
    show now (address text, PIN and every other displayed fact). A brief that
    was never presented has nothing to go stale."""
    if brief.live_presented_message_id is not None:
        from . import kipps_evidence

        expected = kipps_evidence.render_template_body(
            "dealrescue_requirement_brief_v1", kipps_evidence.brief_template_params(brief)
        )
        return (kipps_evidence.normalize_rendered_text(brief.live_presented_message.provider_content)
                == kipps_evidence.normalize_rendered_text(expected))
    return brief.presented_message_id is None or brief.presented_message.body == brief_text(brief)


def promise_problem(brief):
    """A delivery brief may only be shown when retailer-backed delivery to the
    verified address is actually supported: never promise it otherwise."""
    d = brief.data
    if d.get("fulfilment") != "delivery":
        return None
    address = delivery.active_address(brief.deal.customer_id)
    if address is None or (d.get("destination_pin") and d["destination_pin"] != address.pin_code) \
            or delivery.serviceable_zone(address.pin_code) is None:
        return "delivery to the verified address is not supported"
    return None


def _confirms_brief(deal, brief, event, now):
    if brief is None or brief.status != "proposed" \
            or brief.presentation_watermark is None or brief.presented_at is None or not brief.reference \
            or not brief_current(brief):
        return False
    latest = deal.requirement_sets.order_by("-revision").first()
    if isinstance(event, ProviderInboundMessage):
        if brief.live_presented_message_id is None:
            return False
        return (latest.pk == brief.pk and confirm_text_ok(event.text, brief.reference)
                and event.provider_record_id > brief.presentation_watermark
                and brief.presented_at < event.received_at <= now)
    if brief.presented_message_id is None:
        return False
    return (latest.pk == brief.pk and confirm_text_ok(event.text, brief.reference)
            and event.pk > brief.presentation_watermark and brief.presented_at < event.received_at <= now)


def _propose(customer, deal, data, event, *, source, authorized_by="", now):
    latest = deal.requirement_sets.order_by("-revision").first()
    if latest is not None and latest.status == "proposed" and latest.data == data and latest.reference \
            and brief_current(latest):  # a record without a reference (pre-0023) or a stale display is never reused
        return latest, False
    revision = (latest.revision + 1) if latest else 1
    is_live = isinstance(event, ProviderInboundMessage)
    brief = QuoteRequirements.objects.create(
        deal=deal, revision=revision, data=data,
        source_event=None if is_live else event,
        live_source_event=event if is_live else None,
        created_at=now, source=source,
        authorized_by=authorized_by, status="proposed", reference="BR-%s-r%d" % (deal.reference, revision))
    record_event("quote.requirements_proposed", deal=deal, customer=customer, source=source, now=now,
                 is_simulated=not is_live,
                 detail={"brief": brief.reference,
                         "source_event": event.provider_message_id if is_live else event.reference})
    return brief, True


def _unconfirmed_result(deal, brief):
    confirmed = terms.latest_confirmed(deal)
    relaxed = relaxations(confirmed.data, brief.data) if confirmed is not None else []
    code = "REQUIREMENT_CHANGE_UNVERIFIED" if relaxed else "REQUIREMENTS_UNCONFIRMED"
    presented = brief.presented_message_id is not None or brief.live_presented_message_id is not None
    return code, {"brief_ref": brief.reference, "requirements_revision": brief.revision, "relaxed": relaxed,
                  "presented": presented, "candidates": [],
                  "reason": "the customer must confirm the requirement brief before optimization"}


# --- original quotation snapshot -------------------------------------------------
class Original:
    """The original quotation as issued: products, quantities and the
    payable amounts snapshotted in its lines (never current prices)."""

    def __init__(self, lines, total, family=""):
        self.lines = lines  # [(product, qty, snapshot_payable)]
        self.total = total
        self.family = family

    @classmethod
    def of_deal(cls, deal):
        quote = deal.quotes.filter(kind=Quote.Kind.ORIGINAL).first()
        if quote is None:
            return None
        lines = [(l.product, l.quantity, l.line_payable_paise)
                 for l in quote.lines.select_related("product").order_by("sku_snapshot")]
        family = next((p.family for p, _q, _pay in lines if p.role == "cpu"), "")
        return cls(lines, quote.total_payable_paise, family)

    @classmethod
    def of_brief(cls, pairs):
        """Comparison runs: a brief priced at the current (frozen) catalogue."""
        lines = [(p, q, q * p.net_unit_price_paise + pricing.line_tax(q * p.net_unit_price_paise, p.tax_bps))
                 for p, q in pairs]
        family = next((p.family for p, _q, _pay in lines if p.role == "cpu"), "")
        return cls(lines, sum(pay for _p, _q, pay in lines), family)


_capacity = terms._capacity
_is_accessory = terms.is_accessory


def _deadline_exceeded(deadline):
    return deadline is not None and time.monotonic() > deadline


def _lock_catalogue(original, pin, address=None, deadline=None):
    """FOR SHARE on every deciding catalogue and inventory row in canonical
    lock order (configuration -> policy -> zone -> address -> product (SKU) ->
    inventory (SKU)), then snapshot the locked rows once so search evaluates
    one coherent domain with zero subsequent DB reads."""
    if _deadline_exceeded(deadline):
        return None, None, None
    config_ids = list(CompatibilityConfiguration.objects.offerable().values_list("pk", flat=True))
    terms.share("recovery_compatibilityconfiguration", config_ids)
    if _deadline_exceeded(deadline):
        return None, None, None
    policy = BusinessPolicy.objects.filter(key="default").values_list("pk", flat=True).first()
    terms.share("recovery_businesspolicy", [policy])
    if _deadline_exceeded(deadline):
        return None, None, None
    if pin:
        terms.share("recovery_deliveryzone", list(DeliveryZone.objects.filter(pin_code=pin).values_list("pk", flat=True)))
        if _deadline_exceeded(deadline):
            return None, None, None
    if address is not None:
        terms.share("recovery_deliveryaddress", [address.pk])
        if _deadline_exceeded(deadline):
            return None, None, None
    # Re-read ONLY configurations held FOR SHARE that remain offerable.
    configs = list(CompatibilityConfiguration.objects.offerable().filter(pk__in=config_ids).order_by("canonical_key"))
    locked_config_ids = [c.pk for c in configs]
    item_rows = list(ConfigurationItem.objects.filter(configuration_id__in=locked_config_ids)
                     .values_list("configuration_id", "product_id", "quantity"))
    product_ids = {pid for _cid, pid, _qty in item_rows} | {p.pk for p, _q, _pay in original.lines}
    terms.share("recovery_product", product_ids, order="sku")
    if _deadline_exceeded(deadline):
        return None, None, None
    if product_ids:
        with connection.cursor() as cur:
            cur.execute(
                "SELECT i.id FROM recovery_inventory i JOIN recovery_product p ON p.id = i.product_id "
                "WHERE i.product_id = ANY(%s) ORDER BY p.sku FOR SHARE OF i",
                [sorted(product_ids)],
            )
    if _deadline_exceeded(deadline):
        return None, None, None
    products = Product.objects.in_bulk(product_ids)
    original.lines = [(products.get(p.pk, p), q, pay) for p, q, pay in original.lines]
    stock = {i.product_id: i.on_hand - i.reserved for i in Inventory.objects.filter(product_id__in=product_ids)}
    by_cfg = {}
    for cid, pid, qty in item_rows:
        by_cfg.setdefault(cid, []).append((pid, qty))
    config_snapshots = {}
    for cfg in configs:
        if _deadline_exceeded(deadline):
            return None, None, None
        rows = by_cfg.get(cfg.pk, [])
        resolved = [(products[pid], qty) for pid, qty in rows if pid in products]
        unresolved = [pid for pid, _qty in rows if pid not in products]
        config_snapshots[cfg.pk] = {
            "resolved": resolved,
            "unresolved": unresolved,
            "fingerprint": cfg.current_component_fingerprint(),
        }
    return configs, config_snapshots, stock


def context(original, req, *, deal_id=None, customer_id=None, scope="expanded", deadline=None):
    """Everything a search needs, read once under share locks. Returns (ctx,
    None) or (None, (code, reason, data))."""
    if original is None:
        return None, ("UNSUPPORTED_DATA", "no original quotation", {})
    removable_skus = {p.sku for p, _q, _pay in original.lines if terms.removable(p)}
    asked = set(req["remove_items"]) | set(req["permitted_removals"])
    not_removable = sorted(asked - removable_skus)
    if not_removable:
        return None, ("NEED_CLARIFICATION", "only products the retailer marks optional can be removed",
                      {"unsupported_removals": not_removable})
    kept_roles = sorted(r for r in set(req["owned_roles"]) if any(
        p.role == r and not terms.removable(p) for p, _q, _pay in original.lines))
    if kept_roles:
        return None, ("NEED_CLARIFICATION", "the original quotation has a mandatory item of that role; it cannot be "
                                            "dropped as already owned", {"unsupported_owned_roles": kept_roles})
    core_owned = sorted(set(req["owned_roles"]) - ACCESSORY_ROLES)
    if core_owned:
        return None, ("NEED_CLARIFICATION", "an owned core component cannot be removed from a complete PC; only "
                                            "accessories can be listed as already owned",
                      {"unsupported_owned_roles": core_owned})
    address = zone = None
    pin = ""
    if req["fulfilment"] == "delivery":
        if scope == "bounded":
            return None, ("DELIVERY_UNSUPPORTED", "the bounded scope offers store pickup only", {})
        address = delivery.active_address(customer_id) if customer_id else None
        if address is None and customer_id is not None:
            return None, ("NEED_CLARIFICATION", "delivery needs a retailer-verified address",
                          {"missing": ["verified_delivery_address"]})
        pin = address.pin_code if address is not None else req["destination_pin"]
        if req["destination_pin"] and req["destination_pin"] != pin:
            return None, ("NEED_CLARIFICATION", "the PIN does not match the verified delivery address",
                          {"missing": ["destination_pin"]})
    if _deadline_exceeded(deadline):
        return None, ("SEARCH_INCOMPLETE", "search time limit exceeded", {})
    configs, config_snapshots, stock = _lock_catalogue(original, pin, address=address, deadline=deadline)
    if configs is None or _deadline_exceeded(deadline):
        return None, ("SEARCH_INCOMPLETE", "search time limit exceeded while locking search snapshot", {})
    if address is not None:
        address = DeliveryAddress.objects.filter(pk=address.pk).first()
    policy = BusinessPolicy.objects.filter(key="default").first()
    if _deadline_exceeded(deadline):
        return None, ("SEARCH_INCOMPLETE", "search time limit exceeded", {})
    if policy is None:
        return None, ("UNSUPPORTED_DATA", "no business policy", {})
    if req["fulfilment"] == "delivery":
        zone = delivery.serviceable_zone(pin)
        if _deadline_exceeded(deadline):
            return None, ("SEARCH_INCOMPLETE", "search time limit exceeded", {})
        if zone is None:
            return None, ("DELIVERY_UNSUPPORTED", "destination is not served by a retailer-backed delivery zone", {})
    explicit = [(p, q, pay) for p, q, pay in original.lines
                if terms.removable(p) and (p.sku in req["remove_items"] or p.role in req["owned_roles"])]
    optional = [(p, q, pay) for p, q, pay in original.lines
                if terms.removable(p) and p.sku in req["permitted_removals"] and (p, q, pay) not in explicit]
    retained = [(p, q, pay) for p, q, pay in original.lines
                if _is_accessory(p) and (p, q, pay) not in explicit and (p, q, pay) not in optional]
    return {"policy": policy, "original": original, "original_core": [(p, q) for p, q, _pay in original.lines
                                                                       if not _is_accessory(p)],
            "explicit_removed": explicit, "optional": optional, "retained": retained, "zone": zone,
            "address": address, "stock": stock, "configs": configs, "config_snapshots": config_snapshots,
            "req": req, "scope": scope}, None


def _domain(ctx):
    """Filter the locked, snapshotted configuration list purely in memory."""
    configs = ctx.get("configs")
    if configs is None:
        configs = list(CompatibilityConfiguration.objects.offerable().order_by("canonical_key"))
    if ctx["scope"] == "bounded":
        return [c for c in configs if c.family == ctx["original"].family]
    if ctx["scope"] == "original_configuration":
        key = CompatibilityConfiguration.build_canonical_key([(p.sku, q) for p, q in ctx["original_core"]])
        return [c for c in configs if c.canonical_key == key]
    return list(configs)


def _subsets(items):
    """Every subset of the optional removals, smallest first, generated lazily."""
    for size in range(len(items) + 1):
        yield from (list(c) for c in itertools.combinations(items, size))


def _allowed_roles(ctx):
    allowed = ctx["req"]["permitted_substitution_roles"]  # None: any role; []: none
    if ctx["scope"] == "bounded":  # same family, same-role substitutions only
        allowed = sorted(set(CORE if allowed is None else allowed) - {"cpu", "motherboard"})
    return allowed


def evaluate(ctx, cfg, dropped):
    """One combination: verified configuration ``cfg`` with the optional
    accessories ``dropped`` removed. Returns (candidate or None, reasons, total)."""
    req, policy, zone = ctx["req"], ctx["policy"], ctx["zone"]
    snap = ctx.get("config_snapshots", {}).get(cfg.pk)
    if snap is not None:
        resolved, unresolved, current_fp = snap["resolved"], snap["unresolved"], snap["fingerprint"]
    else:
        resolved, unresolved = cfg.component_items()
        current_fp = cfg.current_component_fingerprint()
    if unresolved or not resolved:
        return None, ["missing_data:configuration_items_unresolved"], None
    if cfg.verified_component_key != cfg.canonical_key or current_fp != cfg.verified_component_fingerprint:
        return None, ["missing_data:verification_evidence_stale"], None
    kept = [(p, q) for p, q, _pay in ctx["retained"]] + [(p, q) for p, q, pay in ctx["optional"]
                                                          if (p, q, pay) not in dropped]
    pairs = list(resolved) + kept
    before = {(p.sku, q): p.role for p, q in ctx["original_core"]}
    after = {(p.sku, q): p.role for p, q in resolved}
    changed = sorted({before.get(k) or after.get(k) for k in set(before) ^ set(after)})
    reasons = []
    allowed = _allowed_roles(ctx)
    if allowed is not None and set(changed) - set(allowed):
        reasons.append("role_change_not_permitted:" + ",".join(sorted(set(changed) - set(allowed))))
    for product, qty in pairs:
        if not product.active:
            reasons.append("product_inactive:%s" % product.sku)
        if product.pk not in ctx["stock"]:
            reasons.append("missing_data:inventory:%s" % product.sku)
        elif ctx["stock"][product.pk] < qty:
            reasons.append("out_of_stock:%s" % product.sku)
        if zone is not None and not product.delivery_eligible:
            reasons.append("not_delivery_eligible:%s" % product.sku)
    ram, storage = _capacity(resolved, "ram"), _capacity(resolved, "storage")
    for label, have, need in (("ram", ram, req["min_ram_gb"]), ("storage", storage, req["min_storage_gb"])):
        if need is None:
            continue
        if have is None:
            reasons.append("missing_data:%s_capacity" % label)
        elif have < need:
            reasons.append("%s_below_minimum:%d<%d" % (label, int(have), need))
    merch = pricing.price_lines(pairs)
    service = pricing.delivery_service(zone) if zone is not None else None
    total = merch["payable"] + (service["payable"] if service else 0)
    budget = req["budget_paise"]
    measured = total if (service and req["budget_includes_delivery"]) else merch["payable"]
    if budget is not None and measured > budget:
        reasons.append("over_budget:%d>%d" % (measured, budget))
    floor = policy.min_gross_margin_bps
    if not pricing.margin_passes(merch["net"], merch["cost"], floor):
        reasons.append("merchandise_margin_below_policy")
    if service and not pricing.margin_passes(merch["net"] + service["net"], merch["cost"] + service["cost"], floor):
        reasons.append("combined_margin_below_policy")
    if reasons:
        return None, reasons, total
    prefs = req["preferences"]
    met = sum(1 for key, have in (("ram_min_gb", ram), ("storage_min_gb", storage))
              if key in prefs and have is not None and have >= prefs[key])
    removed = ctx["explicit_removed"] + list(dropped)
    original_total = ctx["original"].total
    removed_snapshot = sum(pay for _p, _q, pay in removed)  # original snapshot, not current prices
    reference_total = original_total - removed_snapshot + (service["payable"] if service else 0)
    changes = [{"role": role,
                "from": sorted(p.sku for p, _q in ctx["original_core"] if p.role == role),
                "to": sorted(p.sku for p, _q in resolved if p.role == role)} for role in changed]
    tradeoffs = []
    for role in ("storage", "ram"):
        if role in changed:
            old, new = _capacity(ctx["original_core"], role), _capacity(resolved, role)
            if old is not None and new is not None and old != new:
                tradeoffs.append("%s capacity %s GB -> %s GB" % (role, int(old), int(new)))
    if any(r in changed for r in ("cpu", "motherboard")):
        tradeoffs.append("processor/motherboard family change, covered by verified configuration evidence %s rev %s"
                         % (cfg.evidence_reference, cfg.evidence_revision))
    for p, _q, _pay in dropped:
        tradeoffs.append("%s removed (the customer permitted its removal)" % p.sku)
    explanation = {
        "configuration": cfg.label, "evidence_reference": cfg.evidence_reference,
        "evidence_revision": cfg.evidence_revision, "changed_roles": changed, "changes": changes,
        "removed_items": sorted(p.sku for p, _q, _pay in removed),
        "lines": [{"sku": l["sku"], "name": l["name"], "quantity": l["quantity"], "line_payable_paise": l["payable"],
                   "discount_net_paise": l["discount_net"]} for l in merch["lines"]],
        "merchandise_payable_paise": merch["payable"],
        "delivery_payable_paise": service["payable"] if service else 0,
        "total_payable_paise": total,
        "previous_total_payable_paise": original_total,
        "reference_total_payable_paise": reference_total,
        "savings_vs_previous_paise": original_total - total,
        "savings_vs_reference_paise": reference_total - total,
        "budget": None if budget is None else {"budget_paise": budget, "headroom_paise": budget - measured,
                                               "includes_delivery": bool(service and req["budget_includes_delivery"])},
        "requirements_met": {"min_ram_gb": req["min_ram_gb"], "ram_gb": None if ram is None else int(ram),
                             "min_storage_gb": req["min_storage_gb"],
                             "storage_gb": None if storage is None else int(storage),
                             "preferences_met": met, "preferences_requested": len(prefs)},
        "tradeoffs": tradeoffs,
    }
    return {"cfg": cfg, "pairs": pairs, "merch": merch, "delivery": service, "total": total, "changed": changed,
            "ranking_changes": len(changed) + len(dropped), "prefs_met": met,
            "dropped": [p.sku for p, _q, _pay in dropped],
            "canonical_key": CompatibilityConfiguration.build_canonical_key([(p.sku, q) for p, q in pairs]),
            "fingerprint": pricing.data_fingerprint(pairs, policy=policy, zone=zone, address=ctx["address"],
                                                    configuration=cfg),
            "explanation": explanation}, [], total


def rank_key(candidate):
    """Approved ranking: full payable price, then more explicit measurable
    preferences met, then fewer changed roles (core substitutions plus
    dropped accessories), then canonical SKU/quantity order."""
    return (candidate["total"], -candidate["prefs_met"], candidate.get("ranking_changes", len(candidate["changed"])),
            candidate["canonical_key"])


def search(ctx, deadline=None):
    """Pure read of the locked catalogue snapshot over the bounded domain."""
    deadline = deadline if deadline is not None else time.monotonic() + settings.RECOVERY["SEARCH_MAX_SECONDS"]
    if time.monotonic() > deadline:
        return {"code": "SEARCH_INCOMPLETE", "reason": "search time limit exceeded",
                "candidates": [], "feasible_found": 0, "rejected": [], "scanned": 0, "combinations": 0,
                "complete": False, "undetermined": 0}
    configs = _domain(ctx)
    if not configs:
        return {"code": "UNSUPPORTED_DATA", "reason": "no retailer-verified configuration in scope",
                "candidates": [], "feasible_found": 0, "rejected": [], "scanned": 0, "combinations": 0,
                "complete": True, "undetermined": 0}
    combinations = len(configs) * (2 ** len(ctx["optional"]))
    limit = settings.RECOVERY["SEARCH_MAX_COMBINATIONS"]
    candidates, rejected, scanned, complete = [], [], 0, combinations <= limit

    def combos():
        for cfg in configs:
            for dropped in _subsets(ctx["optional"]):
                yield cfg, dropped

    for cfg, dropped in combos():
        if scanned >= limit or time.monotonic() > deadline:
            complete = False
            break
        scanned += 1
        cand, reasons, total = evaluate(ctx, cfg, dropped)
        if cand is not None:
            candidates.append(cand)
        else:
            rejected.append({"configuration": cfg.label, "canonical_key": cfg.canonical_key,
                             "dropped": sorted(p.sku for p, _q, _pay in dropped), "reasons": reasons,
                             "total_payable_paise": total})
    if time.monotonic() > deadline:
        complete = False
    candidates.sort(key=rank_key)
    # missing evidence matters only where it is the sole reason a combination fails
    undetermined = sum(1 for r in rejected if r["reasons"] and all(x.startswith("missing_data:") for x in r["reasons"]))
    if not complete:
        code = "SEARCH_INCOMPLETE"
    elif candidates:
        code = "OK"
    else:
        code = "UNSUPPORTED_DATA" if undetermined else "NO_FEASIBLE_OFFER"
    return {"code": code, "reason": "", "candidates": candidates if complete else [],
            "feasible_found": len(candidates), "rejected": rejected,
            "scanned": scanned, "combinations": combinations, "complete": complete, "undetermined": undetermined}


# --- guards shared by M3/M4 services ------------------------------------------------
def deal_problem(customer, deal, now):
    """Customer and deal locks held. Applies pending customer STOP evidence and
    pending customer deal declines first (the backend authorities in
    stop_intent and live kipps_evidence), then returns an ApiRefused if
    automated commercial action is not allowed, else None."""
    from . import kipps_evidence

    if stop_intent.honor_pending_stops(customer, now) or kipps_evidence.honor_pending_live_stops(customer, now):
        customer.refresh_from_db()
        deal.refresh_from_db()
    if customer.opted_out_at is not None:
        return ApiRefused(409, "OPTED_OUT", {"reason": "customer_opted_out"})
    if stop_intent.unresolved_stop(customer):
        return ApiRefused(409, "OPTED_OUT", {"reason": "stop_pending_review"})
    if customer.opted_in_at is None:
        return ApiRefused(409, "OPTED_OUT", {"reason": "no_consent"})
    if deal.status in (DealStatus.ISSUED, DealStatus.RECOVERY_ACTIVE) and (
        stop_intent.honor_pending_declines(customer, deal, now)
        or kipps_evidence.honor_pending_live_declines(customer, deal, now)
    ):
        return ApiRefused(409, "DEAL_DECLINED", {"reason": "customer_declined", "deal_status": deal.status})
    if deal.status not in (DealStatus.ISSUED, DealStatus.RECOVERY_ACTIVE):
        code = {"escalated": "ESCALATED", "opted_out": "OPTED_OUT"}.get(deal.status, "DEAL_CLOSED")
        return ApiRefused(409, code, {"deal_status": deal.status})
    return None


def commercial_problem(deal, now):
    """New candidates and offers only inside the original commercial window."""
    original = deal.quotes.filter(kind=Quote.Kind.ORIGINAL).first()
    if original is None or not original.is_valid_at(now):
        return ApiRefused(409, "OFFER_EXPIRED_OR_SUPERSEDED", {"reason": "the original quotation has expired"})
    return None


def lock_deal(deal_id):
    customer_id = Deal.objects.values_list("customer_id", flat=True).get(pk=deal_id)
    customer = Customer.objects.select_for_update().get(pk=customer_id)
    deal = Deal.objects.select_for_update().get(pk=deal_id)
    return customer, deal


_lock = lock_deal  # older name used by the order service


def public_candidate(row, rank=None):
    return dict(row.explanation, candidate_ref=row.reference, rank=rank or row.rank)


_CASE_REASON = {"UNSUPPORTED_DATA": "unsupported_requirement", "DELIVERY_UNSUPPORTED": "delivery_unsupported",
                "SEARCH_INCOMPLETE": "other"}


def _review_case(customer, deal, code, reason, now):
    from . import escalation

    case, _created = escalation.open_case_locked(
        customer, deal, reason=_CASE_REASON.get(code, "other"), summary="%s: %s" % (code, reason or "staff review"),
        constraints={}, source="agent_function", now=now, is_simulated=True, request_handoff=True)
    return case


def _resolve_confirmed(customer, deal, confirmed, latest, data, event, now):
    """Caller holds customer -> deal locks and ``genuine`` is True."""
    if confirmed is not None and confirmed.data == data and brief_current(confirmed):
        return confirmed
    is_live = isinstance(event, ProviderInboundMessage)
    if is_live:
        latest.status, latest.live_confirmed_event, latest.confirmed_at = "confirmed", event, now
        latest.save(update_fields=["status", "live_confirmed_event", "confirmed_at"])
    else:
        latest.status, latest.confirmed_event, latest.confirmed_at = "confirmed", event, now
        latest.save(update_fields=["status", "confirmed_event", "confirmed_at"])
    record_event("quote.requirements_confirmed", deal=deal, customer=customer, source="customer_event",
                 now=now, is_simulated=not is_live,
                 detail={"brief": latest.reference,
                         "event": event.provider_message_id if is_live else event.reference})
    return latest


def find_alternatives(deal_id, *, requirements=None, source_event_ref=None, live_event_id=None, now=None,
                      scope="expanded", transport=None):
    """Customer authority first, then search. Returns (code, data). Presents
    no quote and holds no stock. ``requirements`` may be omitted when the
    source event confirms the latest proposed brief."""
    if scope not in SCOPES:
        raise RequirementsInvalid("scope")
    data, missing = normalize_requirements(requirements) if requirements is not None else (None, [])
    deadline = time.monotonic() + settings.RECOVERY["SEARCH_MAX_SECONDS"]
    refusal, result, case, present_brief = None, None, None, None
    with transaction.atomic():
        customer, deal = lock_deal(deal_id)
        now = decision_time(now)
        refusal = deal_problem(customer, deal, now) or commercial_problem(deal, now)
        event = None
        if refusal is None:
            if live_event_id is not None:
                event = ProviderInboundMessage.objects.select_related("conversation").filter(
                    pk=live_event_id, conversation__deal=deal
                ).first()
            else:
                event = SimulatedInboundMessage.objects.filter(
                    reference=source_event_ref, conversation__deal=deal,
                    author=SimulatedInboundMessage.Author.CUSTOMER).first()
            if event is None or event.received_at > now:
                refusal = ApiRefused(403, "FORBIDDEN")
        if refusal is None:
            latest = deal.requirement_sets.order_by("-revision").first()
            if data is None:  # the customer's confirmation of the latest proposal carries the values
                if latest is not None and _confirms_brief(deal, latest, event, now):
                    data = latest.data
                else:
                    result = ("NEED_CLARIFICATION", {"missing": ["requirements"]})
            elif missing:
                result = ("NEED_CLARIFICATION", {"missing": missing})
        if refusal is None and result is None:
            confirmed = terms.latest_confirmed(deal)
            genuine = (confirmed is not None and confirmed.data == data and brief_current(confirmed)) or (
                latest is not None and latest.data == data and _confirms_brief(deal, latest, event, now))
            if genuine and _deadline_exceeded(deadline):
                ctx, problem = None, ("SEARCH_INCOMPLETE", "search time limit exceeded", {})
            else:
                ctx, problem = context(Original.of_deal(deal), data, deal_id=deal.pk, customer_id=customer.pk,
                                       scope=scope, deadline=deadline if genuine else None)
            if problem is not None:
                if genuine and problem[0] == "SEARCH_INCOMPLETE":
                    rec = _resolve_confirmed(customer, deal, confirmed, latest, data, event, now)
                    case = _review_case(customer, deal, "SEARCH_INCOMPLETE", problem[1], now)
                    result = ("SEARCH_INCOMPLETE", {
                        "requirements_revision": rec.revision, "brief_ref": rec.reference, "scanned": 0,
                        "combinations": 0, "complete": False, "proven_minimum": False, "feasible_found": 0,
                        "reason": problem[1], "scope": scope, "candidates": [], "rejected": [],
                        "case_reference": case.reference,
                    })
                else:
                    # only genuinely customer-confirmed requirements may open a case or block the deal
                    if genuine and problem[0] in _CASE_REASON:
                        case = _review_case(customer, deal, problem[0], problem[1], now)
                    result = (problem[0], dict(problem[2], reason=problem[1], candidates=[],
                                               case_reference=case.reference if case else None))
            else:
                rec = None
                if genuine:
                    rec = _resolve_confirmed(customer, deal, confirmed, latest, data, event, now)
                else:
                    brief, _created = _propose(customer, deal, data, event, source="agent_hint", now=now)
                    if brief.presentation_attempted_at is None:
                        present_brief = brief.pk
                    result = _unconfirmed_result(deal, brief)
                if rec is not None:
                    result, case = _search_and_persist(customer, deal, rec, ctx, data, scope, deadline, now)
    if present_brief is not None:
        from . import presentation

        presentation.present_brief(present_brief, transport=transport, now=now)
        brief = QuoteRequirements.objects.get(pk=present_brief)
        result = _unconfirmed_result(brief.deal, brief)
    if case is not None:
        from . import escalation

        escalation.finish_handoff(case.pk, transport)
    if refusal is not None:
        raise refusal
    return result


def _search_and_persist(customer, deal, rec, ctx, data, scope, deadline, now):
    found = search(ctx, deadline)
    rows, case = [], None
    if found["code"] == "OK":
        sid = transaction.savepoint()
        for rank, cand in enumerate(found["candidates"][:MAX_CANDIDATES], start=1):
            if time.monotonic() > deadline:
                break
            row, _created = QuoteCandidate.objects.get_or_create(
                deal=deal, requirements=rec, canonical_key=cand["canonical_key"],
                fulfilment=data["fulfilment"], destination_pin=ctx["zone"].pin_code if ctx["zone"] else "",
                data_fingerprint=cand["fingerprint"],
                defaults={"reference": "CAND-%s" % uuid.uuid4().hex[:12].upper(), "rank": rank,
                          "configuration": cand["cfg"], "explanation": cand["explanation"],
                          "total_payable_paise": cand["total"], "created_at": now, "scope": scope,
                          "delivery_address": ctx["address"]})
            rows.append(row)
        if time.monotonic() > deadline:  # the bound covers the persisted result too
            transaction.savepoint_rollback(sid)
            rows, found = [], dict(found, code="SEARCH_INCOMPLETE", complete=False, candidates=[])
        else:
            transaction.savepoint_commit(sid)
    if found["code"] in ("SEARCH_INCOMPLETE", "UNSUPPORTED_DATA"):
        case = _review_case(customer, deal, found["code"], found["reason"], now)
    return (found["code"], {
        "requirements_revision": rec.revision, "brief_ref": rec.reference, "scanned": found["scanned"],
        "combinations": found["combinations"], "complete": found["complete"],
        "proven_minimum": found["complete"] and not found["undetermined"] and bool(rows),
        "feasible_found": found.get("feasible_found", len(rows)),
        "reason": found["reason"], "scope": scope,
        "candidates": [public_candidate(r, i) for i, r in enumerate(rows, start=1)],
        "rejected": [{k: v for k, v in r.items() if k != "canonical_key"} for r in found["rejected"]],
        "case_reference": case.reference if case else None}), case


def record_verified_requirements(deal_id, *, requirements, source_event_ref, authorized_by, now=None, transport=None):
    """Staff path: the retailer records what the customer asked for. This is
    a *proposal* like any other: it is presented to the customer as a brief
    and becomes authoritative only with the customer's exact confirmation.
    Returns the proposed requirement set."""
    if not (authorized_by or "").strip():
        raise RequirementsInvalid("authorized_by")
    data, missing = normalize_requirements(requirements)
    if missing:
        raise RequirementsInvalid("missing: %s" % ", ".join(missing))
    with transaction.atomic():
        customer, deal = lock_deal(deal_id)
        now = decision_time(now)
        event = SimulatedInboundMessage.objects.filter(
            reference=source_event_ref, conversation__deal=deal,
            author=SimulatedInboundMessage.Author.CUSTOMER).first()
        if event is None:
            raise RequirementsInvalid("the customer event is not part of this deal")
        brief, _created = _propose(customer, deal, data, event, source="staff_verified",
                                   authorized_by=authorized_by.strip()[:120], now=now)
        if brief.presentation_attempted_at is None:
            # Schedule guarded brief presentation strictly after the outermost
            # transaction commits so Admin save_model and outer transactions
            # never execute provider calls inside a DB transaction or on rollback.
            from . import presentation

            brief_id = brief.pk
            transaction.on_commit(lambda: presentation.present_brief(brief_id, transport=transport, now=now))
    return QuoteRequirements.objects.get(pk=brief.pk)


def recompute(deal, cand):
    """Re-evaluate a stored candidate against current data. Returns the fresh
    candidate dict, or (None, reasons)."""
    ctx, problem = context(Original.of_deal(deal), cand.requirements.data, deal_id=deal.pk,
                           customer_id=deal.customer_id, scope=cand.scope)
    if problem is not None:
        return None, [problem[1]]
    cfg = next((c for c in _domain(ctx) if c.pk == cand.configuration_id), None)
    if cfg is None:
        return None, ["configuration is no longer verified in scope"]
    for dropped in _subsets(ctx["optional"]):
        fresh, reasons, _total = evaluate(ctx, cfg, dropped)
        if fresh is not None and fresh["canonical_key"] == cand.canonical_key:
            return fresh, []
    return None, ["the combination is no longer feasible"]


def create_revised_quote(deal_id, *, candidate_ref, now=None):
    """Recheck the candidate against current data and persist one immutable
    prepared version. Returns (code, Quote). Supersedes earlier unaccepted
    prepared/presented versions. Repeating a call for the same candidate
    returns the same quote (it is validated again before presentation)."""
    refusal, quote = None, None
    with transaction.atomic():
        customer, deal = lock_deal(deal_id)
        now = decision_time(now)
        refusal = deal_problem(customer, deal, now) or commercial_problem(deal, now)
        cand = None
        if refusal is None:
            cand = QuoteCandidate.objects.select_related("requirements", "configuration").filter(
                deal=deal, reference=candidate_ref).first()
            if cand is None:
                refusal = ApiRefused(403, "FORBIDDEN")
        if refusal is None:
            existing = Quote.objects.select_for_update().filter(candidate=cand).first()
            if existing is not None:
                if existing.status in (Quote.Status.PREPARED, Quote.Status.PRESENTED) and existing.is_valid_at(now):
                    return "OK", existing  # exact retry
                refusal = ApiRefused(409, "OFFER_EXPIRED_OR_SUPERSEDED", {"offer_ref": existing.reference})
        if refusal is None:
            confirmed = terms.latest_confirmed(deal)
            if confirmed is None or cand.requirements_id != confirmed.pk:
                refusal = ApiRefused(409, "STALE_CANDIDATE", {"reason": "requirements changed"})
        if refusal is None:
            fresh, reasons = recompute(deal, cand)
            if fresh is None or fresh["fingerprint"] != cand.data_fingerprint \
                    or fresh["total"] != cand.total_payable_paise:
                refusal = ApiRefused(409, "STALE_CANDIDATE", {
                    "reason": "catalogue, policy, delivery or stock data changed", "reasons": reasons})
        if refusal is None:
            quote = _issue(customer, deal, cand.requirements, fresh["merch"]["lines"], fresh["delivery"],
                           cand.delivery_address, cand.fulfilment, cand.destination_pin, now, candidate=cand)
            record_event("quote.prepared", deal=deal, customer=customer, source="agent_function", now=now,
                         is_simulated=True, detail={"quote": quote.reference, "candidate": cand.reference,
                                                    "total_payable_paise": quote.total_payable_paise})
    if refusal is not None:
        raise refusal
    return "OK", quote


def _issue(customer, deal, requirements, lines, service, address, fulfilment, pin, now, candidate=None,
           replaces=None):
    """Persist one immutable prepared revised version (caller holds the
    customer and deal locks) and supersede earlier unaccepted versions."""
    Quote.objects.filter(deal=deal, status__in=[Quote.Status.PREPARED, Quote.Status.PRESENTED]) \
        .update(status=Quote.Status.SUPERSEDED)
    version = (deal.quotes.order_by("-version").values_list("version", flat=True).first() or 1) + 1
    total = sum(l["payable"] for l in lines) + (service["payable"] if service else 0)
    quote = Quote.objects.create(
        deal=deal, reference="Q-%s-v%d" % (deal.reference, version), version=version,
        kind=Quote.Kind.REVISED, status=Quote.Status.PREPARED, issued_at=now,
        expires_at=now + timedelta(seconds=settings.RECOVERY["REVISED_QUOTE_SECONDS"]),
        total_payable_paise=total, fulfilment=fulfilment, destination_pin=pin,
        delivery_net_paise=service["net"] if service else 0, delivery_tax_bps=service["tax_bps"] if service else 0,
        delivery_tax_paise=service["tax"] if service else 0, delivery_net_cost_paise=service["cost"] if service else 0,
        delivery_terms=service["terms"] if service else "pickup", delivery_address=address,
        delivery_address_text=address.address_text if address else "", requirements=requirements,
        candidate=candidate, replaces=replaces)
    for line in lines:
        product = line["product"]
        QuoteLine.objects.create(
            quote=quote, product=product, sku_snapshot=product.sku, name_snapshot=product.name,
            quantity=line["quantity"], unit_net_price_paise=line["unit_net"], tax_bps=line["tax_bps"],
            line_net_paise=line["net"], line_tax_paise=line["tax"], unit_net_cost_paise=product.net_unit_cost_paise,
            discount_net_paise=line.get("discount_net", 0), discount=line.get("discount"))
    quote.data_fingerprint = terms.quote_fingerprint(quote)
    quote.save(update_fields=["data_fingerprint"])
    return quote

"""Kipps-facing function endpoints (M2 subset) and the retailer dashboard."""
import json
import re
import uuid
from datetime import timedelta

from django.conf import settings
from django.db import connection
from django.db.models import Count, Sum
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, render
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt

from . import dashboard_queries as dq
from .auth import integration_credential, resolve_trusted_context, retailer_staff_required
from .models import (
    AGENT_ESCALATION_REASONS, BusinessEvent, BusinessPolicy, CompatibilityConfiguration, ConfigStatus,
    ConfigurationItem, Customer, Deal, DealStatus, DeliveryAddress, DeliveryZone, EscalationCase,
    EscalationReason, Inventory, Order, Product, QualificationRun, Quote, QuoteCandidate, QuoteRequirements,
    RecoveryAttempt, STOPPED_DEAL_STATUSES,
)
from .references import valid_reference
from .services import dispatch, escalation, kipps_evidence, orders, presentation, pricing, quoting, stop_intent, terms
from .services.errors import ApiRefused

MAX_BODY_BYTES = 16 * 1024


class _Invalid(Exception):
    pass


class _Forbidden(Exception):
    pass


def _reply(status, code, cid, data=None, simulated=False):
    outcome = "ok" if status == 200 else "error"
    return JsonResponse({"outcome": outcome, "code": code, "correlation_id": cid, "simulated": simulated,
                         "data": data or {}}, status=status)


def _rate_hit(key, now):
    window = now.replace(second=0, microsecond=0)
    with connection.cursor() as cur:
        cur.execute(
            "INSERT INTO recovery_ratecounter (key, window_start, count) VALUES (%s, %s, 1) "
            "ON CONFLICT (key, window_start) DO UPDATE SET count = recovery_ratecounter.count + 1 "
            "RETURNING count", [key, window])
        return cur.fetchone()[0]


_KIPPS_OPT_NONSTRING_TOP = {
    "find_alternatives": frozenset({"requirements"}),
    "escalate_deal": frozenset({"constraints"}),
}
_KIPPS_OPT_NONSTRING_NESTED = {
    ("find_alternatives", "requirements"): frozenset({
        "budget_paise", "budget_includes_delivery", "min_ram_gb", "min_storage_gb",
        "remove_items", "permitted_removals", "owned_roles", "permitted_substitution_roles", "preferences",
    }),
    ("escalate_deal", "constraints"): frozenset({"budget_paise", "ram_min_gb"}),
}


_KIPPS_OPT_NONSTRING_PREFS = frozenset({"ram_min_gb", "storage_min_gb"})


def _normalize_kipps_live_payload(fn_name, payload):
    """Narrowly normalize Kipps's observed Q1 wire quirk (omitted optional
    non-string attributes serialized as empty string ``""``) for live Kipps
    callers only. Preserves required fields, explicit False, explicit 0,
    explicit [] (e.g. permitted_substitution_roles=[]), and unknown keys."""
    if not isinstance(payload, dict):
        return payload
    out = dict(payload)
    for key in _KIPPS_OPT_NONSTRING_TOP.get(fn_name, ()):
        if key in out and out[key] == "":
            del out[key]
        elif key in out and isinstance(out[key], dict):
            nested_opt = _KIPPS_OPT_NONSTRING_NESTED.get((fn_name, key), ())
            cleaned = {nk: nv for nk, nv in out[key].items() if not (nk in nested_opt and nv == "")}
            if key == "requirements" and isinstance(cleaned.get("preferences"), dict):
                cleaned["preferences"] = {
                    pk: pv for pk, pv in cleaned["preferences"].items()
                    if not (pk in _KIPPS_OPT_NONSTRING_PREFS and pv == "")
                }
            out[key] = cleaned
    return out


def kipps_function(fields, rate_exempt=lambda context, payload: False):
    """Wrap a handler(context, payload, correlation_id) -> (code, data) with
    method, auth, size, JSON, field-allowlist, trusted-context and rate checks."""

    def decorate(handler):
        @csrf_exempt  # header-authenticated machine endpoint; no session cookies are used
        def view(request):
            cid = uuid.uuid4().hex
            if request.method != "POST":
                return _reply(405, "METHOD_NOT_ALLOWED", cid)
            credential = integration_credential(request)
            if credential is None:
                return _reply(401, "UNAUTHENTICATED", cid)
            if request.content_type != "application/json":
                return _reply(415, "UNSUPPORTED_MEDIA_TYPE", cid)
            try:
                length = int(request.META.get("CONTENT_LENGTH") or 0)
            except ValueError:
                length = MAX_BODY_BYTES + 1
            if length > MAX_BODY_BYTES or len(request.body) > MAX_BODY_BYTES:
                return _reply(413, "PAYLOAD_TOO_LARGE", cid)
            try:
                payload = json.loads(request.body or b"{}")
            except (ValueError, UnicodeDecodeError):
                return _reply(400, "VALIDATION_ERROR", cid)
            if not isinstance(payload, dict) or set(payload) - set(fields):
                return _reply(400, "VALIDATION_ERROR", cid)
            if credential == "live":
                payload = _normalize_kipps_live_payload(handler.__name__, payload)
            context = resolve_trusted_context(request, credential)
            if context is None:
                return _reply(403, "FORBIDDEN", cid)
            is_sim = not getattr(context, "is_live", False)
            now = timezone.now()
            if not rate_exempt(context, payload):
                if (_rate_hit("integration:%s" % credential, now) > settings.INTEGRATION_RATE_PER_MINUTE
                        or _rate_hit("conversation:%s" % context.reference, now)
                        > settings.CONVERSATION_RATE_PER_MINUTE):
                    return _reply(429, "RATE_LIMITED", cid, simulated=is_sim)
            try:
                code, data = handler(context, payload, cid)
            except _Invalid:
                return _reply(400, "VALIDATION_ERROR", cid, simulated=is_sim)
            except _Forbidden:
                return _reply(403, "FORBIDDEN", cid, simulated=is_sim)
            except (stop_intent.StopRefused, ApiRefused) as exc:
                return _reply(exc.status, exc.code, cid, exc.data or None, simulated=is_sim)
            return _reply(200, code, cid, data, simulated=is_sim)

        view.__name__ = handler.__name__
        return view

    return decorate


def _public_deal(deal, now):
    quote = Quote.objects.filter(deal=deal, kind=Quote.Kind.ORIGINAL).first()
    offer = Quote.objects.filter(deal=deal, kind=Quote.Kind.REVISED).exclude(
        status=Quote.Status.SUPERSEDED).order_by("-version").first()
    order = Order.objects.select_related("quote").filter(deal=deal).first()
    stopped = deal.status in STOPPED_DEAL_STATUSES
    return {
        "deal_reference": deal.reference,
        "status": deal.status,
        "status_label": deal.get_status_display(),
        "original_quote": None if quote is None else {
            "reference": quote.reference,
            "issued_at": quote.issued_at.isoformat(),
            "expires_at": quote.expires_at.isoformat(),
            "valid_now": quote.is_valid_at(now),
            "total_payable_paise": quote.total_payable_paise,
            "lines": [{"name": l.name_snapshot, "quantity": l.quantity, "line_payable_paise": l.line_payable_paise}
                      for l in quote.lines.order_by("sku_snapshot")],
        },
        "current_offer": None if offer is None else {
            "offer_ref": offer.reference, "status": offer.status, "total_payable_paise": offer.total_payable_paise,
            "expires_at": offer.expires_at.isoformat(), "valid_now": offer.is_valid_at(now)},
        "order": None if order is None else orders.order_data(order),
        "supported_actions": ["close_recovery"] if stopped else [
            "find_alternatives", "create_revised_quote", "present_original_offer", "confirm_order", "escalate_deal",
            "close_recovery"],
    }


@kipps_function(fields=())
def get_deal_context(context, payload, cid):
    return "OK", _public_deal(Deal.objects.get(pk=context.deal_id), timezone.now())


_PIN = re.compile(r"[1-9][0-9]{5}")


def _int(value, low, high):
    if type(value) is not int or not low <= value <= high:
        raise _Invalid
    return value


def _text(value, limit):
    if not isinstance(value, str) or len(value) > limit:
        raise _Invalid
    return value


def _constraints(raw):
    if raw is None:
        return {}
    if not isinstance(raw, dict) or set(raw) - {"budget_paise", "ram_min_gb", "fulfilment", "destination_pin",
                                                 "notes"}:
        raise _Invalid
    out = {}
    if "budget_paise" in raw:
        out["budget_paise"] = _int(raw["budget_paise"], 1, 1_000_000_000)
    if "ram_min_gb" in raw:
        out["ram_min_gb"] = _int(raw["ram_min_gb"], 1, 256)
    if "fulfilment" in raw:
        if raw["fulfilment"] not in ("pickup", "delivery"):
            raise _Invalid
        out["fulfilment"] = raw["fulfilment"]
    if "destination_pin" in raw:
        if not isinstance(raw["destination_pin"], str) or not _PIN.fullmatch(raw["destination_pin"]):
            raise _Invalid
        out["destination_pin"] = raw["destination_pin"]
    if "notes" in raw:
        out["notes"] = _text(raw["notes"], 300)
    return out


@kipps_function(fields=("reason", "summary", "constraints"))
def escalate_deal(context, payload, cid):
    reason = payload.get("reason")
    if reason not in AGENT_ESCALATION_REASONS:
        raise _Invalid
    summary = _text(payload.get("summary", ""), 1000)
    constraints = _constraints(payload.get("constraints"))
    if constraints:
        constraints["_source"] = "agent_function_hint"  # model-supplied, not verified facts
    case, created = escalation.escalate(
        context.deal_id, reason=reason, summary=summary, constraints=constraints, source="agent_function",
        correlation_id=cid, is_simulated=not getattr(context, "is_live", False),
    )
    return "ESCALATED", {
        "case_reference": case.reference, "repeat": not created, "automation_stopped": True,
        "handoff_status": case.handoff_status, "handoff_simulated": case.handoff_simulated,
    }


def _close_rate_exempt(context, payload):
    if getattr(context, "is_live", False):
        return kipps_evidence.has_live_stop_exempt(context.conversation)
    return stop_intent.exempt_from_rate_limit(context, payload)


@kipps_function(fields=("kind", "customer_event_ref"), rate_exempt=_close_rate_exempt)
def close_recovery(context, payload, cid):
    """The requested kind is a hint; services.stop_intent (or authenticated live
    kipps_evidence) decides from the customer's own message what may happen.
    In live mode, any model-supplied customer_event_ref is ignored."""
    kind = payload.get("kind")
    if kind not in stop_intent.KINDS:
        raise _Invalid
    if getattr(context, "is_live", False):
        return kipps_evidence.close_live_recovery(context.conversation, requested_kind=kind, correlation_id=cid)
    ref = valid_reference(payload.get("customer_event_ref"))
    if ref is None:
        raise _Invalid
    return stop_intent.close_recovery(context, ref, kind, correlation_id=cid)


@kipps_function(fields=("requirements", "source_event_ref"))
def find_alternatives(context, payload, cid):
    """Ranked, immutable candidates for the customer's *confirmed* requirement
    brief. Model-supplied values are a proposal: the backend presents them
    as a brief and returns REQUIREMENTS_UNCONFIRMED until the customer
    replies CONFIRM <brief>. In live mode, the authoritative customer message
    is resolved server-side from authenticated provider evidence."""
    requirements = payload.get("requirements")
    if requirements is not None and not isinstance(requirements, dict):
        raise _Invalid
    if getattr(context, "is_live", False):
        deal = Deal.objects.get(pk=context.deal_id)
        live_ev = kipps_evidence.resolve_live_source_event(
            context.conversation, deal, requirements_supplied=requirements is not None
        )
        if live_ev is None:
            raise _Forbidden
        try:
            return quoting.find_alternatives(context.deal_id, requirements=requirements, live_event_id=live_ev.pk)
        except quoting.RequirementsInvalid:
            raise _Invalid
    ref = valid_reference(payload.get("source_event_ref"))
    if ref is None:
        raise _Invalid
    try:
        return quoting.find_alternatives(context.deal_id, requirements=requirements, source_event_ref=ref)
    except quoting.RequirementsInvalid:
        raise _Invalid


@kipps_function(fields=("candidate_ref",))
def create_revised_quote(context, payload, cid):
    """Persist an immutable prepared version of a server-issued candidate and
    present it; it is presented only on verified outbound evidence."""
    ref = valid_reference(payload.get("candidate_ref"))
    if ref is None:
        raise _Invalid
    _code, quote = quoting.create_revised_quote(context.deal_id, candidate_ref=ref)
    code, quote = presentation.present_quote(quote.pk)
    return code, _public_quote(quote)


@kipps_function(fields=())
def present_original_offer(context, payload, cid):
    """Present the original quotation's exact snapshot terms (never repriced)
    so the customer can accept it with CONFIRM <reference>. Only while it is
    valid and no revised version exists; presented only on verified
    outbound evidence."""
    original = Quote.objects.filter(deal_id=context.deal_id, kind=Quote.Kind.ORIGINAL).first()
    if original is None:
        raise _Forbidden
    code, quote = presentation.present_quote(original.pk)
    return code, _public_quote(quote)


@kipps_function(fields=("offer_ref", "customer_event_ref"))
def confirm_order(context, payload, cid):
    """Atomic confirmation and reservation from independently verified
    customer acceptance. Returns the existing order on authorized replay.
    In live mode, any model-supplied customer_event_ref is ignored; the
    authoritative CONFIRM message is resolved server-side from Kipps evidence."""
    offer = valid_reference(payload.get("offer_ref"))
    if offer is None:
        raise _Invalid
    if getattr(context, "is_live", False):
        deal = Deal.objects.get(pk=context.deal_id)
        live_ev, err = kipps_evidence.resolve_live_confirmation_event(context.conversation, deal, offer_ref=offer)
        if err == "quote_missing":
            raise _Forbidden
        if err == "withdrawn_by_later_stop_or_decline":
            raise ApiRefused(409, "ACCEPTANCE_WITHDRAWN", {"reason": "the customer declined after accepting"})
        if live_ev is None:
            raise ApiRefused(409, "ACCEPTANCE_UNVERIFIED", {"offer_ref": offer})
        return orders.confirm_order(context.deal_id, offer_ref=offer, live=True, live_event_id=live_ev.pk)
    event = valid_reference(payload.get("customer_event_ref"))
    if event is None:
        raise _Invalid
    return orders.confirm_order(context.deal_id, offer_ref=offer, customer_event_ref=event)


def _public_quote(quote):
    presented = quote.status == quote.Status.PRESENTED
    return {
        "offer_ref": quote.reference, "version": quote.version, "status": quote.status,
        "expires_at": quote.expires_at.isoformat(), "total_payable_paise": quote.total_payable_paise,
        "fulfilment": quote.fulfilment, "presented": presented,
        "terms": presentation.offer_text(quote),
        "confirm_instruction": ("CONFIRM %s" % quote.reference) if presented else None,
    }


# --- Retailer dashboard ------------------------------------------------------
_REASON_LABELS = {
    "eligible": "Due now",
    "not_idle": "Waiting for idle threshold",
    "no_consent": "No consent",
    "stop_pending_review": "Customer STOP awaiting retailer review",
    "opted_out": "Opted out",
    "quote_expired": "Quotation expired",
    "other_active_recovery": "Another recovery active for this phone",
    "already_attempted": "Already attempted",
    "no_quote": "No quotation",
}


_ROLE_ORDER = (
    "cpu", "motherboard", "ram", "storage", "psu", "case", "gpu", "cooling", "monitor", "peripheral",
)
_COVERAGE_ORDER = ("bios", "memory", "storage", "physical", "thermal", "power", "graphics")


def _coverage_list(cfg):
    cov = (cfg.coverage or {}) if cfg is not None else {}
    out = []
    for key in _COVERAGE_ORDER:
        entry = cov.get(key)
        if isinstance(entry, dict):
            out.append({"key": key, "status": entry.get("status", ""), "detail": entry.get("detail", "")})
    return out


def _retail_payable_paise(product, qty=1):
    net = qty * product.net_unit_price_paise
    return net + pricing.line_tax(net, product.tax_bps)


def _readonly_current_evaluation(deal, original_quote, confirmed_req, now):
    """Strictly lock-free, zero-write read-only evaluation of current offerable
    configurations against the deal's confirmed requirements (C1/C2).
    Never calls quoting.context() (which takes FOR SHARE locks) and never writes."""
    if original_quote is None or confirmed_req is None:
        return None, ""
    req = confirmed_req.data or {}
    orig = quoting.Original.of_deal(deal)
    if orig is None:
        return None, "No original quotation lines available for read-only evaluation."
    policy = BusinessPolicy.objects.filter(key="default").first()
    if policy is None:
        return None, "Current read-only evaluation unavailable (no active business policy)."
    address = zone = None
    if req.get("fulfilment") == "delivery":
        address = (
            DeliveryAddress.objects.filter(customer_id=deal.customer_id, active=True)
            .order_by("-verified_at", "-id")
            .first()
        )
        pin = address.pin_code if address is not None else (req.get("destination_pin") or "")
        if address is None or not pin:
            return None, "Current read-only evaluation skipped (no active verified delivery address)."
        zone = DeliveryZone.objects.filter(pin_code=pin, enabled=True, retailer_backed=True).first()
        if zone is None:
            return None, f"Current read-only evaluation skipped (PIN {pin} is not currently serviceable)."

    configs = list(CompatibilityConfiguration.objects.offerable().order_by("canonical_key"))
    if not configs:
        return None, "No currently offerable verified configurations in catalogue."
    cfg_ids = [c.pk for c in configs]
    item_rows = list(
        ConfigurationItem.objects.filter(configuration_id__in=cfg_ids)
        .values_list("configuration_id", "product_id", "quantity")
    )
    product_ids = {pid for _cid, pid, _qty in item_rows} | {p.pk for p, _q, _pay in orig.lines}
    products = Product.objects.in_bulk(product_ids)
    orig.lines = [(products.get(p.pk, p), q, pay) for p, q, pay in orig.lines]
    stock = {i.product_id: i.on_hand - i.reserved for i in Inventory.objects.filter(product_id__in=product_ids)}
    by_cfg = {}
    for cid, pid, qty in item_rows:
        by_cfg.setdefault(cid, []).append((pid, qty))
    config_snapshots = {}
    for cfg in configs:
        rows = by_cfg.get(cfg.pk, [])
        resolved = [(products[pid], qty) for pid, qty in rows if pid in products]
        unresolved = [pid for pid, _qty in rows if pid not in products]
        config_snapshots[cfg.pk] = {
            "resolved": resolved,
            "unresolved": unresolved,
            "fingerprint": cfg.current_component_fingerprint(),
        }
    remove_items = set(req.get("remove_items") or [])
    owned_roles = set(req.get("owned_roles") or [])
    permitted_removals = set(req.get("permitted_removals") or [])
    explicit = [
        (p, q, pay) for p, q, pay in orig.lines
        if terms.removable(p) and (p.sku in remove_items or p.role in owned_roles)
    ]
    optional = [
        (p, q, pay) for p, q, pay in orig.lines
        if terms.removable(p) and p.sku in permitted_removals and (p, q, pay) not in explicit
    ]
    retained = [
        (p, q, pay) for p, q, pay in orig.lines
        if terms.is_accessory(p) and (p, q, pay) not in explicit and (p, q, pay) not in optional
    ]
    ctx = {
        "policy": policy,
        "original": orig,
        "original_core": [(p, q) for p, q, _pay in orig.lines if not terms.is_accessory(p)],
        "explicit_removed": explicit,
        "optional": optional,
        "retained": retained,
        "zone": zone,
        "address": address,
        "stock": stock,
        "configs": configs,
        "config_snapshots": config_snapshots,
        "req": req,
        "scope": "expanded",
    }
    found = quoting.search(ctx)
    seen = set()
    rejected = []
    for item in found.get("rejected") or []:
        key = (item.get("configuration"), tuple(item.get("reasons") or []))
        if key in seen:
            continue
        seen.add(key)
        rejected.append({
            "configuration": item.get("configuration", ""),
            "total_payable_paise": item.get("total_payable_paise"),
            "reasons": list(item.get("reasons") or []),
        })
    rejected.sort(key=lambda r: (r["total_payable_paise"] is None, r["total_payable_paise"] or 0, r["configuration"]))
    return {
        "evaluated_at": now,
        "code": found.get("code", ""),
        "complete": bool(found.get("complete")),
        "scanned": found.get("scanned", 0),
        "rejected": rejected,
    }, ""


def _build_component_diff(original_lines, focus_lines, confirmed_req):
    """Build exact role-aligned component diff strictly from persisted QuoteLine rows."""
    if not original_lines or not focus_lines:
        return []
    owned_roles = set((confirmed_req.data or {}).get("owned_roles") or []) if confirmed_req else set()
    orig_by_role = {l.product.role: l for l in original_lines}
    new_by_role = {l.product.role: l for l in focus_lines}
    all_roles = [r for r in _ROLE_ORDER if r in orig_by_role or r in new_by_role]
    for r in sorted((set(orig_by_role) | set(new_by_role)) - set(all_roles)):
        all_roles.append(r)
    diff = []
    for role in all_roles:
        o = orig_by_role.get(role)
        n = new_by_role.get(role)
        if o and n:
            if o.sku_snapshot == n.sku_snapshot and o.quantity == n.quantity:
                status, reason = "unchanged", "Unchanged"
            else:
                status, reason = "substituted", "Substituted"
        elif o and not n:
            status = "removed"
            reason = f"Removed (customer owns {role})" if role in owned_roles else "Removed (permitted)"
        else:
            status, reason = "added", "Added"
        diff.append({
            "role": role,
            "orig_sku": o.sku_snapshot if o else "",
            "orig_name": o.name_snapshot if o else "",
            "new_sku": n.sku_snapshot if n else "",
            "new_name": n.name_snapshot if n else "",
            "status": status,
            "reason": reason,
        })
    return diff


@retailer_staff_required
def dashboard(request):
    """Compact Operations Overview (/dashboard/).
    Preserves all authoritative commercial metrics, payment-pending (active
    confirmed only) totals, blocked vs closed stage distinction, and compact
    actionable strips while removing 8-table overload."""
    now = timezone.now()
    all_deals = list(Deal.objects.select_related("customer").order_by("-last_activity_at", "-created_at")[:250])
    all_rows, deal_summary = dq.build_deal_rows(all_deals, now)
    priority_rows = sorted(
        all_rows,
        key=lambda r: (r["priority_rank"], -r["deal"].last_activity_at.timestamp(), -r["deal"].pk),
    )[:12]
    stalled_all = [r for r in all_rows if r["is_stalled"]]
    stalled_all.sort(key=lambda r: (
        0 if r["stage"] == "due" else (1 if r["stage"] == "waiting" else 2),
        -r["deal"].last_activity_at.timestamp(),
        -r["deal"].pk,
    ))
    stalled_rows = stalled_all[:6]

    open_cases = list(
        EscalationCase.objects.select_related("deal", "customer")
        .filter(status=EscalationCase.Status.OPEN)
        .order_by("-created_at")[:6]
    )
    events = list(BusinessEvent.objects.select_related("deal").order_by("-created_at", "-id")[:10])
    offers = list(
        Quote.objects.select_related("deal", "candidate", "presented_message", "live_presented_message")
        .filter(kind=Quote.Kind.REVISED)
        .order_by("-issued_at", "-id")[:6]
    )
    orig_by_deal = {
        q.deal_id: q.total_payable_paise
        for q in Quote.objects.filter(kind=Quote.Kind.ORIGINAL, deal_id__in=[o.deal_id for o in offers])
    }
    offer_rows = []
    for q in offers:
        exp = (q.candidate.explanation or {}) if q.candidate_id else {}
        savings = exp.get("savings_vs_previous_paise")
        if savings is None and q.deal_id in orig_by_deal:
            savings = orig_by_deal[q.deal_id] - q.total_payable_paise
        offer_rows.append({
            "quote": q,
            "is_live_presented": q.live_presented_message_id is not None,
            "is_sim_presented": q.presented_message_id is not None,
            "config_label": exp.get("configuration", ""),
            "changed_roles": ", ".join(exp.get("changed_roles") or []),
            "removed_items": ", ".join(exp.get("removed_items") or []),
            "savings_paise": savings,
            "evidence_ref": exp.get("evidence_reference", ""),
        })

    active_run = QualificationRun.objects.select_related("deal").filter(
        status=QualificationRun.Status.OPEN, environment=settings.DEALRESCUE_ENV
    ).first()

    recent_orders = list(
        Order.objects.select_related("deal", "customer", "quote", "reservation")
        .order_by("status", "-confirmed_at", "-id")[:6]
    )
    order_rows = [{
        "order": o,
        "overdue": o.review_overdue(now),
        "holds": ", ".join(
            "%s×%d" % (l.product.sku, l.quantity)
            for l in o.reservation.lines.select_related("product").order_by("product__sku")
        ),
    } for o in recent_orders]

    verified_configs = list(
        CompatibilityConfiguration.objects.filter(status=ConfigStatus.VERIFIED).prefetch_related("items__product")
    )
    oem_verified = sum(1 for c in verified_configs if all(not it.product.is_synthetic for it in c.items.all()))
    synth_verified = len(verified_configs) - oem_verified
    order_summary = dq.payment_pending_order_summary()
    sc = dq.sidebar_counts()

    stage_strip = [
        {"key": k, "label": dq.STAGE_LABELS[k], "count": deal_summary["stage_counts"][k]}
        for k in dq.STAGE_ORDER
    ]

    metrics = {
        "due": deal_summary["due"],
        "due_value_paise": deal_summary["due_value_paise"],
        "active": sc["active_recoveries"],
        "open_cases": sc["open_cases"],
        "opted_out": Customer.objects.filter(opted_out_at__isnull=False).count(),
        "order_count": order_summary["pending_count"],
        "order_payable_paise": order_summary["pending_payable_paise"],
        "released_order_count": order_summary["released_count"],
        "verified_oem_configs": oem_verified,
        "verified_synth_configs": synth_verified,
        "total_deals": deal_summary["total_deals"],
    }
    return render(request, "recovery/dashboard.html", {
        "active_nav": "dashboard",
        "sidebar_counts": sc,
        "now": now,
        "rows": priority_rows,
        "stalled_rows": stalled_rows,
        "stalled_total": len(stalled_all),
        "stage_strip": stage_strip,
        "open_cases": open_cases,
        "events": events,
        "offer_rows": offer_rows,
        "order_rows": order_rows,
        "metrics": metrics,
        "live_enabled": settings.LIVE_MODE_ENABLED,
        "active_run": active_run,
        "env": settings.DEALRESCUE_ENV,
        "idle_seconds": settings.RECOVERY["IDLE_SECONDS"],
        "scan_seconds": settings.RECOVERY["SCAN_INTERVAL_SECONDS"],
        "automation_enabled": dispatch.automation_enabled(),
    })


@retailer_staff_required
def pipeline(request):
    """Searchable, filterable, sortable Recovery Pipeline (/dashboard/pipeline/).
    Strictly read-only GET queries; supports deal/quote ref search (never raw PII),
    mutually exclusive stage filters (Blocked separated from Closed), Synthetic /
    Non-synthetic origin filter, and deterministic sorting."""
    now = timezone.now()
    q_text = (request.GET.get("q") or "").strip()[:64]
    stage_filter = (request.GET.get("stage") or "all").strip().lower()
    if stage_filter not in ("all",) + dq.STAGE_ORDER:
        stage_filter = "all"
    origin_filter = (request.GET.get("origin") or "all").strip().lower()
    if origin_filter not in ("all", "non_synthetic", "synthetic"):
        origin_filter = "all"
    sort_key = (request.GET.get("sort") or "priority").strip().lower()
    valid_sorts = {k for k, _lbl in dq.SORT_CHOICES}
    if sort_key not in valid_sorts:
        sort_key = "priority"

    deals_qs = Deal.objects.select_related("customer").order_by("-last_activity_at", "-created_at")
    if origin_filter == "non_synthetic":
        deals_qs = deals_qs.filter(is_synthetic=False)
    elif origin_filter == "synthetic":
        deals_qs = deals_qs.filter(is_synthetic=True)

    all_rows, summary = dq.build_deal_rows(list(deals_qs[:500]), now)

    # Stage strip counts reflect current origin scope before stage/search narrowing
    stage_strip = [
        {"key": "all", "label": "All deals", "count": summary["total_deals"]},
    ] + [
        {"key": k, "label": dq.STAGE_LABELS[k], "count": summary["stage_counts"][k]}
        for k in dq.STAGE_ORDER
    ]

    filtered = all_rows
    if stage_filter != "all":
        filtered = [r for r in filtered if r["stage"] == stage_filter]
    if q_text:
        needle = q_text.lower()
        # Supported identifiers only: deal reference and associated quote references (never raw phone)
        filtered = [
            r for r in filtered
            if needle in r["deal"].reference.lower()
            or any(needle in ref.lower() for ref in r["quote_refs"])
        ]

    if sort_key == "activity_desc":
        filtered.sort(key=lambda r: (-r["deal"].last_activity_at.timestamp(), -r["deal"].pk))
    elif sort_key == "value_desc":
        filtered.sort(key=lambda r: (-(r["quote"].total_payable_paise if r["quote"] else -1), -r["deal"].pk))
    elif sort_key == "value_asc":
        filtered.sort(key=lambda r: (r["quote"] is None, r["quote"].total_payable_paise if r["quote"] else 0, r["deal"].pk))
    elif sort_key == "expiry_asc":
        filtered.sort(key=lambda r: (r["quote"] is None, r["quote"].expires_at.timestamp() if r["quote"] else 0, r["deal"].pk))
    else:
        filtered.sort(key=lambda r: (r["priority_rank"], -r["deal"].last_activity_at.timestamp(), -r["deal"].pk))

    active_run = QualificationRun.objects.select_related("deal").filter(
        status=QualificationRun.Status.OPEN, environment=settings.DEALRESCUE_ENV
    ).first()
    has_filters = bool(q_text or stage_filter != "all" or origin_filter != "all")
    total_db_deals = Deal.objects.count()

    return render(request, "recovery/pipeline.html", {
        "active_nav": "pipeline",
        "sidebar_counts": dq.sidebar_counts(),
        "now": now,
        "env": settings.DEALRESCUE_ENV,
        "live_enabled": settings.LIVE_MODE_ENABLED,
        "automation_enabled": dispatch.automation_enabled(),
        "active_run": active_run,
        "rows": filtered,
        "stage_strip": stage_strip,
        "q": q_text,
        "stage_filter": stage_filter,
        "origin_filter": origin_filter,
        "sort_key": sort_key,
        "origin_choices": dq.ORIGIN_CHOICES,
        "sort_choices": dq.SORT_CHOICES,
        "has_filters": has_filters,
        "total_db_deals": total_db_deals,
        "filtered_count": len(filtered),
        "due_value_paise": summary["due_value_paise"],
    })


@retailer_staff_required
def inbox(request):
    """Retailer Action Inbox (/dashboard/inbox/).
    Separates Open Customer Interventions, Resolved Customer Interventions,
    and strictly specific Administrative Fixture Records (Decision 8B.2-3)."""
    now = timezone.now()
    tab = (request.GET.get("tab") or "open").strip().lower()
    if tab not in ("open", "resolved", "admin", "all"):
        tab = "open"
    reason_filter = (request.GET.get("reason") or "all").strip().lower()
    valid_reasons = set(EscalationReason.values)
    if reason_filter != "all" and reason_filter not in valid_reasons:
        reason_filter = "all"
    origin_filter = (request.GET.get("origin") or "all").strip().lower()
    if origin_filter not in ("all", "non_synthetic", "synthetic"):
        origin_filter = "all"

    cases_qs = EscalationCase.objects.select_related("deal", "customer").order_by("-created_at", "-id")
    if origin_filter == "non_synthetic":
        cases_qs = cases_qs.filter(deal__is_synthetic=False)
    elif origin_filter == "synthetic":
        cases_qs = cases_qs.filter(deal__is_synthetic=True)

    all_cases = list(cases_qs[:300])
    deal_ids = list({c.deal_id for c in all_cases})
    orig_map = {
        q.deal_id: q for q in Quote.objects.filter(deal_id__in=deal_ids, kind=Quote.Kind.ORIGINAL)
    }
    rev_map = {}
    for q in Quote.objects.filter(deal_id__in=deal_ids, kind=Quote.Kind.REVISED).order_by("deal_id", "-version"):
        rev_map.setdefault(q.deal_id, q)

    enriched = []
    tab_counts = {"open": 0, "resolved": 0, "admin": 0, "all": 0}
    for c in all_cases:
        is_admin_fix = dq.is_administrative_fixture_retirement(c)
        if c.status == EscalationCase.Status.OPEN:
            bucket = "open"
        elif is_admin_fix:
            bucket = "admin"
        else:
            bucket = "resolved"
        tab_counts[bucket] += 1
        tab_counts["all"] += 1
        orig_q = orig_map.get(c.deal_id)
        rev_q = rev_map.get(c.deal_id)
        source_q = rev_q or orig_q
        guidance = dq.case_guidance(
            c, is_admin_fixture=is_admin_fix, source_quote_id=source_q.pk if source_q else None
        )
        enriched.append({
            "case": c,
            "bucket": bucket,
            "is_admin_fixture": is_admin_fix,
            "original_quote": orig_q,
            "latest_revised": rev_q,
            "discount_source_quote": source_q,
            "guidance_summary": guidance["summary"],
            "admin_hint": guidance["admin_hint"],
        })

    visible = enriched
    if tab != "all":
        visible = [item for item in visible if item["bucket"] == tab]
    if reason_filter != "all":
        visible = [item for item in visible if item["case"].reason == reason_filter]

    active_run = QualificationRun.objects.select_related("deal").filter(
        status=QualificationRun.Status.OPEN, environment=settings.DEALRESCUE_ENV
    ).first()
    has_filters = bool(reason_filter != "all" or origin_filter != "all")

    return render(request, "recovery/inbox.html", {
        "active_nav": "inbox",
        "sidebar_counts": dq.sidebar_counts(),
        "now": now,
        "env": settings.DEALRESCUE_ENV,
        "live_enabled": settings.LIVE_MODE_ENABLED,
        "automation_enabled": dispatch.automation_enabled(),
        "active_run": active_run,
        "tab": tab,
        "tab_counts": tab_counts,
        "reason_filter": reason_filter,
        "origin_filter": origin_filter,
        "reason_choices": EscalationReason.choices,
        "origin_choices": dq.ORIGIN_CHOICES,
        "items": visible,
        "has_filters": has_filters,
    })


@retailer_staff_required
def deal_detail(request, reference):
    """Strictly read-only Deal Recovery & Optimization Workspace (A2, C1-C5)."""
    now = timezone.now()
    deal = get_object_or_404(Deal.objects.select_related("customer"), reference=reference)
    original_quote = (
        Quote.objects.filter(deal=deal, kind=Quote.Kind.ORIGINAL)
        .prefetch_related("lines__product")
        .first()
    )
    revised_quotes = list(
        Quote.objects.select_related("candidate__configuration", "presented_message", "live_presented_message")
        .prefetch_related("lines__product")
        .filter(deal=deal, kind=Quote.Kind.REVISED)
        .order_by("-version")
    )
    focus_quote = next(
        (q for q in revised_quotes if q.status in (Quote.Status.ACCEPTED, Quote.Status.PRESENTED)),
        revised_quotes[0] if revised_quotes else None,
    )
    original_lines = list(original_quote.lines.select_related("product").order_by("sku_snapshot")) if original_quote else []
    focus_lines = list(focus_quote.lines.select_related("product").order_by("sku_snapshot")) if focus_quote else []

    latest_req = (
        QuoteRequirements.objects.select_related("presented_message", "live_presented_message")
        .filter(deal=deal)
        .order_by("-revision")
        .first()
    )
    confirmed_req = (
        QuoteRequirements.objects.select_related("presented_message", "live_presented_message")
        .filter(deal=deal, status="confirmed")
        .order_by("-revision")
        .first()
    )
    active_address = (
        DeliveryAddress.objects.filter(customer_id=deal.customer_id, active=True)
        .order_by("-verified_at", "-id")
        .first()
    )

    candidates = list(
        QuoteCandidate.objects.select_related("configuration")
        .filter(deal=deal)
        .order_by("-requirements__revision", "rank", "reference")[:10]
    )
    candidate_rows = []
    for cand in candidates:
        exp = cand.explanation or {}
        req_met = exp.get("requirements_met") or {}
        candidate_rows.append({
            "candidate": cand,
            "config_label": exp.get("configuration") or cand.configuration.label,
            "evidence_ref": exp.get("evidence_reference") or cand.configuration.evidence_reference,
            "evidence_rev": exp.get("evidence_revision") or cand.configuration.evidence_revision,
            "savings_paise": exp.get("savings_vs_previous_paise"),
            "changed_roles": ", ".join(exp.get("changed_roles") or []),
            "ram_gb": req_met.get("ram_gb"),
            "storage_gb": req_met.get("storage_gb"),
            "is_synthetic": any(it.product.is_synthetic for it in cand.configuration.items.select_related("product")),
        })

    focus_exp = (focus_quote.candidate.explanation or {}) if (focus_quote and focus_quote.candidate_id) else {}
    focus_savings = focus_exp.get("savings_vs_previous_paise")
    if focus_savings is None and original_quote and focus_quote:
        focus_savings = original_quote.total_payable_paise - focus_quote.total_payable_paise
    focus_delivery_payable = (
        (focus_quote.delivery_net_paise + focus_quote.delivery_tax_paise) if focus_quote else 0
    )
    focus_config = None
    if focus_quote and focus_quote.candidate_id:
        focus_config = focus_quote.candidate.configuration
    elif candidates:
        focus_config = candidates[0].configuration
    focus_config_items = (
        list(focus_config.items.select_related("product").order_by("product__sku")) if focus_config else []
    )

    order = (
        Order.objects.select_related("quote", "reservation")
        .filter(deal=deal)
        .first()
    )
    order_holds = (
        ", ".join(
            "%s×%d" % (l.product.sku, l.quantity)
            for l in order.reservation.lines.select_related("product").order_by("product__sku")
        )
        if order else ""
    )
    attempt = RecoveryAttempt.objects.filter(deal=deal).order_by("-authorized_at").first()
    cases = list(EscalationCase.objects.filter(deal=deal).order_by("-created_at"))
    events = list(BusinessEvent.objects.filter(deal=deal).order_by("-created_at", "-id")[:30])
    contacts_sync_event = (
        BusinessEvent.objects.filter(
            customer_id=deal.customer_id,
            kind__in=("contacts.synced", "contacts.sync_failed"),
        )
        .order_by("-created_at", "-id")
        .first()
    )

    ok, reason = dispatch.eligibility(deal, now)
    recovery_label = _REASON_LABELS.get(reason, reason) if deal.status == DealStatus.ISSUED else deal.get_status_display()

    # 5-stage persisted lifecycle stepper (zero fabricated states)
    has_open_case = any(c.status == "open" for c in cases)
    s1_state = "done" if original_quote else "blocked"
    s2_state = "done" if attempt else ("active" if ok else "")
    s3_state = "done" if confirmed_req else ("active" if latest_req else "")
    s4_state = "done" if (focus_quote and focus_quote.presented_at) else ("active" if focus_quote else "")
    s5_state = "done" if order else ("blocked" if (has_open_case or deal.status in (DealStatus.ESCALATED, DealStatus.OPTED_OUT, DealStatus.DECLINED)) else "")
    lifecycle_steps = [
        {
            "title": "Original quotation",
            "state": s1_state,
            "badge": "Issued" if original_quote else "Missing",
            "detail": (original_quote.reference if original_quote else "None"),
        },
        {
            "title": "Recovery outreach",
            "state": s2_state,
            "badge": (
                "Accepted" if (attempt and attempt.state in ("accepted", "provider_accepted"))
                else (attempt.get_state_display() if attempt else ("Due now" if ok else "Pending"))
            ),
            "detail": ("SIMULATED" if (attempt and attempt.is_simulated) else ("Authorized" if attempt else recovery_label)),
        },
        {
            "title": "Customer requirements",
            "state": s3_state,
            "badge": ("Confirmed" if confirmed_req else ("Proposed" if latest_req else "None")),
            "detail": (confirmed_req.reference if confirmed_req else (latest_req.reference if latest_req else "Awaiting brief")),
        },
        {
            "title": "Verified quotation",
            "state": s4_state,
            "badge": (
                "Accepted" if (focus_quote and focus_quote.status == Quote.Status.ACCEPTED)
                else ("Presented" if (focus_quote and focus_quote.status == Quote.Status.PRESENTED)
                      else (focus_quote.get_status_display() if focus_quote else "None"))
            ),
            "detail": (focus_quote.reference if focus_quote else "Not prepared"),
        },
        {
            "title": "Order & reservation",
            "state": s5_state,
            "badge": (
                "Payment pending" if order
                else ("Intervention" if has_open_case
                      else ("Not ordered" if deal.status == DealStatus.ISSUED else deal.get_status_display()))
            ),
            "detail": (order.reference if order else ("Human review active" if has_open_case else "No stock held")),
        },
    ]

    current_eval, current_eval_note = _readonly_current_evaluation(deal, original_quote, confirmed_req, now)
    active_run = QualificationRun.objects.select_related("deal").filter(
        status=QualificationRun.Status.OPEN, environment=settings.DEALRESCUE_ENV
    ).first()
    open_case = next((c for c in cases if c.status == EscalationCase.Status.OPEN), None)
    next_action = dq.derive_next_action(
        deal, eligible=ok, reason=reason,
        due_at=dispatch.due_at(deal) if reason == "not_idle" else None,
        latest_req=latest_req, focus_quote=focus_quote, order=order, open_case=open_case,
    )
    case_rows = [
        {"case": c, "is_admin_fixture": dq.is_administrative_fixture_retirement(c)}
        for c in cases
    ]

    is_stalled_quote = (deal.status == DealStatus.ISSUED and original_quote is not None and order is None)
    due_at_val = dispatch.due_at(deal) if reason == "not_idle" else None

    return render(request, "recovery/deal_detail.html", {
        "active_nav": "pipeline",
        "sidebar_counts": dq.sidebar_counts(),
        "now": now,
        "env": settings.DEALRESCUE_ENV,
        "live_enabled": settings.LIVE_MODE_ENABLED,
        "automation_enabled": dispatch.automation_enabled(),
        "active_run": active_run,
        "deal": deal,
        "eligible": ok,
        "eligibility_reason": reason,
        "due_at": due_at_val,
        "is_stalled_quote": is_stalled_quote,
        "recovery_label": recovery_label,
        "next_action": next_action,
        "lifecycle_steps": lifecycle_steps,
        "original_quote": original_quote,
        "original_lines": original_lines,
        "original_expired": bool(original_quote and not original_quote.is_valid_at(now)),
        "focus_quote": focus_quote,
        "discount_source_quote": focus_quote or original_quote,
        "has_synthetic_candidate": any(c["is_synthetic"] for c in candidate_rows),
        "focus_lines": focus_lines,
        "focus_config_label": focus_exp.get("configuration", ""),
        "focus_savings_paise": focus_savings,
        "focus_budget": focus_exp.get("budget"),
        "focus_delivery_payable_paise": focus_delivery_payable,
        "focus_tradeoffs": focus_exp.get("tradeoffs") or [],
        "diff_rows": _build_component_diff(original_lines, focus_lines, confirmed_req),
        "latest_req": latest_req,
        "latest_req_source_label": dq.humanize_brief_source(latest_req.source, latest_req.status) if latest_req else "",
        "confirmed_req": confirmed_req,
        "active_address": active_address,
        "candidate_rows": candidate_rows,
        "current_eval": current_eval,
        "current_eval_note": current_eval_note,
        "focus_config": focus_config,
        "focus_config_items": focus_config_items,
        "focus_config_coverage": _coverage_list(focus_config),
        "order": order,
        "order_holds": order_holds,
        "order_overdue": order.review_overdue(now) if order else False,
        "cases": cases,
        "case_rows": case_rows,
        "contacts_sync_event": contacts_sync_event,
        "events_recent": events[:10],
        "events_older": events[10:],
        "events": events,
    })


@retailer_staff_required
def catalogue(request):
    """Strictly read-only Hardware Catalogue & OEM Compatibility Evidence page (A3)."""
    now = timezone.now()
    configs = list(
        CompatibilityConfiguration.objects.prefetch_related("items__product").order_by("status", "canonical_key")
    )
    config_rows = []
    oem_verified = synth_total = 0
    for cfg in configs:
        items_qs = list(cfg.items.select_related("product").order_by("product__role", "product__sku"))
        is_synth = any(it.product.is_synthetic for it in items_qs) or (cfg.evidence_reference or "").startswith("SYNTHETIC")
        if is_synth:
            synth_total += 1
        elif cfg.status == ConfigStatus.VERIFIED:
            oem_verified += 1
        items = [{"product": it.product, "payable_paise": _retail_payable_paise(it.product, it.quantity)} for it in items_qs]
        config_rows.append({
            "cfg": cfg,
            "is_synthetic": is_synth,
            "items": items,
            "total_payable_paise": sum(i["payable_paise"] for i in items),
            "coverage": _coverage_list(cfg),
        })
    config_rows.sort(key=lambda r: (r["is_synthetic"], r["cfg"].status != ConfigStatus.VERIFIED, r["cfg"].label))

    inv_by_pid = {i.product_id: i for i in Inventory.objects.all()}
    products = list(Product.objects.order_by("is_synthetic", "role", "sku"))
    product_rows = []
    reserved_units = oem_products = synth_products = active_products = 0
    for p in products:
        inv = inv_by_pid.get(p.pk)
        on_hand = inv.on_hand if inv else 0
        reserved = inv.reserved if inv else 0
        reserved_units += reserved
        if p.active:
            active_products += 1
        if p.is_synthetic:
            synth_products += 1
        else:
            oem_products += 1
        product_rows.append({
            "product": p,
            "retail_payable_paise": _retail_payable_paise(p, 1),
            "on_hand": on_hand,
            "reserved": reserved,
            "available": on_hand - reserved,
        })

    active_run = QualificationRun.objects.select_related("deal").filter(
        status=QualificationRun.Status.OPEN, environment=settings.DEALRESCUE_ENV
    ).first()
    return render(request, "recovery/catalogue.html", {
        "active_nav": "catalogue",
        "sidebar_counts": dq.sidebar_counts(),
        "now": now,
        "env": settings.DEALRESCUE_ENV,
        "live_enabled": settings.LIVE_MODE_ENABLED,
        "automation_enabled": dispatch.automation_enabled(),
        "active_run": active_run,
        "config_rows": config_rows,
        "product_rows": product_rows,
        "summary": {
            "oem_verified": oem_verified,
            "synthetic_total": synth_total,
            "active_products": active_products,
            "oem_products": oem_products,
            "synthetic_products": synth_products,
            "reserved_units": reserved_units,
        },
    })

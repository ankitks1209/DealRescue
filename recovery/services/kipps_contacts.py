"""Authoritative one-way PostgreSQL -> Kipps Contacts/CMS sync & follow-up
segmentation service (Q5).

Invariants:
- PostgreSQL remains the SOLE authority for pricing, margins, compatibility,
  consent, opt-out, reservations, and order state.
- Kipps Contacts is strictly a downstream operational projection; a CRM tag is
  NEVER treated as authoritative customer consent or eligibility.
- All external Kipps API calls execute strictly OUTSIDE commercial database
  transactions. Provider failures are recorded truthfully as
  ``contacts.sync_failed`` events and never roll back or corrupt commercial ops.
- Preserves unrelated Kipps contact fields, tags, and staff assignments; never
  leaks wholesale costs, margins, raw delivery addresses, or acceptance secrets.
- Deterministic multi-deal resolution per customer prevents older deals or
  stale events from overwriting newer authoritative lifecycle state.
"""
import hashlib
import json

from django.conf import settings
from django.db import connection
from django.utils import timezone

from ..models import (
    BusinessEvent, Customer, Deal, DealStatus, EscalationCase, Order, Quote,
)
from ..providers.kipps_contacts import (
    AmbiguousContactMatch, ContactsApiError, ContactsSyncDisabled, KippsContactsClient,
)
from . import dispatch, kipps_evidence, stop_intent
from .events import record_event
from .kipps_evidence import normalize_phone

_CONTACTS_SYNC_ADVISORY_KEY = 0x44524353  # 'DRCS' session-level advisory lock namespace

CUSTOM_FIELD_SPECS = (
    {"name": "dr_deal_ref", "type": "text"},
    {"name": "dr_recovery_stage", "type": "text"},
    {"name": "dr_quote_ref", "type": "text"},
    {"name": "dr_quote_payable_inr", "type": "number"},
    {"name": "dr_order_ref", "type": "text"},
    {"name": "dr_escalation_case", "type": "text"},
)

TAG_STALLED = "dealrescue-stalled"
TAG_RECOVERY_ACTIVE = "dealrescue-recovery-active"
TAG_ESCALATED = "dealrescue-escalated"
TAG_ORDER_PENDING = "dealrescue-order-pending"
TAG_OPTED_OUT = "dealrescue-opted-out"

LIFECYCLE_TAGS = (
    TAG_STALLED,
    TAG_RECOVERY_ACTIVE,
    TAG_ESCALATED,
    TAG_ORDER_PENDING,
    TAG_OPTED_OUT,
)
LIFECYCLE_TAG_SET = frozenset(LIFECYCLE_TAGS)

SEGMENT_TAGS = {
    "stalled": TAG_STALLED,
    "escalated": TAG_ESCALATED,
    "order_pending": TAG_ORDER_PENDING,
}

TRIGGER_EVENT_KINDS = frozenset({
    "deal.created",
    "recovery.authorized",
    "quote.presented",
    "order.confirmed",
    "reservation.released",
    "escalation.opened",
    "escalation.resolved",
    "consent.opt_out",
    "consent.opt_in",
    "deal.declined",
    "deal.resumed_for_discount",
    "discount.approved",
    "contacts.sync_failed",
})


def _paise_to_inr_number(paise):
    if paise is None:
        return 0.0
    return round(int(paise) / 100.0, 2)


def _extract_tag_names(contact):
    out = []
    for t in (contact.get("tags") or []):
        name = t.get("name") if isinstance(t, dict) else str(t)
        name = str(name or "").strip()
        if name and name not in out:
            out.append(name)
    return out


def _evaluate_deal_state(customer, deal, now):
    """Classify one deal using strictly authoritative persisted PostgreSQL rows.
    Returns (priority, stage, tag, latest_quote, order, open_case)."""
    order = Order.objects.select_related("quote").filter(deal=deal).first()
    open_case = EscalationCase.objects.filter(
        deal=deal, status=EscalationCase.Status.OPEN
    ).order_by("-created_at", "-id").first()
    latest_quote = (
        Quote.objects.filter(deal=deal, status__in=(Quote.Status.ACCEPTED, Quote.Status.PRESENTED))
        .order_by("-version")
        .first()
        or Quote.objects.filter(deal=deal).order_by("-version").first()
    )

    if order is not None and order.status == Order.Status.CONFIRMED and order.payment_status == Order.Payment.PENDING:
        return (1, "order_pending", TAG_ORDER_PENDING, order.quote, order, open_case)
    if open_case is not None:
        return (2, "escalated", TAG_ESCALATED, latest_quote, order, open_case)
    if deal.status == DealStatus.RECOVERY_ACTIVE:
        return (3, "recovery_active", TAG_RECOVERY_ACTIVE, latest_quote, order, None)
    if deal.status == DealStatus.ISSUED:
        eligible, reason = dispatch.eligibility(deal, now, customer=customer)
        if eligible:
            return (4, "stalled", TAG_STALLED, latest_quote, order, None)
        if reason == "not_idle":
            return (5, "waiting_idle", None, latest_quote, order, None)
        return (6, "blocked", None, latest_quote, order, None)
    return (7, "closed", None, latest_quote, order, None)


def build_customer_projection(customer, *, now=None):
    """Compute the deterministic, non-sensitive Kipps Contacts projection for a
    customer from current authoritative PostgreSQL state across all their deals.

    Account-wide opt-out / unresolved STOP always takes precedence over every deal.
    Among multiple deals, highest authoritative lifecycle priority wins (tie-broken
    by latest activity, latest created_at, highest pk) so older deals can never
    overwrite newer authoritative state."""
    now = now or timezone.now()
    deals = list(Deal.objects.filter(customer=customer).order_by("-last_activity_at", "-created_at", "-pk"))
    if not deals:
        return None

    evaluated = []
    for d in deals:
        prio, stage, tag, quote, order, open_case = _evaluate_deal_state(customer, d, now)
        evaluated.append((prio, -d.last_activity_at.timestamp(), -d.created_at.timestamp(), -d.pk,
                          d, stage, tag, quote, order, open_case))
    evaluated.sort(key=lambda row: row[:4])
    _prio, _la, _ca, _pk, auth_deal, stage, tag, quote, order, open_case = evaluated[0]

    # Account-wide opt-out / pending STOP (simulated or live) always takes precedence!
    opted_out = (
        customer.opted_out_at is not None
        or stop_intent.unresolved_stop(customer)
        or kipps_evidence.has_pending_live_stop(customer)
    )
    if opted_out:
        stage = "opted_out"
        tag = TAG_OPTED_OUT

    custom_fields = {
        "dr_deal_ref": auth_deal.reference,
        "dr_recovery_stage": stage,
        "dr_quote_ref": quote.reference if quote is not None else "",
        "dr_quote_payable_inr": _paise_to_inr_number(quote.total_payable_paise) if quote is not None else 0.0,
        "dr_order_ref": order.reference if order is not None else "",
        "dr_escalation_case": open_case.reference if open_case is not None else "",
    }
    hash_payload = json.dumps({"tag": tag, "custom_fields": custom_fields}, sort_keys=True)
    state_hash = hashlib.sha256(hash_payload.encode("utf-8")).hexdigest()[:24]
    return {
        "customer": customer,
        "deal": auth_deal,
        "stage": stage,
        "tag": tag,
        "custom_fields": custom_fields,
        "state_hash": state_hash,
    }


def _merge_tags(existing_tags, new_lifecycle_tag):
    preserved = [t for t in existing_tags if t not in LIFECYCLE_TAG_SET]
    if new_lifecycle_tag:
        preserved.append(new_lifecycle_tag)
    return preserved


def _custom_fields_equal(existing_cf, desired_dr_fields):
    for k, expected in desired_dr_fields.items():
        if k not in existing_cf:
            return False
        actual = existing_cf[k]
        if isinstance(expected, float):
            try:
                if abs(float(actual) - expected) > 1e-6:
                    return False
            except (TypeError, ValueError):
                return False
        elif str(actual if actual is not None else "") != str(expected):
            return False
    return True


def _try_advisory_lock(customer_id):
    """Acquire a non-blocking PostgreSQL session-level advisory lock outside any
    commercial transaction so concurrent workers serialize per customer without
    blocking commercial row locks."""
    with connection.cursor() as cur:
        cur.execute("SELECT pg_try_advisory_lock(%s, %s)", [_CONTACTS_SYNC_ADVISORY_KEY, int(customer_id)])
        return bool(cur.fetchone()[0])


def _release_advisory_lock(customer_id):
    with connection.cursor() as cur:
        cur.execute("SELECT pg_advisory_unlock(%s, %s)", [_CONTACTS_SYNC_ADVISORY_KEY, int(customer_id)])


def sync_customer_contact(customer_id, *, client=None, source="worker", now=None,
                          ensure_schema=True, reconcile_on_drift=True, _reconcile_depth=0):
    """Synchronize one customer's authoritative DealRescue state to their
    existing Kipps Contact record. Strictly outside any DB transaction.

    Uses a non-blocking per-customer PostgreSQL session advisory lock to
    serialize concurrent workers and performs post-PATCH authoritative drift
    verification so delayed stale writes cannot permanently mask newer state."""
    if connection.in_atomic_block:
        raise RuntimeError("sync_customer_contact must never be called inside a PostgreSQL transaction.")

    proj_now = now or timezone.now()
    customer = Customer.objects.get(pk=customer_id)
    proj = build_customer_projection(customer, now=proj_now)
    if proj is None:
        return {"status": "skipped", "reason": "no_deals_for_customer"}

    # Outer call acquires the per-customer session advisory lock; bounded
    # recursive reconciliation reuses the held lock on the same connection.
    acquired_lock = False
    if _reconcile_depth == 0:
        if not _try_advisory_lock(customer.pk):
            return {"status": "skipped", "reason": "sync_in_progress", "deal_ref": proj["deal"].reference}
        acquired_lock = True

    auth_deal = proj["deal"]
    client = client or KippsContactsClient()

    try:
        if ensure_schema:
            client.ensure_custom_fields(CUSTOM_FIELD_SPECS)
            client.ensure_tags(LIFECYCLE_TAGS)

        contact = client.find_contact_by_phone(customer.phone_e164)
        if contact is None:
            record_event(
                "contacts.sync_failed", deal=auth_deal, customer=customer, source=source, now=timezone.now(),
                detail={"error_code": "contact_not_found", "deal_ref": auth_deal.reference, "stage": proj["stage"],
                        "state_hash": proj["state_hash"]},
            )
            return {"status": "failed", "error_code": "contact_not_found", "deal_ref": auth_deal.reference}

        contact_id = str(contact["id"])
        existing_tags = _extract_tag_names(contact)
        desired_tags = _merge_tags(existing_tags, proj["tag"])
        existing_cf = dict(contact.get("custom_fields") or {})
        merged_cf = {**existing_cf, **proj["custom_fields"]}

        if set(existing_tags) == set(desired_tags) and _custom_fields_equal(existing_cf, proj["custom_fields"]):
            action = "noop_already_synced"
        else:
            client.patch_contact(contact_id, tags=desired_tags, custom_fields=merged_cf)
            action = "patched"

        # Record completion time AFTER provider HTTP finishes so audit ordering
        # reflects actual write landing order at Kipps (never masked by an older
        # pre-HTTP timestamp).
        completed_at = timezone.now()
        customer.refresh_from_db()
        post_proj = build_customer_projection(customer, now=max(proj_now, completed_at))
        drifted = bool(post_proj is not None and post_proj["state_hash"] != proj["state_hash"])

        detail = {
            "contact_id": contact_id,
            "deal_ref": auth_deal.reference,
            "stage": proj["stage"],
            "tag": proj["tag"] or "",
            "quote_ref": proj["custom_fields"]["dr_quote_ref"],
            "quote_payable_inr": proj["custom_fields"]["dr_quote_payable_inr"],
            "order_ref": proj["custom_fields"]["dr_order_ref"],
            "escalation_case": proj["custom_fields"]["dr_escalation_case"],
            "action": action,
            "state_hash": proj["state_hash"],
        }
        if drifted:
            detail["stale_during_sync"] = True
        record_event("contacts.synced", deal=auth_deal, customer=customer, source=source, now=completed_at, detail=detail)

        if drifted and reconcile_on_drift and _reconcile_depth < 1:
            return sync_customer_contact(
                customer_id, client=client, source=source, now=max(proj_now, completed_at),
                ensure_schema=False, reconcile_on_drift=False, _reconcile_depth=_reconcile_depth + 1,
            )
        return {"status": "synced", **detail}
    except (AmbiguousContactMatch, ContactsApiError, ContactsSyncDisabled) as exc:
        err_code = getattr(exc, "error_code", "contacts_sync_disabled")
        record_event(
            "contacts.sync_failed", deal=auth_deal, customer=customer, source=source, now=timezone.now(),
            detail={
                "error_code": err_code,
                "detail": str(exc)[:200],
                "deal_ref": auth_deal.reference,
                "stage": proj["stage"],
                "state_hash": proj["state_hash"],
            },
        )
        return {"status": "failed", "error_code": err_code, "detail": str(exc), "deal_ref": auth_deal.reference}
    finally:
        if acquired_lock:
            _release_advisory_lock(customer.pk)


def sync_deal_contact(deal_id, *, client=None, source="worker", now=None, ensure_schema=True):
    """Entry point keyed by deal_id — always resolves and syncs the customer's
    authoritative current state across all deals (stale-event safe)."""
    customer_id = Deal.objects.values_list("customer_id", flat=True).get(pk=deal_id)
    return sync_customer_contact(customer_id, client=client, source=source, now=now, ensure_schema=ensure_schema)


def process_pending_contact_syncs(*, client=None, now=None, allow_in_test=False, limit=25):
    """Automated worker hook (called strictly outside commercial DB transactions).
    Returns immediately with zero network calls when disabled or in demo/test.
    Enforces ``limit`` against actual sync attempts (never pre-slicing already-
    synced customers, preventing starvation beyond 25 customers)."""
    if not allow_in_test:
        if settings.DEALRESCUE_ENV in ("demo", "test"):
            return {"synced": 0, "failed": 0, "skipped_reason": "non_live_environment"}
        if not getattr(settings, "KIPPS_CONTACTS_SYNC_ENABLED", False):
            return {"synced": 0, "failed": 0, "skipped_reason": "contacts_sync_disabled"}

    if connection.in_atomic_block:
        raise RuntimeError("process_pending_contact_syncs must never run inside a PostgreSQL transaction.")

    now = now or timezone.now()
    allowed_deals = set(getattr(settings, "KIPPS_CONTACTS_ALLOWED_DEALS", ()) or ())
    cust_qs = Customer.objects.filter(deals__isnull=False).distinct().order_by("id")
    if not allow_in_test:
        cust_qs = cust_qs.filter(is_synthetic=False)
    if allowed_deals:
        cust_qs = cust_qs.filter(deals__reference__in=allowed_deals).distinct()

    # Partition pending customers so fresh/changed states run ahead of repeated
    # retries for previously failing customers (preventing starvation while still
    # retrying failures on every cycle within `limit`).
    fresh_pending = []
    retry_pending = []
    noop = 0
    for customer in cust_qs.iterator(chunk_size=100):
        proj = build_customer_projection(customer, now=now)
        if proj is None:
            continue
        if allowed_deals and proj["deal"].reference not in allowed_deals:
            continue
        last_ok = (
            BusinessEvent.objects.filter(customer=customer, kind="contacts.synced")
            .order_by("-created_at", "-id")
            .first()
        )
        if last_ok is not None and (last_ok.detail or {}).get("state_hash") == proj["state_hash"]:
            noop += 1
            continue
        last_fail = (
            BusinessEvent.objects.filter(customer=customer, kind="contacts.sync_failed")
            .order_by("-created_at", "-id")
            .first()
        )
        if last_fail is not None and (last_fail.detail or {}).get("state_hash") == proj["state_hash"]:
            retry_pending.append(customer)
        else:
            fresh_pending.append(customer)

    work_queue = (fresh_pending + retry_pending)[:limit]
    if not work_queue:
        return {"synced": 0, "failed": 0, "noop": noop, "skipped_reason": ""}

    client = client or KippsContactsClient()
    schema_ensured = False
    synced = failed = 0
    for customer in work_queue:
        res = sync_customer_contact(
            customer.pk, client=client, source="worker", now=now, ensure_schema=not schema_ensured,
        )
        if res.get("status") == "synced":
            schema_ensured = True
            synced += 1
        elif res.get("status") == "failed":
            failed += 1
    return {"synced": synced, "failed": failed, "noop": noop, "skipped_reason": ""}


def query_followup_segment(segment, *, client=None, now=None, page=1, page_size=100):
    """Query Kipps Contacts via POST /api/v1/contacts/filter/ for a lifecycle
    follow-up segment (stalled | escalated | order_pending), excluding opted-out
    contacts AND independently revalidating local PostgreSQL consent & eligibility
    before marking any contact actionable. Never sends WhatsApp messages."""
    if connection.in_atomic_block:
        raise RuntimeError("query_followup_segment must never run inside a PostgreSQL transaction.")
    if segment not in SEGMENT_TAGS:
        raise ValueError(f"Unsupported follow-up segment {segment!r}; expected one of {sorted(SEGMENT_TAGS)}")

    now = now or timezone.now()
    tag = SEGMENT_TAGS[segment]
    client = client or KippsContactsClient()
    # Kipps POST /api/v1/contacts/filter/ requires Tag UUIDs in `tags` (passing tag
    # display names causes HTTP 500 on live Kipps UUID parsing; verified during Q5).
    org_tags = client.list_tags()
    tag_obj = next((t for t in org_tags if isinstance(t, dict) and str(t.get("name") or "").strip() == tag), None)
    if tag_obj is None or not tag_obj.get("id"):
        return {
            "segment": segment,
            "tag": tag,
            "tag_id": None,
            "provider_count": 0,
            "actionable_count": 0,
            "contacts": [],
        }
    tag_id = str(tag_obj["id"])
    raw = client.filter_contacts(
        tags=[tag_id], tag_logic="AND", page=page, page_size=page_size,
    )
    rows = raw.get("results") if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])

    evaluated = []
    for item in rows:
        if not isinstance(item, dict):
            continue
        item_tags = _extract_tag_names(item)
        # Always exclude opted-out CRM contacts before local PostgreSQL revalidation
        if TAG_OPTED_OUT in item_tags:
            continue
        phone = normalize_phone(item.get("phone_number"))
        if not phone:
            cc = str(item.get("country_code") or "").strip()
            nat = str(item.get("national_number") or "").strip()
            phone = normalize_phone(f"{cc}{nat}")

        local_cust = Customer.objects.filter(phone_e164=phone).first() if phone else None
        actionable = False
        reason = "no_local_customer"
        deal_ref = ""
        if local_cust is not None:
            if local_cust.opted_out_at is not None:
                reason = "customer_opted_out"
            elif stop_intent.unresolved_stop(local_cust) or kipps_evidence.has_pending_live_stop(local_cust):
                reason = "stop_pending_review"
            elif local_cust.opted_in_at is None:
                reason = "no_local_consent"
            else:
                proj = build_customer_projection(local_cust, now=now)
                if proj is None:
                    reason = "no_local_deal"
                else:
                    deal_ref = proj["deal"].reference
                    if proj["stage"] == segment:
                        actionable = True
                        reason = "verified_local_authority"
                    else:
                        reason = f"local_stage_mismatch:{proj['stage']}"

        evaluated.append({
            "contact_id": str(item.get("id") or ""),
            "masked_phone": local_cust.masked_phone if local_cust else (f"***{phone[-4:]}" if len(phone) >= 4 else "***"),
            "deal_ref": deal_ref,
            "crm_tags": item_tags,
            "actionable": actionable,
            "revalidation_reason": reason,
        })

    return {
        "segment": segment,
        "tag": tag,
        "provider_count": len(evaluated),
        "actionable_count": sum(1 for r in evaluated if r["actionable"]),
        "contacts": evaluated,
    }

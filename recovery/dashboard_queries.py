"""Strictly read-only query, stage-classification, and presentation helpers
shared by the Stage 8B.2 commercial workspaces (Overview, Pipeline, Action Inbox,
Deal Workspace, and Catalogue).

Invariants:
- Zero database writes and zero row locks (no select_for_update / FOR SHARE).
- Blocked ISSUED deals are explicitly separated from Closed / Ended deals.
- Payment-pending order metrics include only active CONFIRMED orders with
  payment_status='pending' (never released/cancelled holds).
- Administrative fixture-retirement classification uses strictly specific
  persisted evidence with zero broad staff-origin fallback (Decision 8B.2-3).
- Origin labels use 'Synthetic' and 'Non-synthetic' (Decision 8B.2-4).
"""
from django.db.models import Count, Sum

from .models import (
    Deal, DealStatus, EscalationCase, EscalationReason, HandoffStatus,
    Order, Quote, QuoteLine, QuoteRequirements, RecoveryAttempt,
)
from .services import dispatch

REASON_LABELS = {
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

STAGE_ORDER = ("due", "waiting", "blocked", "active", "escalated", "confirmed", "closed")
STAGE_LABELS = {
    "due": "Due now",
    "waiting": "Waiting idle",
    "blocked": "Blocked",
    "active": "Recovery active",
    "escalated": "Escalated",
    "confirmed": "Confirmed",
    "closed": "Closed / Ended",
}
STAGE_PRIORITY = {
    "escalated": 0,
    "due": 1,
    "active": 2,
    "waiting": 3,
    "blocked": 4,
    "confirmed": 5,
    "closed": 6,
}

ORIGIN_CHOICES = (
    ("all", "All"),
    ("non_synthetic", "Non-synthetic"),
    ("synthetic", "Synthetic"),
)

SORT_CHOICES = (
    ("priority", "Priority (actionable first)"),
    ("activity_desc", "Latest activity"),
    ("value_desc", "Highest original value"),
    ("value_asc", "Lowest original value"),
    ("expiry_asc", "Soonest quote expiry"),
)

_BRIEF_SOURCE_LABELS = {
    "agent_hint": "WhatsApp agent proposal",
    "staff_verified": "Retailer staff entry",
}


def humanize_brief_source(source, status=""):
    base = _BRIEF_SOURCE_LABELS.get(str(source or ""), str(source or "Recorded"))
    if status == "confirmed":
        return f"{base} (customer-confirmed)"
    return base


def classify_deal_stage(deal, eligible, reason):
    """Map every Deal into one mutually exclusive pipeline stage.
    Blocked ISSUED deals (no consent, STOP review, quote expired while still
    ISSUED, concurrent phone recovery, already attempted, missing quote) are
    explicitly kept in 'blocked', never conflated with 'closed'."""
    if deal.status == DealStatus.ISSUED:
        if eligible:
            return "due"
        if reason == "not_idle":
            return "waiting"
        return "blocked"
    if deal.status == DealStatus.RECOVERY_ACTIVE:
        return "active"
    if deal.status == DealStatus.ESCALATED:
        return "escalated"
    if deal.status == DealStatus.CONFIRMED:
        return "confirmed"
    return "closed"


def derive_next_action(deal, *, eligible, reason, due_at=None, latest_req=None,
                       focus_quote=None, order=None, open_case=None):
    """Deterministic plain-language next operational step strictly from
    persisted records."""
    if open_case is not None or deal.status == DealStatus.ESCALATED:
        if open_case is not None:
            return f"Review open case {open_case.reference} ({open_case.get_reason_display()})"
        return "Retailer human review required; automation paused"
    if order is not None:
        if order.status == Order.Status.RELEASED:
            return "Reservation released by retailer; order kept for audit"
        return f"Order {order.reference} confirmed · collect offline payment (not revenue)"
    if deal.status == DealStatus.CONFIRMED:
        return "Order confirmed · collect offline payment"
    if deal.status == DealStatus.OPTED_OUT:
        return "Suppressed — customer opted out"
    if deal.status == DealStatus.DECLINED:
        return "Closed — customer declined this quotation"
    if deal.status == DealStatus.EXPIRED:
        return "Closed — quotation window expired"
    if deal.status == DealStatus.RECOVERY_ACTIVE:
        if focus_quote is not None:
            if focus_quote.status == Quote.Status.PRESENTED:
                return f"Awaiting customer CONFIRM {focus_quote.reference}"
            if focus_quote.status == Quote.Status.PREPARED:
                return f"Offer {focus_quote.reference} prepared; awaiting verified presentation"
        if latest_req is not None:
            if latest_req.status == "confirmed":
                return f"Brief {latest_req.reference} confirmed · ready for quotation offer"
            return f"Awaiting customer CONFIRM {latest_req.reference}"
        return "Recovery active · awaiting customer engagement"
    # DealStatus.ISSUED
    if eligible:
        return "Ready for authorized recovery outreach"
    if reason == "not_idle":
        return "Waiting for idle window to elapse"
    if reason == "no_consent":
        return "Blocked — customer outreach consent not recorded"
    if reason == "stop_pending_review":
        return "Blocked — customer STOP awaiting retailer review"
    if reason == "opted_out":
        return "Blocked — customer opted out account-wide"
    if reason == "quote_expired":
        return "Blocked — original quotation expired"
    if reason == "other_active_recovery":
        return "Blocked — another recovery is active for this phone"
    if reason == "already_attempted":
        return "Blocked — initial outreach already attempted"
    if reason == "no_quote":
        return "Blocked — no original quotation attached"
    return REASON_LABELS.get(reason, deal.get_status_display())


def is_administrative_fixture_retirement(case):
    """Strictly specific persisted predicate for administrative fixture-retirement
    records (Decision 8B.2-3). Never uses a broad source='staff' fallback so
    genuine staff-originated interventions remain in customer intervention queues."""
    summary = (case.summary or "").lower()
    return (
        case.status == EscalationCase.Status.RESOLVED
        and case.source == "staff"
        and case.reason == EscalationReason.OTHER
        and case.handoff_status == HandoffStatus.NOT_REQUESTED
        and not case.handoff_simulated
        and "retired defective" in summary
        and "fixture" in summary
    )


def case_guidance(case, is_admin_fixture=False, source_quote_id=None):
    """Deterministic retailer guidance & relevant Admin action hints by reason."""
    if is_admin_fixture:
        return {
            "summary": "Administrative fixture retirement record — original quotation lines preserved unchanged; no customer action required.",
            "admin_hint": None,
        }
    reason = case.reason
    if reason == EscalationReason.PRICE_CONCESSION:
        discount_url = (
            f"/admin/recovery/linediscount/add/?source_quote={source_quote_id}"
            if source_quote_id else "/admin/recovery/linediscount/add/"
        )
        return {
            "summary": "Review gross margin and, if approved, issue a single-use staff line discount via Admin (automatically issues & presents the replacement quotation and resolves this case).",
            "admin_hint": ("Approve Line Discount", discount_url, "add_linediscount"),
        }
    if reason == EscalationReason.DELIVERY_UNSUPPORTED:
        return {
            "summary": "Verify a retailer-backed delivery address or serviceable PIN zone in Admin before resuming.",
            "admin_hint": ("Verify Delivery Address", "/admin/recovery/deliveryaddress/add/", "add_deliveryaddress"),
        }
    if reason == EscalationReason.CUSTOMER_REQUESTED_HUMAN:
        return {
            "summary": "Follow up directly with the customer as a human specialist, then resolve the case once handled.",
            "admin_hint": None,
        }
    if reason == EscalationReason.UNSUPPORTED_REQUIREMENT:
        return {
            "summary": "Inspect the Deal Workspace rejected configurations and available stock, then reply directly to the customer.",
            "admin_hint": None,
        }
    if reason in (EscalationReason.DISPATCH_FAILED, EscalationReason.DISPATCH_UNCERTAIN, EscalationReason.DELIVERY_FAILED):
        return {
            "summary": "Reconcile provider delivery status before any follow-up; never blindly resend an ambiguous outreach.",
            "admin_hint": None,
        }
    if reason == EscalationReason.COMPLAINT:
        return {
            "summary": "Prioritize human contact to resolve the customer complaint; keep automated outreach paused.",
            "admin_hint": None,
        }
    return {
        "summary": "Inspect the Deal Workspace context, complete retailer follow-up, and resolve the case in Admin when done.",
        "admin_hint": None,
    }


def build_deal_rows(deals, now):
    """Batch-enrich Deal objects using strictly read-only SELECT queries.
    Returns (rows, summary_dict)."""
    deal_ids = [d.pk for d in deals]
    if not deal_ids:
        empty_counts = {k: 0 for k in STAGE_ORDER}
        return [], {
            "due": 0,
            "due_value_paise": 0,
            "stage_counts": empty_counts,
            "total_deals": 0,
        }

    orig_map = {
        q.deal_id: q
        for q in Quote.objects.filter(deal_id__in=deal_ids, kind=Quote.Kind.ORIGINAL)
    }
    orig_quote_ids = [q.pk for q in orig_map.values()]
    orig_lines_map = {}
    if orig_quote_ids:
        for ql in (
            QuoteLine.objects.select_related("product")
            .filter(quote_id__in=orig_quote_ids)
            .order_by("quote_id", "sku_snapshot")
        ):
            orig_lines_map.setdefault(ql.quote_id, []).append(ql)
    latest_rev_map = {}
    for q in (
        Quote.objects.select_related("candidate")
        .filter(deal_id__in=deal_ids, kind=Quote.Kind.REVISED)
        .order_by("deal_id", "-version")
    ):
        latest_rev_map.setdefault(q.deal_id, q)

    attempt_map = {}
    for a in RecoveryAttempt.objects.filter(deal_id__in=deal_ids).order_by("deal_id", "-authorized_at"):
        attempt_map.setdefault(a.deal_id, a)

    req_map = {}
    for req in QuoteRequirements.objects.filter(deal_id__in=deal_ids).order_by("deal_id", "-revision"):
        req_map.setdefault(req.deal_id, req)

    open_case_map = {
        c.deal_id: c
        for c in EscalationCase.objects.filter(deal_id__in=deal_ids, status=EscalationCase.Status.OPEN)
    }

    order_map = {
        o.deal_id: o
        for o in Order.objects.select_related("reservation").filter(deal_id__in=deal_ids)
    }

    quote_refs_by_deal = {}
    for deal_id, ref in Quote.objects.filter(deal_id__in=deal_ids).values_list("deal_id", "reference"):
        quote_refs_by_deal.setdefault(deal_id, []).append(ref)

    rows = []
    stage_counts = {k: 0 for k in STAGE_ORDER}
    due_value_paise = 0

    for deal in deals:
        quote = orig_map.get(deal.pk)
        latest_rev = latest_rev_map.get(deal.pk)
        attempt = attempt_map.get(deal.pk)
        latest_req = req_map.get(deal.pk)
        open_case = open_case_map.get(deal.pk)
        order = order_map.get(deal.pk)

        ok, reason = dispatch.eligibility(deal, now)
        stage = classify_deal_stage(deal, ok, reason)
        stage_counts[stage] += 1
        if ok and quote is not None:
            due_value_paise += quote.total_payable_paise

        if deal.status == DealStatus.ISSUED:
            label = "Waiting until" if reason == "not_idle" else REASON_LABELS.get(reason, reason)
        else:
            label = deal.get_status_display()

        due_at = dispatch.due_at(deal) if reason == "not_idle" else None
        latest_savings = (
            quote.total_payable_paise - latest_rev.total_payable_paise
            if (quote is not None and latest_rev is not None)
            else None
        )
        next_action = derive_next_action(
            deal, eligible=ok, reason=reason, due_at=due_at,
            latest_req=latest_req, focus_quote=latest_rev, order=order, open_case=open_case,
        )

        # Compact requirements tags for Pipeline rows
        req_pills = []
        if latest_req is not None:
            rdata = latest_req.data or {}
            if rdata.get("budget_paise"):
                req_pills.append(f"Budget ₹{int(rdata['budget_paise']) // 100:,}")
            if rdata.get("min_ram_gb"):
                req_pills.append(f"{rdata['min_ram_gb']} GB RAM")
            if rdata.get("min_storage_gb"):
                req_pills.append(f"{rdata['min_storage_gb']} GB SSD")
            if rdata.get("destination_pin"):
                req_pills.append(f"PIN {rdata['destination_pin']}")

        is_stalled = (deal.status == DealStatus.ISSUED and quote is not None and order is None)
        quote_valid_now = bool(quote is not None and quote.is_valid_at(now))
        orig_lines = orig_lines_map.get(quote.pk, []) if quote is not None else []
        if ok:
            eligibility_explanation = "Eligible now — idle threshold elapsed, quotation valid, customer consented."
        elif reason == "not_idle":
            eligibility_explanation = "Recently issued — waiting for idle threshold before automated recovery."
        elif reason == "no_consent":
            eligibility_explanation = "Not eligible — no recorded customer outreach consent."
        elif reason == "opted_out":
            eligibility_explanation = "Blocked — customer opted out account-wide."
        elif reason == "stop_pending_review":
            eligibility_explanation = "Blocked — customer STOP awaiting retailer review."
        elif reason == "quote_expired":
            eligibility_explanation = "Not eligible — original 72-hour quotation validity has expired."
        elif reason == "other_active_recovery":
            eligibility_explanation = "Deferred — another recovery is already active for this phone."
        elif reason == "already_attempted":
            eligibility_explanation = "Initial outreach already attempted for this quotation."
        else:
            eligibility_explanation = REASON_LABELS.get(reason, deal.get_status_display())

        rows.append({
            "deal": deal,
            "quote": quote,
            "original_lines": orig_lines,
            "quote_valid_now": quote_valid_now,
            "is_stalled": is_stalled,
            "eligibility_explanation": eligibility_explanation,
            "latest_revised": latest_rev,
            "latest_savings_paise": latest_savings,
            "attempt": attempt,
            "latest_req": latest_req,
            "req_pills": req_pills,
            "open_case": open_case,
            "order": order,
            "label": label,
            "eligible": ok,
            "reason": reason,
            "stage": stage,
            "stage_label": STAGE_LABELS[stage],
            "priority_rank": STAGE_PRIORITY[stage],
            "due_at": due_at,
            "next_action": next_action,
            "quote_refs": quote_refs_by_deal.get(deal.pk, []),
        })

    return rows, {
        "due": stage_counts["due"],
        "due_value_paise": due_value_paise,
        "stage_counts": stage_counts,
        "total_deals": len(deals),
    }


def payment_pending_order_summary():
    """Active confirmed orders awaiting offline payment (strictly excludes
    released/cancelled reservations)."""
    agg = Order.objects.filter(
        status=Order.Status.CONFIRMED,
        payment_status=Order.Payment.PENDING,
    ).aggregate(total=Sum("total_payable_paise"), count=Count("id"))
    released_count = Order.objects.filter(status=Order.Status.RELEASED).count()
    return {
        "pending_count": agg["count"] or 0,
        "pending_payable_paise": agg["total"] or 0,
        "released_count": released_count,
    }


def sidebar_counts():
    """Lightweight read-only queue counts for sidebar badges."""
    return {
        "open_cases": EscalationCase.objects.filter(status=EscalationCase.Status.OPEN).count(),
        "active_recoveries": Deal.objects.filter(status=DealStatus.RECOVERY_ACTIVE).count(),
    }

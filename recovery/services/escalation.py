"""Human escalation (M2).

Creating a case and stopping automation for the deal is one transaction
(customer -> deal -> attempt -> case locks). Native provider handoff is
requested afterwards, outside the transaction, and tracked separately:
backend suppression is the case plus the escalated deal status, never the
provider's answer. A simulated handoff is recorded as "simulated" and can
never be "confirmed" (database CHECK).
"""
import uuid

from django.db import transaction
from django.utils import timezone

from ..models import (
    AttemptState, Customer, Deal, DealStatus, EscalationCase, EscalationReason, HandoffStatus, Quote, RecoveryAttempt,
)
from ..providers import HandoffResult, get_transport
from ._hooks import checkpoint
from .events import record_event


class EscalationRefused(Exception):
    pass


def quote_context(deal):
    """Public quotation context for the retailer case (no costs)."""
    quote = Quote.objects.filter(deal=deal, kind=Quote.Kind.ORIGINAL).first()
    if quote is None:
        return {}
    return {
        "reference": quote.reference,
        "issued_at": quote.issued_at.isoformat(),
        "expires_at": quote.expires_at.isoformat(),
        "total_payable_paise": quote.total_payable_paise,
        "lines": [{"sku": l.sku_snapshot, "name": l.name_snapshot, "quantity": l.quantity,
                   "line_payable_paise": l.line_payable_paise} for l in quote.lines.order_by("sku_snapshot")],
    }


def open_case_locked(customer, deal, *, reason, summary, constraints, source, now, correlation_id="",
                     is_simulated=False, request_handoff=False):
    """Caller holds the customer and deal locks. Reuses the open case for the
    deal if one exists (same active exception). With ``request_handoff`` a
    new case is marked handoff-pending in the same transaction; the caller
    then calls ``finish_handoff`` after COMMIT (no provider call inside a
    transaction)."""
    existing = EscalationCase.objects.select_for_update().filter(deal=deal, status=EscalationCase.Status.OPEN).first()
    if existing is not None:
        record_event("escalation.repeat", deal=deal, customer=customer, source=source, now=now,
                     correlation_id=correlation_id, is_simulated=is_simulated, detail={"case": existing.reference})
        return existing, False
    case = EscalationCase.objects.create(
        reference="CASE-%s" % uuid.uuid4().hex[:10].upper(), deal=deal, customer=customer, reason=reason,
        summary=summary[:1000], constraints=constraints or {}, quote_context=quote_context(deal), source=source,
        created_at=now, updated_at=now,
    )
    if deal.status in (DealStatus.ISSUED, DealStatus.RECOVERY_ACTIVE):
        deal.status = DealStatus.ESCALATED
        deal.save(update_fields=["status"])
    RecoveryAttempt.objects.filter(deal=deal, state=AttemptState.AUTHORIZED).update(
        state=AttemptState.CANCELLED, detail="escalated", outcome_at=now)
    record_event("escalation.created", deal=deal, customer=customer, source=source, now=now,
                 correlation_id=correlation_id, is_simulated=is_simulated,
                 detail={"case": case.reference, "reason": reason})
    if request_handoff:
        case.handoff_status = HandoffStatus.PENDING
        case.save(update_fields=["handoff_status"])
    return case, True


def finish_handoff(case_id, transport=None, now=None):
    """After COMMIT: request the native handoff for a handoff-pending case and
    record the result separately (pending/simulated/failed/uncertain)."""
    now = now or timezone.now()
    case = EscalationCase.objects.get(pk=case_id)
    if case.handoff_status != HandoffStatus.PENDING:
        return case
    transport = transport or get_transport()
    try:
        result = transport.request_handoff(case)  # outside the transaction
    except Exception as exc:  # noqa: BLE001
        result = HandoffResult("failed", detail="transport error: %s" % exc.__class__.__name__)
    return record_handoff_result(case.pk, result, simulated=transport.is_simulated, now=now)


def escalate(deal_id, *, reason, summary="", constraints=None, source, transport=None, request_handoff=True,
             now=None, correlation_id="", is_simulated=False):
    now = now or timezone.now()
    if reason not in EscalationReason.values:
        raise EscalationRefused("unknown reason %r" % (reason,))
    with transaction.atomic():
        customer_id = Deal.objects.values_list("customer_id", flat=True).get(pk=deal_id)
        customer = Customer.objects.select_for_update().get(pk=customer_id)
        deal = Deal.objects.select_for_update().get(pk=deal_id)
        checkpoint("escalate.deal_locked")
        case, created = open_case_locked(customer, deal, reason=reason, summary=summary, constraints=constraints,
                                         source=source, now=now, correlation_id=correlation_id,
                                         is_simulated=is_simulated)
        if created and request_handoff:
            case.handoff_status = HandoffStatus.PENDING
            case.save(update_fields=["handoff_status"])
    if created and request_handoff:
        transport = transport or get_transport()
        try:
            result = transport.request_handoff(case)  # outside the transaction
        except Exception as exc:  # noqa: BLE001
            result = HandoffResult("failed", detail="transport error: %s" % exc.__class__.__name__)
        record_handoff_result(case.pk, result, simulated=transport.is_simulated, now=now)
        case.refresh_from_db()
    return case, created


def record_handoff_result(case_id, result, *, simulated, now=None):
    now = now or timezone.now()
    status = result.status if result.status in HandoffStatus.values else HandoffStatus.UNCERTAIN
    if simulated and status == HandoffStatus.CONFIRMED:
        status = HandoffStatus.SIMULATED  # simulation never verifies a native pause
    with transaction.atomic():
        # Same lock order as every other service (customer -> deal -> case).
        # Locking the case first deadlocked against a concurrent escalation
        # (found by test_duplicate_concurrent_escalations_create_one_case).
        deal_id, customer_id = EscalationCase.objects.values_list("deal_id", "customer_id").get(pk=case_id)
        Customer.objects.select_for_update().get(pk=customer_id)
        Deal.objects.select_for_update().get(pk=deal_id)
        case = EscalationCase.objects.select_for_update().get(pk=case_id)
        checkpoint("handoff.locked")
        case.handoff_status = status
        case.handoff_simulated = simulated
        case.handoff_evidence_ref = "" if simulated else result.evidence_ref[:200]
        case.handoff_detail = result.detail[:200]
        case.updated_at = now
        case.save()
        record_event("escalation.handoff_%s" % status, deal=case.deal, customer=case.customer, source="provider",
                     now=now, is_simulated=simulated, detail={"case": case.reference})
    return case


def resolve_case(case_id, *, actor, now=None):
    """Mark an open case resolved (the retailer handled the exception).

    Lock order is the shared one (customer -> deal -> case), the same as
    escalate and record_handoff_result, so concurrent services cannot
    deadlock with it. An already resolved case is returned unchanged and is
    not audited again."""
    now = now or timezone.now()
    with transaction.atomic():
        deal_id, customer_id = EscalationCase.objects.values_list("deal_id", "customer_id").get(pk=case_id)
        Customer.objects.select_for_update().get(pk=customer_id)
        Deal.objects.select_for_update().get(pk=deal_id)
        case = EscalationCase.objects.select_for_update().get(pk=case_id)
        checkpoint("resolve.locked")
        if case.status != EscalationCase.Status.OPEN:
            return case
        case.status, case.resolved_at, case.updated_at = EscalationCase.Status.RESOLVED, now, now
        case.save(update_fields=["status", "resolved_at", "updated_at"])
        record_event("escalation.resolved", deal=case.deal, customer=case.customer, source="staff", now=now,
                     detail={"case": case.reference, "by": actor})
    return case

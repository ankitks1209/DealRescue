"""Atomic order confirmation and inventory reservation (M4; integrity cycle;
release closure §3).

One PostgreSQL transaction, in the shared lock order
    [QualificationRun] -> Customer -> Deal -> Quote -> inbound event -> Order ->
    configuration / policy / zone / address / discounts (FOR SHARE) ->
    Product (SKU, FOR UPDATE) -> Inventory (SKU, FOR UPDATE) -> EscalationCase
verifies the customer's authorization, then revalidates the exact accepted
commercial terms with ``terms.hard_terms_problem`` (the same check used
before presentation), and writes the order, its lines, the reservation, the
holds, the deal status, the acceptance evidence and the audit events
together. The decision time is read again after the last lock wait. A
refusal rolls the order effects back (savepoint); when it needs the
retailer, its case is opened in the same outer transaction. No provider
network call happens inside the transaction.

Authorization (simulated identity boundary only; M1-K): a customer-authored
inbound message of the deal's own conversation whose whole text is
``CONFIRM <offer reference>``, stored after the offer's affirmative
presentation (message id above the presentation watermark, timestamp after
the presentation and not after the decision), naming the deal's latest
version, presented and unexpired, bound to the current confirmed brief,
and not followed by a customer decline or STOP. Each event authorizes at
most one order; an exact replay returns the historical order with no
mutation.
"""
import uuid
from datetime import timedelta

from django.conf import settings
from django.db import transaction

from ..models import (
    AttemptState, DealStatus, Order, OrderLine, ProviderInboundMessage, Quote, RecoveryAttempt, Reservation,
    ReservationLine, SimulatedInboundMessage,
)
from . import inventory, pricing, qualification, terms
from ._hooks import checkpoint
from .errors import ApiRefused
from .events import record_event
from .presentation import verified_presentation
from .quoting import confirm_text_ok, deal_problem, decision_time, lock_deal
from .stop_intent import DECLINE, OPT_OUT, classify


def confirmation_text_ok(text, quote):
    return confirm_text_ok(text, quote.reference)


def order_data(order):
    return {"order_ref": order.reference, "status": order.status, "payment_status": order.payment_status,
            "total_payable_paise": order.total_payable_paise, "offer_ref": order.quote.reference,
            "confirmed_at": order.confirmed_at.isoformat(), "review_due_at": order.review_due_at.isoformat(),
            "reservation": [{"sku": l.product.sku, "quantity": l.quantity}
                            for l in order.reservation.lines.select_related("product").order_by("product__sku")]
            if hasattr(order, "reservation") else []}


def _acceptance_problem(quote, event, now):
    if isinstance(event, ProviderInboundMessage):
        if quote.presented_at is None or quote.live_presented_message is None or quote.presentation_watermark is None \
                or not confirmation_text_ok(event.text, quote) \
                or event.provider_record_id <= quote.presentation_watermark \
                or event.received_at <= quote.presented_at or event.received_at > now \
                or not verified_presentation(quote, quote.live_presented_message):
            return ApiRefused(409, "ACCEPTANCE_UNVERIFIED", {"offer_ref": quote.reference})
        return None
    if quote.presented_at is None or quote.presented_message is None or quote.presentation_watermark is None \
            or not confirmation_text_ok(event.text, quote) or event.pk <= quote.presentation_watermark \
            or event.received_at <= quote.presented_at or event.received_at > now \
            or not verified_presentation(quote, quote.presented_message):
        return ApiRefused(409, "ACCEPTANCE_UNVERIFIED", {"offer_ref": quote.reference})
    return None


def _withdrawal_problem(event):
    """A customer decline or STOP received after the acceptance message (intake
    order, serialized under the customer lock) withdraws it."""
    if isinstance(event, ProviderInboundMessage):
        later = ProviderInboundMessage.objects.filter(
            conversation_id=event.conversation_id, provider_record_id__gt=event.provider_record_id
        )
    else:
        later = SimulatedInboundMessage.objects.filter(conversation_id=event.conversation_id, pk__gt=event.pk,
                                                       author=SimulatedInboundMessage.Author.CUSTOMER)
    if any(classify(m.text) in (DECLINE, OPT_OUT) for m in later):
        return ApiRefused(409, "ACCEPTANCE_WITHDRAWN", {"reason": "the customer declined after accepting"})
    return None


def _freshness_problem(deal, quote, now):
    latest = deal.quotes.order_by("-version").first()
    if quote.status != Quote.Status.PRESENTED or latest.pk != quote.pk:
        return ApiRefused(409, "OFFER_EXPIRED_OR_SUPERSEDED", {"offer_ref": quote.reference})
    return None  # expiry is decided once, after the last lock wait (_revalidate_and_commit)


def confirm_order(deal_id, *, offer_ref, customer_event_ref=None, now=None, live=False, live_event_id=None):
    """Returns (code, data): CONFIRMED (new order) or ALREADY_CONFIRMED
    (authorized replay). Raises ApiRefused otherwise."""
    refusal, result, case = None, None, None
    with transaction.atomic():
        # Lock QualificationRun first (shared lock order) when live=True
        pre_live_refusal = qualification.live_problem(deal_id, decision_time(now)) if live else None
        customer, deal = lock_deal(deal_id)
        checkpoint("confirm.customer_locked")
        decided = decision_time(now)
        quote = Quote.objects.select_for_update(of=("self",)).select_related(
            "presented_message__conversation", "live_presented_message__conversation"
        ).filter(deal=deal, reference=offer_ref).first()
        if live and live_event_id is not None:
            event = ProviderInboundMessage.objects.select_for_update(of=("self",)).select_related(
                "conversation"
            ).filter(pk=live_event_id, conversation__deal=deal).first()
        else:
            event = SimulatedInboundMessage.objects.select_for_update(of=("self",)).select_related(
                "conversation"
            ).filter(
                reference=customer_event_ref, conversation__deal=deal,
                author=SimulatedInboundMessage.Author.CUSTOMER,
            ).first()
        order = Order.objects.select_for_update(of=("self",)).select_related(
            "quote", "acceptance_event", "live_acceptance_event"
        ).filter(deal=deal).first()
        is_live_event = isinstance(event, ProviderInboundMessage)
        live_refusal = (
            qualification.live_problem(deal_id, decided, quote=quote, live_event=event if is_live_event else None)
            if live else None
        )
        if pre_live_refusal is not None and live_refusal is not None and not is_live_event:
            live_refusal = pre_live_refusal
        if quote is None or event is None:
            refusal = ApiRefused(403, "FORBIDDEN")
        elif order is not None and order.quote_id == quote.pk and (
            (is_live_event and order.live_acceptance_event_id == event.pk)
            or (not is_live_event and order.acceptance_event_id == event.pk)
        ):
            result = ("ALREADY_CONFIRMED", order_data(order))  # exact replay: read-only
        elif live_refusal is not None:
            refusal = live_refusal
        else:
            refusal = _acceptance_problem(quote, event, decided)
            if refusal is None and order is not None:
                if order.quote_id == quote.pk:  # same offer confirmed again by a new message: nothing to do
                    result = ("ALREADY_CONFIRMED", order_data(order))
                else:
                    refusal = ApiRefused(409, "ACCEPTANCE_CONFLICT", {"order_ref": order.reference})
            elif refusal is None:
                withdrawn = _withdrawal_problem(event)
                guard = deal_problem(customer, deal, decided)  # also applies a pending STOP or decline
                if guard is not None and withdrawn is not None and guard.data.get("reason") == "customer_declined":
                    refusal = withdrawn
                else:
                    refusal = guard or withdrawn or _freshness_problem(deal, quote, decided)
                if refusal is None:
                    try:
                        with transaction.atomic():  # savepoint: a refusal leaves no partial effect
                            order = _revalidate_and_commit(customer, deal, quote, event, now)
                        result = ("CONFIRMED", order_data(order))
                    except ApiRefused as exc:
                        refusal = exc
        if refusal is not None and refusal.escalate:
            from . import escalation

            reason, summary = refusal.escalate
            deal.refresh_from_db()
            case, _created = escalation.open_case_locked(customer, deal, reason=reason, summary=summary,
                                                         constraints={}, source="agent_function", now=decided,
                                                         is_simulated=not live, request_handoff=True)
            refusal.data = dict(refusal.data, case_reference=case.reference, escalated=True)
    if case is not None:
        from . import escalation

        escalation.finish_handoff(case.pk)
    if refusal is not None:
        raise refusal
    return result


ACCEPTANCE_EVIDENCE_VERSION = 2  # 2 adds the private ``decision`` block (costs, policy, margins, configuration)


def _decision_evidence(quote, lines, products, cfg, policy, zone):
    """Private, staff-only values the acceptance decision used, taken from the
    rows locked for it, so the decision can be reconstructed after later
    catalogue, cost, policy or delivery changes. Never customer-facing."""
    floor = policy.min_gross_margin_bps
    merch_net = sum(l.line_net_paise for l in lines)
    merch_cost = sum(l.quantity * products[l.product_id].net_unit_cost_paise for l in lines)
    delivery = quote.fulfilment == "delivery"
    delivery_cost = zone.net_cost_paise if delivery and zone is not None else 0
    combined_net, combined_cost = merch_net + quote.delivery_net_paise, merch_cost + delivery_cost
    return {
        "lines": [{"sku": l.sku_snapshot, "quantity": l.quantity, "line_net_paise": l.line_net_paise,
                   "tax_bps": l.tax_bps, "unit_net_cost_paise": products[l.product_id].net_unit_cost_paise}
                  for l in lines],
        "delivery_net_paise": quote.delivery_net_paise if delivery else 0, "delivery_net_cost_paise": delivery_cost,
        "policy_floor_bps": floor, "policy_revision": policy.revision,
        "merchandise": {"net_paise": merch_net, "cost_paise": merch_cost,
                        "passes": pricing.margin_passes(merch_net, merch_cost, floor)},
        "combined": None if not delivery else {
            "net_paise": combined_net, "cost_paise": combined_cost,
            "passes": pricing.margin_passes(combined_net, combined_cost, floor)},
        "configuration": {"id": cfg.pk, "canonical_key": cfg.canonical_key,
                          "evidence_revision": cfg.evidence_revision,
                          "fingerprint": cfg.verified_component_fingerprint},
        "destination_pin": quote.destination_pin,
    }


def _revalidate_and_commit(customer, deal, quote, event, now_arg):
    lines = terms.lines_of(quote)
    cfg, policy, zone = terms.lock_terms(quote, lines)                    # deciding rows, FOR SHARE
    products, stock = inventory.lock_stock([l.product_id for l in lines])  # Product -> Inventory, SKU order
    now = decision_time(now_arg)  # after the last lock wait: this is the decision time
    if not quote.is_valid_at(now):
        raise ApiRefused(409, "OFFER_EXPIRED_OR_SUPERSEDED", {"offer_ref": quote.reference},
                         escalate=("other", "customer accepted the expired offer %s" % quote.reference))
    problem = terms.hard_terms_problem(deal, quote, lines, products, cfg, policy, zone, stock=stock)
    if problem is not None:
        raise problem
    brief = terms.latest_confirmed(deal)
    is_live = isinstance(event, ProviderInboundMessage)
    event_ref = event.provider_message_id if is_live else event.reference
    presented_msg = quote.live_presented_message if is_live else quote.presented_message
    evidence = {
        "event_reference": event_ref, "event_id": event.pk, "event_text": event.text,
        "event_received_at": event.received_at.isoformat(),
        "presented_message": presented_msg.provider_message_id,
        "presentation_attempt_key": str(quote.presentation_key or ""),
        "presented_at": quote.presented_at.isoformat(), "presentation_watermark": quote.presentation_watermark,
        "quote_reference": quote.reference, "quote_version": quote.version, "quote_kind": quote.kind,
        "terms_fingerprint": terms.quote_fingerprint(quote, lines),
        "requirements_revision": brief.revision if brief else None,
        "requirements_brief": brief.reference if brief else None,
        "decided_at": now.isoformat(),
        "configuration": cfg.pk, "configuration_evidence_revision": cfg.evidence_revision,
        "configuration_evidence_reference": cfg.evidence_reference,
        "policy_revision": policy.revision, "policy_min_margin_bps": policy.min_gross_margin_bps,
        "line_tax_bps": {l.sku_snapshot: l.tax_bps for l in lines},
        "delivery": None if zone is None else {"pin": zone.pin_code, "zone_revision": zone.revision,
                                               "terms": zone.lead_time_terms, "tax_bps": zone.tax_bps,
                                               "address": quote.delivery_address_id},
        "simulated": not is_live,
        "decision": _decision_evidence(quote, lines, products, cfg, policy, zone),
    }
    if is_live:
        evidence["provider_record_id"] = event.provider_record_id
        evidence["provider_account"] = event.provider_account
    delivery_payable = quote.delivery_net_paise + quote.delivery_tax_paise
    order = Order.objects.create(
        reference="ORD-%s" % uuid.uuid4().hex[:10].upper(), deal=deal, customer=customer, quote=quote,
        acceptance_event=None if is_live else event,
        live_acceptance_event=event if is_live else None,
        total_payable_paise=quote.total_payable_paise, delivery_payable_paise=delivery_payable,
        fulfilment=quote.fulfilment or "pickup", destination_pin=quote.destination_pin, confirmed_at=now,
        review_due_at=now + timedelta(seconds=settings.RECOVERY["RESERVATION_REVIEW_SECONDS"]),
        is_simulated=not is_live,
        acceptance_evidence=evidence, evidence_version=ACCEPTANCE_EVIDENCE_VERSION)
    if is_live:
        event.consumed_action, event.consumed_at = "order_confirm", now
        event.save(update_fields=["consumed_action", "consumed_at"])
    reservation = Reservation.objects.create(order=order, created_at=now)
    for line in lines:
        OrderLine.objects.create(
            order=order, product=line.product, sku_snapshot=line.sku_snapshot, name_snapshot=line.name_snapshot,
            quantity=line.quantity, unit_net_price_paise=line.unit_net_price_paise, tax_bps=line.tax_bps,
            line_net_paise=line.line_net_paise, line_tax_paise=line.line_tax_paise,
            discount_net_paise=line.discount_net_paise)
        ReservationLine.objects.create(reservation=reservation, product=line.product, quantity=line.quantity)
        inv = stock[line.product_id]
        inv.reserved += line.quantity
        inv.save(update_fields=["reserved"])
    checkpoint("order.stock_reserved")
    quote.status = Quote.Status.ACCEPTED
    quote.save(update_fields=["status"])
    deal.status, deal.closed_at = DealStatus.CONFIRMED, now
    deal.save(update_fields=["status", "closed_at"])
    RecoveryAttempt.objects.filter(deal=deal, state=AttemptState.AUTHORIZED).update(
        state=AttemptState.CANCELLED, detail="order_confirmed", outcome_at=now)
    record_event("order.confirmed", deal=deal, customer=customer, source="agent_function", now=now,
                 is_simulated=not is_live,
                 detail={"order": order.reference, "quote": quote.reference, "event": event_ref,
                         "total_payable_paise": order.total_payable_paise, "payment_status": "pending"})
    record_event("inventory.reserved", deal=deal, customer=customer, source="agent_function", now=now,
                 is_simulated=not is_live, detail={"order": order.reference,
                                                   "lines": [{"sku": l.sku_snapshot, "quantity": l.quantity} for l in lines]})
    return order

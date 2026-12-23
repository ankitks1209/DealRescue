"""Retailer-approved exact line discounts (P4.2; release closure §4e).

Only staff approve them (Admin); no Kipps function can. An approval names
the exact source quotation version, one of its lines and the exact net
amount, and in the same transaction issues the one replacement version it
authorizes: the source's exact SKU/quantity set and fulfilment terms, with
that line reduced by the amount (tax recomputed on the discounted net,
half up). The approval stores those replacement terms (canonical key,
fulfilment, PIN and the resulting total payable). It never applies to any
other offer: the search always prices at list. The replacement is
presented and accepted like any version (shared checks in services.terms),
and confirmation refuses it once the approval is revoked or no longer
matches. One active approval per deal and SKU (no stacking, DB unique);
both margin tests must still pass on the discounted terms.

Lock order: Customer -> Deal -> Quote -> LineDiscount.
"""
from django.db import transaction
from django.utils import timezone

from ..models import (
    CompatibilityConfiguration, Deal, DealStatus, EscalationCase, EscalationReason, LineDiscount,
    ProviderInboundMessage, Quote, SimulatedInboundMessage,
)
from . import pricing, terms
from .deals import line_tax
from .errors import ApiRefused
from .events import record_event


class DiscountRefused(Exception):
    pass


def _has_consumed_decline(deal):
    from . import stop_intent

    return (
        SimulatedInboundMessage.objects.filter(
            conversation__deal=deal, consumed_action=stop_intent.DECLINE
        ).exists()
        or ProviderInboundMessage.objects.filter(
            conversation__deal=deal, consumed_action=stop_intent.DECLINE
        ).exists()
    )


def approve(*, source_quote_id, sku, amount_net_paise, approved_by, reason, now=None):
    """Returns (discount, replacement quote).

    Honored customer STOP / decline evidence commits durably even when discount
    approval is refused (never rolled back by DiscountRefused)."""
    from . import kipps_evidence, stop_intent
    from .quoting import _issue, commercial_problem, deal_problem, lock_deal

    now = now or timezone.now()
    approved_by, reason = (approved_by or "").strip(), (reason or "").strip()
    if not approved_by or not reason:
        raise DiscountRefused("an approval needs the staff member and a reason")
    if type(amount_net_paise) is not int or amount_net_paise <= 0:
        raise DiscountRefused("the discount must be a positive exact amount in paise")
    authority_refusal = None
    discount = quote = None
    with transaction.atomic():
        deal_id = Quote.objects.values_list("deal_id", flat=True).get(pk=source_quote_id)
        customer, deal = lock_deal(deal_id)
        source = Quote.objects.select_for_update().get(pk=source_quote_id)
        problem = deal_problem(customer, deal, now)
        resuming_price_concession = False
        if problem is not None:
            if problem.code == "ESCALATED" and deal.status == DealStatus.ESCALATED:
                # Staff may resume an escalated deal via an approved line discount ONLY when
                # the customer has not declined (pending or previously consumed), no other
                # recovery is active for this customer, and every open escalation case on
                # this deal is a price-concession request.
                declined_now = (
                    stop_intent.honor_pending_declines(customer, deal, now)
                    or kipps_evidence.honor_pending_live_declines(customer, deal, now)
                )
                if declined_now or _has_consumed_decline(deal):
                    authority_refusal = DiscountRefused("deal %s: DEAL_DECLINED" % deal.reference)
                elif Deal.objects.filter(
                    customer=customer, status=DealStatus.RECOVERY_ACTIVE
                ).exclude(pk=deal.pk).exists():
                    authority_refusal = DiscountRefused("deal %s: OTHER_ACTIVE_RECOVERY" % deal.reference)
                else:
                    open_reasons = list(
                        EscalationCase.objects.filter(
                            deal=deal, status=EscalationCase.Status.OPEN
                        ).values_list("reason", flat=True)
                    )
                    if not open_reasons or any(r != EscalationReason.PRICE_CONCESSION for r in open_reasons):
                        authority_refusal = DiscountRefused("deal %s: ESCALATED" % deal.reference)
                    else:
                        resuming_price_concession = True
            else:
                authority_refusal = DiscountRefused("deal %s: %s" % (deal.reference, problem.code))
        if authority_refusal is None and _has_consumed_decline(deal):
            authority_refusal = DiscountRefused("deal %s: DEAL_DECLINED" % deal.reference)

        if authority_refusal is None:
            comm_problem = commercial_problem(deal, now)
            if comm_problem is not None:
                raise DiscountRefused("deal %s: %s" % (deal.reference, comm_problem.code))
            latest = deal.quotes.order_by("-version").first()
            live = source.status in (Quote.Status.ISSUED, Quote.Status.PRESENTED) if source.kind == Quote.Kind.ORIGINAL \
                else source.status in (Quote.Status.PREPARED, Quote.Status.PRESENTED)
            if latest.pk != source.pk or not live or not source.is_valid_at(now):
                raise DiscountRefused("%s is not the deal's current, valid version" % source.reference)
            lines = terms.lines_of(source)
            if source.replaces_id is not None or any(l.discount_id is not None or l.discount_net_paise for l in lines):
                raise DiscountRefused("cannot chain a discount onto an already-discounted replacement (D-04/D-10)")
            line = next((l for l in lines if l.sku_snapshot == sku), None)
            if line is None:
                raise DiscountRefused("%s has no line %s" % (source.reference, sku))
            if amount_net_paise >= line.line_net_paise:
                raise DiscountRefused("the discount must be smaller than the line's net amount")
            cfg, policy, zone = terms.lock_terms(source, lines)  # canonical lock order before LineDiscount
            if LineDiscount.objects.select_for_update().filter(deal=deal, product=line.product, status="active").exists():
                raise DiscountRefused("an active discount already exists for %s on %s (no stacking)" % (sku, deal.reference))
            new_lines = []
            for l in lines:
                off = amount_net_paise if l.pk == line.pk else 0
                net = l.line_net_paise - off
                tax = line_tax(net, l.tax_bps)
                new_lines.append({"product": l.product, "quantity": l.quantity, "unit_net": l.unit_net_price_paise,
                                  "tax_bps": l.tax_bps, "net": net, "tax": tax, "payable": net + tax,
                                  "discount_net": off, "discount": None,
                                  "cost": l.quantity * l.product.net_unit_cost_paise})
            fulfilment = source.fulfilment or "pickup"
            service = None
            if fulfilment == "delivery":
                service = {"net": source.delivery_net_paise, "tax_bps": source.delivery_tax_bps,
                           "tax": source.delivery_tax_paise, "payable": source.delivery_net_paise + source.delivery_tax_paise,
                           "cost": zone.net_cost_paise if zone is not None else source.delivery_net_cost_paise,
                           "terms": source.delivery_terms}
            merch_net = sum(l["net"] for l in new_lines)
            merch_cost = sum(l["cost"] for l in new_lines)
            if policy is None or not pricing.margin_passes(merch_net, merch_cost, policy.min_gross_margin_bps) or (
                    service and not pricing.margin_passes(merch_net + service["net"], merch_cost + service["cost"],
                                                          policy.min_gross_margin_bps)):
                raise DiscountRefused("the discounted terms fail the margin policy (discounts never override it)")
            replacement_total = sum(l["payable"] for l in new_lines) + (service["payable"] if service else 0)
            terms_key = CompatibilityConfiguration.build_canonical_key([(l.sku_snapshot, l.quantity) for l in lines])
            discount = LineDiscount.objects.create(
                deal=deal, product=line.product, amount_net_paise=amount_net_paise, reason=reason[:200],
                approved_by=approved_by[:120], approved_at=now, source_quote=source, source_line=line, terms_key=terms_key,
                fulfilment=fulfilment, destination_pin=source.destination_pin,
                replacement_total_paise=replacement_total)
            for l in new_lines:
                if l["product"].pk == line.product_id:
                    l["discount"] = discount
            req = source.requirements if source.requirements_id is not None else terms.latest_confirmed(deal)
            quote = _issue(customer, deal, req, new_lines, service, source.delivery_address,
                           fulfilment, source.destination_pin, now, replaces=source)
            rep_lines = terms.lines_of(quote)
            products = {l.product_id: l.product for l in rep_lines}
            hard_problem = terms.hard_terms_problem(deal, quote, rep_lines, products, cfg, policy, zone, stock=None)
            if hard_problem is not None:
                raise DiscountRefused("replacement terms failed commercial validation (%s)" % hard_problem.code)
            if resuming_price_concession:
                for open_case in EscalationCase.objects.select_for_update().filter(
                    deal=deal, status=EscalationCase.Status.OPEN, reason=EscalationReason.PRICE_CONCESSION
                ).order_by("id"):
                    open_case.status = EscalationCase.Status.RESOLVED
                    open_case.resolved_at = now
                    open_case.updated_at = now
                    open_case.save(update_fields=["status", "resolved_at", "updated_at"])
                    record_event("escalation.resolved", deal=deal, customer=customer, source="staff", now=now,
                                 detail={"case": open_case.reference, "by": approved_by[:120],
                                         "note": "resolved via approved line discount %s" % quote.reference})
                deal.status = DealStatus.RECOVERY_ACTIVE
                deal.last_activity_at = now
                deal.save(update_fields=["status", "last_activity_at"])
                record_event("deal.resumed_for_discount", deal=deal, customer=customer, source="staff", now=now,
                             detail={"by": approved_by[:120], "replacement": quote.reference})
            record_event("discount.approved", deal=deal, customer=customer, source="staff", now=now,
                         detail={"sku": sku, "amount_net_paise": amount_net_paise, "by": approved_by[:120],
                                 "source_quote": source.reference, "replacement": quote.reference,
                                 "replacement_total_paise": replacement_total})
    if authority_refusal is not None:
        raise authority_refusal  # after COMMIT so honored STOP/decline stays durable
    return discount, quote


def revoke(discount_id, *, actor, now=None):
    from .quoting import lock_deal

    now = now or timezone.now()
    with transaction.atomic():
        deal_id = LineDiscount.objects.values_list("deal_id", flat=True).get(pk=discount_id)
        customer, deal = lock_deal(deal_id)
        discount = LineDiscount.objects.select_for_update().get(pk=discount_id)
        if discount.status == LineDiscount.Status.REVOKED:
            return discount
        discount.status, discount.revoked_at = LineDiscount.Status.REVOKED, now
        discount.save(update_fields=["status", "revoked_at"])
        record_event("discount.revoked", deal=deal, customer=customer, source="staff", now=now,
                     detail={"discount": discount.pk, "by": actor})
    return discount

"""Presenting a quotation's exact terms, and requirement briefs (M3;
integrity cycle; release closure §2, §3a, §3b, §5a).

A version is "presented" only on *affirmative* outbound evidence: the
transport record carries its exact rendered terms in the deal's customer
conversation and reports it **delivered**. Accepted-but-pending delivery is
not presentation; failed delivery opens a retailer case. When the
presentation is recorded, the highest inbound message id of the deal's
conversation is stored as its watermark (under the customer lock that
intake also takes); an acceptance must be a later message, so its order
relative to the presentation is always established.

Before the send every version (original, revised, discounted replacement;
first attempt or retry) passes ``terms.presentation_problem`` and the deal
guard; a refusal that needs the retailer opens its case in the same
transaction.

Bounded protocol, shared with the M2 outreach rule: tx1 marks ``sending``
with a stable attempt key; the send happens outside any transaction; tx2
records presented / uncertain (outcome or delivery unknown) / failed. An
uncertain or stale attempt is never re-sent: ``reconcile_presentations``
reserves one lookup allowance under the quote lock and commits it before
the provider call (at most LOOKUP_MAX, spaced like M2), then applies the
result; exhausted allowances open a case. In simulation the evidence is a
SimulatedMessage (labelled, never provider evidence).

Lock order: Customer -> Deal -> Quote (or requirement brief).
"""
import uuid
from datetime import timedelta
from zoneinfo import ZoneInfo

from django.conf import settings
from django.db import transaction
from django.db.models import Max, OuterRef, Subquery
from django.utils import timezone

from ..models import (
    Customer, Deal, DealStatus, EscalationReason, ProviderInboundMessage, ProviderOutboundMessage, Quote,
    QuoteRequirements, SimulatedInboundMessage, SimulatedMessage,
)
from ..providers import OutreachMessage, SendResult, get_transport
from . import kipps_evidence, terms
from .errors import ApiRefused
from .events import record_event
from .quoting import brief_text, commercial_problem, deal_problem, decision_time, promise_problem

_IST = ZoneInfo("Asia/Kolkata")
OFFER_TEMPLATE = "dealrescue_revised_offer_v1"
LIVE_OFFER_TEMPLATE = "dealrescue_offer_terms_v1"
BRIEF_TEMPLATE = "dealrescue_requirement_brief_v1"
_NAMESPACE = uuid.UUID("5b0e2a52-6a1e-4a43-9f0b-2f7f3a1d9c11")


def _inr(paise):
    return "INR {:,.2f}".format(paise / 100)


def _requirements_text(data):
    parts = []
    if data.get("budget_paise") is not None:
        parts.append("budget up to %s%s" % (_inr(data["budget_paise"]),
                                            " including delivery" if data.get("budget_includes_delivery", True)
                                            and data.get("fulfilment") == "delivery" else ""))
    if data.get("min_ram_gb"):
        parts.append("at least %d GB RAM" % data["min_ram_gb"])
    if data.get("min_storage_gb"):
        parts.append("at least %d GB storage" % data["min_storage_gb"])
    removed = sorted(set(data.get("remove_items") or []))
    if removed:
        parts.append("without %s" % ", ".join(removed))
    if data.get("owned_roles"):
        parts.append("you already own: %s" % ", ".join(data["owned_roles"]))
    return "; ".join(parts)


def offer_text(quote):
    """The complete, deterministic customer-facing terms of one version,
    rendered only from persisted rows."""
    title = "Quotation" if quote.kind == Quote.Kind.ORIGINAL else "Revised quotation"
    lines = ["%s %s" % (title, quote.reference)]
    for line in quote.lines.order_by("sku_snapshot"):
        lines.append("- %d x %s (%s): %s%s" % (line.quantity, line.name_snapshot, line.sku_snapshot,
                                                _inr(line.line_payable_paise),
                                                " (retailer discount %s before tax)" % _inr(line.discount_net_paise)
                                                if line.discount_net_paise else ""))
    if quote.fulfilment == "delivery":
        lines.append("- Delivery to %s, PIN %s: %s (%s)" % (quote.delivery_address_text, quote.destination_pin,
                                                          _inr(quote.delivery_net_paise + quote.delivery_tax_paise),
                                                          quote.delivery_terms))
    else:
        lines.append("- Pickup from the store, no delivery charge")
    if quote.requirements_id:
        text = _requirements_text(quote.requirements.data)
        if text:
            lines.append("Based on your requirements: %s." % text)
    lines.append("Total payable (all taxes included): %s. Payment is pending: no payment is collected here."
                 % _inr(quote.total_payable_paise))
    lines.append("Valid until %s IST." % timezone.localtime(quote.expires_at, _IST).strftime("%d %b %Y %H:%M"))
    lines.append("To accept exactly this offer reply: CONFIRM %s" % quote.reference)
    return "\n".join(lines)


def attempt_key_for(quote):
    return uuid.uuid5(_NAMESPACE, quote.reference)


def _evidence_ok(deal, message, body, key):
    conv = message.conversation
    if isinstance(message, ProviderOutboundMessage):
        return (
            conv.deal_id == deal.pk
            and conv.customer_id == deal.customer_id
            and str(message.attempt_key) == str(key)
            and message.delivery_status in kipps_evidence.DELIVERED_STATUSES
            and kipps_evidence.normalize_rendered_text(message.provider_content)
            == kipps_evidence.normalize_rendered_text(body)
        )
    return (conv.deal_id == deal.pk and conv.customer_id == deal.customer_id and message.body == body
            and message.attempt_key == key and message.delivery == "delivered")


def _live_offer_body(quote):
    params = kipps_evidence.offer_template_params(quote)
    return kipps_evidence.render_template_body(LIVE_OFFER_TEMPLATE, params), params


def _live_brief_body(brief):
    params = kipps_evidence.brief_template_params(brief)
    return kipps_evidence.render_template_body(BRIEF_TEMPLATE, params), params


def _evidence_delivery(evidence):
    if evidence is None:
        return None
    if isinstance(evidence, ProviderOutboundMessage):
        if evidence.delivery_status in kipps_evidence.DELIVERED_STATUSES:
            return "delivered"
        if evidence.delivery_status in kipps_evidence.FAILED_STATUSES:
            return "failed"
        return "pending"
    return evidence.delivery


def verified_presentation(quote, message):
    """True if ``message`` is affirmative evidence that this quote's exact
    terms were delivered to this deal's customer conversation."""
    if isinstance(message, ProviderOutboundMessage):
        body, _params = _live_offer_body(quote)
        return _evidence_ok(quote.deal, message, body, attempt_key_for(quote))
    return _evidence_ok(quote.deal, message, offer_text(quote), attempt_key_for(quote))


def watermark(deal, *, live_message=None):
    """Highest inbound message id of the deal's conversation (customer lock held).
    For live Kipps presentation, uses the delivered outbound message's own
    Kipps sequence id (provider_record_id) so any reply strictly after delivery
    is unambiguously ordered even when reconciliation occurs after the reply."""
    if live_message is not None:
        if live_message.provider_record_id is not None:
            return live_message.provider_record_id
        return ProviderInboundMessage.objects.filter(conversation__deal=deal).aggregate(
            m=Max("provider_record_id"))["m"] or 0
    return SimulatedInboundMessage.objects.filter(conversation__deal=deal).aggregate(m=Max("id"))["m"] or 0


def _lock(quote_id):
    deal_id = Quote.objects.values_list("deal_id", flat=True).get(pk=quote_id)
    customer_id = Deal.objects.values_list("customer_id", flat=True).get(pk=deal_id)
    customer = Customer.objects.select_for_update().get(pk=customer_id)
    deal = Deal.objects.select_for_update().get(pk=deal_id)
    quote = Quote.objects.select_for_update().get(pk=quote_id)
    return customer, deal, quote


def _presentable_problem(deal, quote, now):
    if quote.kind == Quote.Kind.ORIGINAL:
        if quote.status != Quote.Status.ISSUED or deal.quotes.filter(kind=Quote.Kind.REVISED).exists():
            return ApiRefused(409, "OFFER_EXPIRED_OR_SUPERSEDED", {"offer_ref": quote.reference})
    elif quote.status != Quote.Status.PREPARED:
        return ApiRefused(409, "OFFER_EXPIRED_OR_SUPERSEDED", {"offer_ref": quote.reference})
    if not quote.is_valid_at(now):
        return ApiRefused(409, "OFFER_EXPIRED_OR_SUPERSEDED", {"offer_ref": quote.reference})
    return None


def _mark_presented(customer, deal, quote, evidence, now, simulated):
    if isinstance(evidence, ProviderOutboundMessage):
        presented_at = evidence.delivered_at or now
        quote.status, quote.presented_at, quote.live_presented_message = Quote.Status.PRESENTED, presented_at, evidence
        quote.presentation_state = "presented"
        quote.presentation_watermark = watermark(deal, live_message=evidence)
        quote.save(update_fields=["status", "presented_at", "live_presented_message", "presentation_state",
                                  "presentation_watermark"])
    else:
        quote.status, quote.presented_at, quote.presented_message = Quote.Status.PRESENTED, now, evidence
        quote.presentation_state, quote.presentation_watermark = "presented", watermark(deal)
        quote.save(update_fields=["status", "presented_at", "presented_message", "presentation_state",
                                  "presentation_watermark"])
    record_event("quote.presented", deal=deal, customer=customer, source="worker", now=now, is_simulated=simulated,
                 detail={"quote": quote.reference, "message": evidence.provider_message_id,
                         "watermark": quote.presentation_watermark})


def _escalate(customer, deal, reason, summary, now):
    from . import escalation

    case, _created = escalation.open_case_locked(customer, deal, reason=reason, summary=summary, constraints={},
                                                 source="worker", now=now, is_simulated=True, request_handoff=True)
    return case


def _record_case(refusal, customer, deal, now):
    """Open the refusal's retailer case inside the caller's transaction."""
    if refusal is None or not refusal.escalate:
        return None
    from . import escalation

    reason, summary = refusal.escalate
    deal.refresh_from_db()
    case, _created = escalation.open_case_locked(customer, deal, reason=reason, summary=summary, constraints={},
                                                 source="agent_function", now=now, is_simulated=True,
                                                 request_handoff=True)
    refusal.data = dict(refusal.data, case_reference=case.reference, escalated=True)
    return case


def _finish(cases, transport):
    from . import escalation

    for case in cases:
        if case is not None:
            escalation.finish_handoff(case.pk, transport)


def _promotion_problem(customer, deal, quote, now):
    """Shared presentation eligibility across initial send and delayed
    promotion (caller holds Customer -> Deal -> Quote locks)."""
    return (_presentable_problem(deal, quote, now)
            or deal_problem(customer, deal, now)
            or terms.presentation_problem(deal, quote, now))


def _presented_replay_problem(customer, deal, quote, now):
    """Shared eligibility for an actionable replay of an already-presented
    quotation (original or revised). Preserves valid presented prices when
    only catalogue selling prices change."""
    latest = deal.quotes.order_by("-version").first()
    if latest is None or latest.pk != quote.pk or not quote.is_valid_at(now):
        return ApiRefused(409, "OFFER_EXPIRED_OR_SUPERSEDED", {"offer_ref": quote.reference})
    evidence = quote.live_presented_message if quote.live_presented_message_id is not None else quote.presented_message
    if evidence is None or not verified_presentation(quote, evidence):
        return ApiRefused(409, "OFFER_NOT_PRESENTED", {"offer_ref": quote.reference})
    return deal_problem(customer, deal, now) or terms.presentation_problem(deal, quote, now)


def _lookup_evidence(attempt_key, is_simulated):
    if is_simulated:
        return SimulatedMessage.objects.select_related("conversation").filter(attempt_key=attempt_key).first()
    return ProviderOutboundMessage.objects.select_related("conversation").filter(attempt_key=attempt_key).first()


def present_quote(quote_id, *, transport=None, now=None):
    """Returns (code, quote): OK when presented (idempotent while still
    eligible), or OFFER_NOT_PRESENTED when the evidence is not affirmative yet
    (the quote stays prepared/issued; an uncertain send is reconciled, never
    resent)."""
    transport = transport or get_transport()
    refusal, case = None, None
    with transaction.atomic():
        customer, deal, quote = _lock(quote_id)
        decided = decision_time(now)
        if quote.status == Quote.Status.PRESENTED:
            refusal = _presented_replay_problem(customer, deal, quote, decided)
            if refusal is None:
                return "OK", quote
            case = _record_case(refusal, customer, deal, decided)
        elif quote.presentation_state in ("sending", "uncertain", "failed"):
            return "OFFER_NOT_PRESENTED", quote  # reconciliation or retailer review, never a blind resend
        else:
            refusal = _promotion_problem(customer, deal, quote, decided)
            if refusal is None:
                key = attempt_key_for(quote)
                quote.presentation_state, quote.presentation_key, quote.presentation_attempted_at = "sending", key, decided
                quote.save(update_fields=["presentation_state", "presentation_key", "presentation_attempted_at"])
                if transport.is_simulated:
                    message = OutreachMessage(attempt_key=str(key), to_phone=customer.phone_e164,
                                              template=OFFER_TEMPLATE, body=offer_text(quote),
                                              deal_id=deal.pk, customer_id=customer.pk)
                else:
                    live_body, live_params = _live_offer_body(quote)
                    message = OutreachMessage(attempt_key=str(key), to_phone=customer.phone_e164,
                                              template=LIVE_OFFER_TEMPLATE, body=live_body,
                                              deal_id=deal.pk, customer_id=customer.pk,
                                              meta={"parameters": live_params})
            else:
                case = _record_case(refusal, customer, deal, decided)
    if refusal is not None:
        _finish([case], transport)
        raise refusal
    try:
        result = transport.send_offer(message)  # outside any transaction
    except Exception as exc:  # noqa: BLE001 - the request may have reached the provider
        result = SendResult("uncertain", detail="transport error: %s" % exc.__class__.__name__)
    with transaction.atomic():
        customer, deal, quote = _lock(quote_id)
        decided = decision_time(now)
        if quote.status == Quote.Status.PRESENTED:
            refusal = _presented_replay_problem(customer, deal, quote, decided)
            if refusal is None:
                return "OK", quote
            case = _record_case(refusal, customer, deal, decided)
        else:
            evidence = _lookup_evidence(message.attempt_key, transport.is_simulated) if result.outcome == "accepted" else None
            code, case = _apply_evidence(customer, deal, quote, result.outcome, evidence, decided, transport.is_simulated)
    _finish([case], transport)
    if refusal is not None:
        raise refusal
    return code, Quote.objects.get(pk=quote_id)


def _is_historical_quote(deal, quote):
    """True when ``quote`` has been superseded or is no longer the deal's
    latest version. Historical presentation reconciliation must preserve
    evidence without promoting the quote or escalating the active deal."""
    if quote.status == Quote.Status.SUPERSEDED:
        return True
    latest_id = deal.quotes.order_by("-version").values_list("pk", flat=True).first()
    return latest_id is not None and latest_id != quote.pk


def _apply_evidence(customer, deal, quote, outcome, evidence, now, simulated):
    """Caller holds the locks. Returns (code, case or None)."""
    case, detail = None, {"quote": quote.reference, "send_outcome": outcome}
    ev_delivery = _evidence_delivery(evidence)
    if _is_historical_quote(deal, quote):
        detail["historical"] = True
        if evidence is not None and ev_delivery == "delivered" and verified_presentation(quote, evidence):
            if isinstance(evidence, ProviderOutboundMessage):
                quote.live_presented_message, quote.presented_at = evidence, evidence.delivered_at or now
                quote.presentation_state = "presented"
                quote.save(update_fields=["live_presented_message", "presented_at", "presentation_state"])
            else:
                quote.presented_message, quote.presented_at = evidence, now
                quote.presentation_state = "presented"
                quote.save(update_fields=["presented_message", "presented_at", "presentation_state"])
            detail.update({"message": evidence.provider_message_id, "delivery": "delivered"})
            record_event("quote.presentation_historical_delivered", deal=deal, customer=customer, source="worker",
                         now=now, is_simulated=simulated, detail=detail)
            return "OFFER_NOT_PRESENTED", None
        if outcome == "rejected" or (evidence is not None and ev_delivery in ("failed", "delivered")):
            quote.presentation_state = "failed"
            if evidence is not None:
                detail.update({"message": evidence.provider_message_id, "delivery": ev_delivery})
        else:
            quote.presentation_state = "uncertain"
        quote.save(update_fields=["presentation_state"])
        record_event("quote.presentation_%s" % quote.presentation_state, deal=deal, customer=customer, source="worker",
                     now=now, is_simulated=simulated, detail=detail)
        return "OFFER_NOT_PRESENTED", None
    if evidence is not None and ev_delivery == "delivered":
        evidence_ok = verified_presentation(quote, evidence)
        refusal = _promotion_problem(customer, deal, quote, now) if evidence_ok else None
        if evidence_ok and refusal is None:
            _mark_presented(customer, deal, quote, evidence, now, simulated)
            return "OK", None
        quote.presentation_state = "failed"
        reason_code = refusal.code if refusal is not None else "evidence_mismatch"
        detail.update({"message": evidence.provider_message_id, "delivery": "delivered", "reason": reason_code})
        esc_reason = refusal.escalate[0] if (refusal is not None and refusal.escalate) else EscalationReason.OTHER
        case = _escalate(customer, deal, esc_reason,
                         "Offer %s delivered (%s) but not promoted (%s); review before resending."
                         % (quote.reference, evidence.provider_message_id, reason_code), now)
    elif outcome == "rejected":
        quote.presentation_state = "failed"
        case = _escalate(customer, deal, EscalationReason.DISPATCH_FAILED,
                         "Offer %s rejected by the provider; review before resending." % quote.reference, now)
    elif evidence is not None and ev_delivery == "failed":
        quote.presentation_state = "failed"
        detail.update({"message": evidence.provider_message_id, "delivery": "failed"})
        case = _escalate(customer, deal, EscalationReason.DELIVERY_FAILED,
                         "Offer %s: the provider reported delivery failure." % quote.reference, now)
    else:
        quote.presentation_state = "uncertain"  # outcome or delivery not known yet: lookups decide
    quote.save(update_fields=["presentation_state"])
    record_event("quote.presentation_%s" % quote.presentation_state, deal=deal, customer=customer, source="worker",
                 now=now, is_simulated=simulated, detail=detail)
    return "OFFER_NOT_PRESENTED", case


def present_replacement(quote_id, *, transport=None, now=None):
    """Guarded presentation for a staff-approved discounted replacement.
    Ensures a refused replacement converges to a durable ``failed``
    presentation state (never spinning indefinitely or reviving the
    superseded source), opening a retailer case only when the active deal
    legitimately needs intervention."""
    transport = transport or get_transport()
    try:
        return present_quote(quote_id, transport=transport, now=now)
    except ApiRefused as exc:
        case = None
        open_statuses = (DealStatus.ISSUED, DealStatus.RECOVERY_ACTIVE)
        with transaction.atomic():
            customer, deal, quote = _lock(quote_id)
            decided = decision_time(now)
            if quote.status == Quote.Status.PREPARED and quote.presentation_state == "":
                quote.presentation_state = "failed"
                quote.save(update_fields=["presentation_state"])
                record_event("quote.presentation_failed", deal=deal, customer=customer, source="worker",
                             now=decided, is_simulated=transport.is_simulated,
                             detail={"quote": quote.reference, "reason": exc.code,
                                     "refusal": exc.data.get("reason") or exc.code})
                needs_case = (
                    not exc.data.get("escalated")
                    and exc.code not in ("OPTED_OUT", "DEAL_DECLINED", "DEAL_CLOSED", "ESCALATED")
                    and deal.status in open_statuses
                    and not _is_historical_quote(deal, quote)
                    and commercial_problem(deal, decided) is None
                )
                if needs_case:
                    case = _escalate(
                        customer, deal, EscalationReason.OTHER,
                        "Discounted replacement %s could not be presented (%s); review before issuing a new offer."
                        % (quote.reference, exc.data.get("reason") or exc.code), decided,
                    )
        _finish([case], transport)
        raise


def reconcile_presentations(transport, now=None):
    """Worker step: bounded lookups for offers whose outcome or delivery is
    unknown (no resend). Returns the ids looked up."""
    from .dispatch import automation_enabled, lookup_allowed

    scan_now = decision_time(now)
    stale_delta = timedelta(seconds=settings.RECOVERY["SEND_STALE_SECONDS"])
    done, cases = [], []
    ids = list(Quote.objects.filter(presentation_state__in=["sending", "uncertain"],
                                    presentation_lookups__lt=settings.RECOVERY["LOOKUP_MAX"])
               .order_by("id").values_list("id", flat=True))
    for quote_id in ids:
        with transaction.atomic():  # reserve the allowance before the provider call
            customer, deal, quote = _lock(quote_id)
            decided = decision_time(now)
            if quote.presentation_state not in ("sending", "uncertain") \
                    or (quote.presentation_state == "sending" and quote.presentation_attempted_at > decided - stale_delta) \
                    or not lookup_allowed(quote.presentation_lookups, quote.presentation_last_lookup_at, decided):
                continue
            quote.presentation_lookups += 1
            quote.presentation_last_lookup_at = decided
            quote.presentation_state = "uncertain"
            quote.save(update_fields=["presentation_lookups", "presentation_last_lookup_at", "presentation_state"])
            key = quote.presentation_key
        try:
            found = transport.lookup(key)
        except Exception:  # noqa: BLE001 - treat as "no answer"
            found = None
        with transaction.atomic():
            customer, deal, quote = _lock(quote_id)
            decided = decision_time(now)
            if quote.presentation_state != "uncertain":
                continue
            historical = _is_historical_quote(deal, quote)
            if found is not None and not found.found:
                quote.presentation_state = "failed"
                quote.save(update_fields=["presentation_state"])
                record_event("quote.presentation_failed", deal=deal, customer=customer, source="worker",
                             now=decided, is_simulated=transport.is_simulated,
                             detail={"quote": quote.reference, "reason": "confirmed_not_sent",
                                     "historical": historical})
                if not historical:
                    cases.append(_escalate(customer, deal, EscalationReason.DISPATCH_FAILED,
                                           "Offer %s confirmed not sent; review before resending." % quote.reference,
                                           decided))
            else:
                evidence = _lookup_evidence(key, transport.is_simulated) if found is not None and found.found else None
                code, case = _apply_evidence(customer, deal, quote, "accepted" if evidence else "uncertain", evidence,
                                             decided, transport.is_simulated)
                cases.append(case)
                quote.refresh_from_db()
                if code != "OK" and quote.presentation_state == "uncertain" \
                        and quote.presentation_lookups >= settings.RECOVERY["LOOKUP_MAX"]:
                    if historical:
                        quote.presentation_state = "failed"
                        quote.save(update_fields=["presentation_state"])
                        record_event("quote.presentation_failed", deal=deal, customer=customer, source="worker",
                                     now=decided, is_simulated=transport.is_simulated,
                                     detail={"quote": quote.reference, "reason": "lookup_exhausted",
                                             "historical": True})
                    else:
                        cases.append(_escalate(customer, deal, EscalationReason.DISPATCH_UNCERTAIN,
                                               "Offer %s presentation still unconfirmed after %d lookups."
                                               % (quote.reference, quote.presentation_lookups), decided))
        done.append(quote_id)
    # Recover offers whose process crashed after reserving the final lookup slot.
    open_statuses = (DealStatus.ISSUED, DealStatus.RECOVERY_ACTIVE)
    exhausted_ids = list(Quote.objects.filter(
        presentation_state="uncertain",
        presentation_lookups__gte=settings.RECOVERY["LOOKUP_MAX"],
        deal__status__in=open_statuses,
    ).order_by("id").values_list("id", flat=True))
    for quote_id in exhausted_ids:
        with transaction.atomic():
            customer, deal, quote = _lock(quote_id)
            decided = decision_time(now)
            if quote.presentation_state != "uncertain" or quote.presentation_lookups < settings.RECOVERY["LOOKUP_MAX"] \
                    or deal.status not in open_statuses or deal.cases.filter(status="open").exists():
                continue
            if quote.presentation_last_lookup_at is not None \
                    and quote.presentation_last_lookup_at > decided - stale_delta:
                continue  # final lookup may still be in flight
            if _is_historical_quote(deal, quote):
                quote.presentation_state = "failed"
                quote.save(update_fields=["presentation_state"])
                record_event("quote.presentation_failed", deal=deal, customer=customer, source="worker",
                             now=decided, is_simulated=transport.is_simulated,
                             detail={"quote": quote.reference, "reason": "lookup_exhausted_interrupted",
                                     "historical": True})
            else:
                cases.append(_escalate(customer, deal, EscalationReason.DISPATCH_UNCERTAIN,
                                       "Offer %s presentation still unconfirmed after %d lookups (final lookup interrupted)."
                                       % (quote.reference, quote.presentation_lookups), decided))
            done.append(quote_id)
    _finish(cases, transport)
    # Recover staff-approved discounted replacements whose Admin process crashed
    # after committing approval and before guarded presentation started.
    if automation_enabled():
        abandoned_discounts = list(Quote.objects.filter(
            replaces__isnull=False,
            status=Quote.Status.PREPARED,
            presentation_state="",
            deal__status__in=open_statuses,
            issued_at__lte=scan_now - stale_delta,
        ).order_by("id").values_list("id", flat=True))
        for quote_id in abandoned_discounts:
            try:
                present_replacement(quote_id, transport=transport, now=now)
            except ApiRefused:
                pass  # durable disposition & any required escalation already persisted
            done.append(quote_id)
    return done


# --- requirement briefs ------------------------------------------------------------
def brief_key(brief):
    return uuid.uuid5(_NAMESPACE, brief.reference)


def present_brief(brief_id, *, transport=None, now=None):
    """Send a proposed requirement brief once; record its presentation only on
    affirmative evidence. Anything else opens a retailer case (no resend)."""
    transport = transport or get_transport()
    with transaction.atomic():
        brief = QuoteRequirements.objects.select_related("deal").get(pk=brief_id)
        customer = Customer.objects.select_for_update().get(pk=brief.deal.customer_id)
        deal = Deal.objects.select_for_update().get(pk=brief.deal_id)
        brief = QuoteRequirements.objects.select_for_update().get(pk=brief_id)
        decided = decision_time(now)
        latest_id = deal.requirement_sets.order_by("-revision").values_list("pk", flat=True).first()
        if brief.status != "proposed" or brief.presentation_attempted_at is not None or latest_id != brief.pk \
                or deal_problem(customer, deal, decided) is not None or promise_problem(brief) is not None:
            return brief  # nothing is sent when historical, unauthorized, or unsupported delivery
        brief.presentation_attempted_at = decided
        brief.save(update_fields=["presentation_attempted_at"])
        if transport.is_simulated:
            body = brief_text(brief)
            message = OutreachMessage(attempt_key=str(brief_key(brief)), to_phone=customer.phone_e164,
                                      template=BRIEF_TEMPLATE, body=body, deal_id=deal.pk, customer_id=customer.pk)
        else:
            live_body, live_params = _live_brief_body(brief)
            message = OutreachMessage(attempt_key=str(brief_key(brief)), to_phone=customer.phone_e164,
                                      template=BRIEF_TEMPLATE, body=live_body, deal_id=deal.pk,
                                      customer_id=customer.pk, meta={"parameters": live_params})
    try:
        result = transport.send_offer(message)  # outside any transaction
    except Exception as exc:  # noqa: BLE001
        result = SendResult("uncertain", detail="transport error: %s" % exc.__class__.__name__)
    case = None
    with transaction.atomic():
        customer = Customer.objects.select_for_update().get(pk=deal.customer_id)
        deal = Deal.objects.select_for_update().get(pk=deal.pk)
        brief = QuoteRequirements.objects.select_for_update().get(pk=brief_id)
        decided = decision_time(now)
        evidence = _lookup_evidence(message.attempt_key, transport.is_simulated) if result.outcome == "accepted" else None
        expected_body = brief_text(brief) if transport.is_simulated else _live_brief_body(brief)[0]
        if evidence is not None and _evidence_ok(deal, evidence, expected_body, brief_key(brief)):
            if isinstance(evidence, ProviderOutboundMessage):
                brief.live_presented_message = evidence
                brief.presented_at = evidence.delivered_at or decided
                brief.presentation_watermark = watermark(deal, live_message=evidence)
                brief.save(update_fields=["live_presented_message", "presented_at", "presentation_watermark"])
            else:
                brief.presented_message, brief.presented_at, brief.presentation_watermark = evidence, decided, watermark(deal)
                brief.save(update_fields=["presented_message", "presented_at", "presentation_watermark"])
            record_event("quote.requirements_presented", deal=deal, customer=customer, source="worker", now=decided,
                         is_simulated=transport.is_simulated, detail={"brief": brief.reference})
        elif not transport.is_simulated and result.outcome == "accepted" and _evidence_delivery(evidence) == "pending":
            # Live async delivery: "sent" is NOT presented yet; await verified delivery receipt.
            pass
        else:
            case = _escalate(customer, deal, EscalationReason.DISPATCH_UNCERTAIN,
                             "Requirement brief %s could not be presented with affirmative evidence (%s); review "
                             "before asking again." % (brief.reference, result.outcome), decided)
    _finish([case], transport)
    return brief


def promote_live_pending_for_deal(deal_id, *, now=None):
    """Promote any pending live requirement brief or quotation on ``deal_id``
    whose ProviderOutboundMessage already has verified delivery receipt and exact
    rendered terms (synced from Kipps Developer API). Runs under full locks."""
    decided = decision_time(now)
    # 1. Pending latest requirement brief
    brief = QuoteRequirements.objects.filter(
        deal_id=deal_id, status="proposed", reference__isnull=False,
        presentation_attempted_at__isnull=False, presented_message__isnull=True,
        live_presented_message__isnull=True,
    ).order_by("-revision").first()
    if brief is not None:
        key = brief_key(brief)
        with transaction.atomic():
            customer = Customer.objects.select_for_update().get(pk=brief.deal.customer_id)
            deal = Deal.objects.select_for_update().get(pk=deal_id)
            brief = QuoteRequirements.objects.select_for_update().get(pk=brief.pk)
            ev = ProviderOutboundMessage.objects.select_related("conversation").filter(attempt_key=key).first()
            if (ev is not None and brief.status == "proposed" and brief.live_presented_message_id is None
                    and not _is_historical_brief(deal, brief)
                    and not _brief_authority_closed(customer, deal, decided)
                    and promise_problem(brief) is None
                    and _evidence_ok(deal, ev, _live_brief_body(brief)[0], key)):
                brief.live_presented_message = ev
                brief.presented_at = ev.delivered_at or decided
                brief.presentation_watermark = watermark(deal, live_message=ev)
                brief.save(update_fields=["live_presented_message", "presented_at", "presentation_watermark"])
                record_event("quote.requirements_presented", deal=deal, customer=customer, source="worker",
                             now=decided, is_simulated=False, detail={"brief": brief.reference, "reconciled": True})

    # 2. Pending latest quotation (original or revised)
    quote = Quote.objects.filter(
        deal_id=deal_id, presentation_state="uncertain",
        presented_message__isnull=True, live_presented_message__isnull=True,
    ).order_by("-version").first()
    if quote is not None and quote.presentation_key is not None:
        case = None
        with transaction.atomic():
            customer, deal, quote = _lock(quote.pk)
            if quote.presentation_state == "uncertain" and quote.live_presented_message_id is None:
                ev = ProviderOutboundMessage.objects.select_related("conversation").filter(
                    attempt_key=quote.presentation_key
                ).first()
                if ev is not None and _evidence_delivery(ev) in ("delivered", "failed"):
                    _code, case = _apply_evidence(customer, deal, quote, "accepted", ev, decided, False)
        if case is not None:
            _finish([case], get_transport())


def _brief_authority_closed(customer, deal, now):
    return deal_problem(customer, deal, now) is not None or commercial_problem(deal, now) is not None


def _is_historical_brief(deal, brief):
    latest_id = deal.requirement_sets.order_by("-revision").values_list("pk", flat=True).first()
    return latest_id is not None and latest_id != brief.pk


def reconcile_briefs(transport, now=None):
    """Worker step: recover abandoned requirement-brief presentations for the
    currently authoritative (latest) brief of open deals:
      1. Attempted briefs whose process crashed between tx1 and tx2 (1 bounded
         lookup, 0 resends, never manufactures evidence, honors decline/STOP).
      2. Unattempted stale briefs whose process crashed after commit and before
         ``present_brief`` ran (guarded single send when automation enabled).
    Historical (superseded) briefs are excluded from deal escalation."""
    from .dispatch import automation_enabled

    scan_now = decision_time(now)
    stale_delta = timedelta(seconds=settings.RECOVERY["SEND_STALE_SECONDS"])
    open_statuses = (DealStatus.ISSUED, DealStatus.RECOVERY_ACTIVE)
    latest_rev = Subquery(
        QuoteRequirements.objects.filter(deal_id=OuterRef("deal_id"))
        .order_by("-revision").values("revision")[:1]
    )
    done, cases = [], []
    ids = list(QuoteRequirements.objects.filter(
        status="proposed",
        reference__isnull=False,
        presentation_attempted_at__isnull=False,
        presented_message__isnull=True,
        live_presented_message__isnull=True,
        presentation_attempted_at__lte=scan_now - stale_delta,
        deal__status__in=open_statuses,
        revision=latest_rev,
    ).order_by("id").values_list("id", flat=True))
    for brief_id in ids:
        key = None
        with transaction.atomic():
            brief = QuoteRequirements.objects.select_related("deal").get(pk=brief_id)
            customer = Customer.objects.select_for_update().get(pk=brief.deal.customer_id)
            deal = Deal.objects.select_for_update().get(pk=brief.deal_id)
            brief = QuoteRequirements.objects.select_for_update().get(pk=brief_id)
            decided = decision_time(now)
            if brief.status != "proposed" or not brief.reference or brief.presented_message_id is not None \
                    or brief.live_presented_message_id is not None \
                    or brief.presentation_attempted_at is None or _is_historical_brief(deal, brief) \
                    or brief.presentation_attempted_at > decided - stale_delta \
                    or deal.status not in open_statuses or deal.cases.filter(status="open").exists():
                continue
            if _brief_authority_closed(customer, deal, decided):
                continue  # customer STOP/decline or deal expiry takes precedence; no spurious escalation
            key = brief_key(brief)
        try:
            found = transport.lookup(key)
        except Exception:  # noqa: BLE001 - treat as unknown
            found = None
        with transaction.atomic():
            brief = QuoteRequirements.objects.select_related("deal").get(pk=brief_id)
            customer = Customer.objects.select_for_update().get(pk=brief.deal.customer_id)
            deal = Deal.objects.select_for_update().get(pk=brief.deal_id)
            brief = QuoteRequirements.objects.select_for_update().get(pk=brief_id)
            decided = decision_time(now)
            if brief.status != "proposed" or brief.presented_message_id is not None \
                    or brief.live_presented_message_id is not None \
                    or deal.status not in open_statuses or deal.cases.filter(status="open").exists():
                continue
            evidence = _lookup_evidence(key, transport.is_simulated) if (found is not None and found.found) else None
            expected_body = brief_text(brief) if transport.is_simulated else _live_brief_body(brief)[0]
            if _is_historical_brief(deal, brief):
                if evidence is not None and _evidence_ok(deal, evidence, expected_body, key):
                    if isinstance(evidence, ProviderOutboundMessage):
                        brief.live_presented_message, brief.presented_at = evidence, evidence.delivered_at or decided
                        brief.save(update_fields=["live_presented_message", "presented_at"])
                    else:
                        brief.presented_message, brief.presented_at = evidence, decided
                        brief.save(update_fields=["presented_message", "presented_at"])
                    record_event("quote.requirements_presented", deal=deal, customer=customer, source="worker",
                                 now=decided, is_simulated=transport.is_simulated,
                                 detail={"brief": brief.reference, "reconciled": True, "historical": True})
                continue  # historical brief never escalates an active deal
            if _brief_authority_closed(customer, deal, decided):
                if evidence is not None and _evidence_ok(deal, evidence, expected_body, key):
                    if isinstance(evidence, ProviderOutboundMessage):
                        brief.live_presented_message, brief.presented_at = evidence, evidence.delivered_at or decided
                        brief.save(update_fields=["live_presented_message", "presented_at"])
                    else:
                        brief.presented_message, brief.presented_at = evidence, decided
                        brief.save(update_fields=["presented_message", "presented_at"])
                continue  # customer decline/STOP or expiry never escalates as dispatch_uncertain
            if evidence is not None and promise_problem(brief) is None \
                    and _evidence_ok(deal, evidence, expected_body, key):
                if isinstance(evidence, ProviderOutboundMessage):
                    brief.live_presented_message, brief.presented_at = evidence, evidence.delivered_at or decided
                    brief.presentation_watermark = watermark(deal, live_message=evidence)
                    brief.save(update_fields=["live_presented_message", "presented_at", "presentation_watermark"])
                else:
                    brief.presented_message, brief.presented_at = evidence, decided
                    brief.presentation_watermark = watermark(deal)
                    brief.save(update_fields=["presented_message", "presented_at", "presentation_watermark"])
                record_event("quote.requirements_presented", deal=deal, customer=customer, source="worker",
                             now=decided, is_simulated=transport.is_simulated,
                             detail={"brief": brief.reference, "reconciled": True})
            else:
                if found is not None and not found.found:
                    reason = EscalationReason.DISPATCH_FAILED
                    summary = ("Requirement brief %s confirmed not sent after interrupted attempt; review before "
                               "asking again." % brief.reference)
                elif evidence is not None and _evidence_delivery(evidence) == "failed":
                    reason = EscalationReason.DELIVERY_FAILED
                    summary = "Requirement brief %s delivery failed after interrupted attempt." % brief.reference
                else:
                    reason = EscalationReason.DISPATCH_UNCERTAIN
                    summary = ("Requirement brief %s presentation could not be verified after interrupted attempt."
                               % brief.reference)
                cases.append(_escalate(customer, deal, reason, summary, decided))
        done.append(brief_id)
    _finish(cases, transport)
    if automation_enabled():
        unattempted_ids = list(QuoteRequirements.objects.filter(
            status="proposed",
            reference__isnull=False,
            presentation_attempted_at__isnull=True,
            presented_message__isnull=True,
            live_presented_message__isnull=True,
            created_at__lte=scan_now - stale_delta,
            deal__status__in=open_statuses,
            revision=latest_rev,
        ).order_by("id").values_list("id", flat=True))
        for brief_id in unattempted_ids:
            updated = present_brief(brief_id, transport=transport, now=now)
            if updated.presentation_attempted_at is not None:
                done.append(brief_id)
    return done

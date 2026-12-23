"""Authenticated Kipps live evidence sync, anti-cross-customer caller binding,
and verified WhatsApp template parameter mapping (Stage 7.2).

Never treats model-supplied phone, conversation, or message IDs as trusted
authority. All customer identity, message text, STOP/decline, and delivery
evidence originates strictly from authenticated Kipps Developer API retrieval
bound to an open, unexpired QualificationRun.
"""
import re
from datetime import datetime, timedelta, timezone as dt_tz
from zoneinfo import ZoneInfo

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from ..models import (
    Customer, Deal, ProviderConversation, ProviderInboundMessage, ProviderOutboundMessage, QualificationRun, Quote,
)
from . import delivery, dispatch, stop_intent
from .quoting import confirm_text_ok

_IST = ZoneInfo("Asia/Kolkata")
DELIVERED_STATUSES = frozenset({"delivered", "read", "replied"})
FAILED_STATUSES = frozenset({"delivery_failed", "failed"})
PENDING_STATUSES = frozenset({"sent", "pending", ""})
MAX_TEMPLATE_BODY_CHARS = 1024
CROSS_CUSTOMER_WINDOW = timedelta(minutes=10)

# Verbatim Meta template bodies observed via GET /integrations/get-whatsapp-templates/
TEMPLATE_BODIES = {
    "dealrescue_recovery_outreach_v1": (
        "Hi {body_1}, your PC quotation {body_2} with a total of {body_3} is valid until {body_4} IST.\n\n"
        "If you would like to review compatible options within your budget, reply to this message.\n\n"
        "Reply STOP to opt out."
    ),
    "dealrescue_requirement_brief_v1": (
        "Please review your requested PC requirements, reference {body_1}.\n\n"
        "Budget: {body_2}\n"
        "Fulfilment: {body_3}\n"
        "Specifications: {body_4}\n"
        "Permitted changes: {body_5}\n\n"
        "To confirm these exact requirements, reply CONFIRM {body_6}.\n\n"
        "This confirms your requirements only, not an order."
    ),
    "dealrescue_offer_terms_v1": (
        "Please review your requested PC quotation, reference {body_1}.\n\n"
        "Items: {body_2}\n"
        "Fulfilment: {body_3}\n"
        "Confirmed requirements: {body_4}\n"
        "Total payable (including all applicable taxes): {body_5}\n"
        "Valid until: {body_6} IST.\n\n"
        "To accept this exact quotation, reply CONFIRM {body_7}.\n\n"
        "Payment is not collected through this message."
    ),
}


def _inr(paise):
    return "INR {:,.2f}".format(paise / 100)


def _clean_param(value):
    """Meta Cloud API prohibits newlines, tabs, and >4 consecutive spaces in template parameters."""
    text = re.sub(r"[\r\n\t]+", " ", str(value or ""))
    text = re.sub(r" {2,}", " ", text).strip()
    if not text:
        raise ValueError("empty Meta template parameter")
    return text


def normalize_phone(raw):
    digits = re.sub(r"\D", "", str(raw or ""))
    return f"+{digits}" if digits else ""


def parse_kipps_timestamp(raw):
    """Kipps returns naive UTC ISO timestamps (e.g. '2026-12-22T17:52:34.112017')."""
    if not raw:
        return None
    dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    if dt.tzinfo is None:
        return dt.replace(tzinfo=dt_tz.utc)
    return dt.astimezone(dt_tz.utc)


def normalize_rendered_text(text):
    return re.sub(r"\r\n?", "\n", str(text or "")).strip()


def render_template_body(template_name, params):
    tpl = TEMPLATE_BODIES.get(template_name)
    if tpl is None:
        raise ValueError("unknown template %r" % (template_name,))
    cleaned = {k: _clean_param(v) for k, v in params.items()}
    rendered = tpl.format(**cleaned)
    if len(rendered) > MAX_TEMPLATE_BODY_CHARS:
        raise ValueError("rendered template %s exceeds Meta %d-char limit (%d)"
                         % (template_name, MAX_TEMPLATE_BODY_CHARS, len(rendered)))
    return rendered


def outreach_template_params(deal, original_quote):
    name = (deal.customer.display_name or "Customer").strip()
    exp_ist = timezone.localtime(original_quote.expires_at, _IST).strftime("%d %b %Y %H:%M")
    return {
        "body_1": _clean_param(name),
        "body_2": _clean_param(original_quote.reference),
        "body_3": _clean_param(_inr(original_quote.total_payable_paise)),
        "body_4": _clean_param(exp_ist),
    }


def brief_template_params(brief):
    d = brief.data
    address = delivery.active_address(brief.deal.customer_id) if d.get("fulfilment") == "delivery" else None
    if d.get("budget_paise") is None:
        budget = "No budget limit"
    else:
        incl = " including delivery" if d.get("fulfilment") == "delivery" and d.get("budget_includes_delivery", True) else ""
        budget = f"Up to {_inr(d['budget_paise'])}{incl}"
    if d.get("fulfilment") == "delivery":
        addr_txt = address.address_text if address else "(unverified)"
        pin_txt = address.pin_code if address else (d.get("destination_pin") or "")
        fulfilment = f"Delivery to {addr_txt}, PIN {pin_txt}"
    else:
        fulfilment = "Store pickup"
    specs = []
    if d.get("min_ram_gb"):
        specs.append(f"Minimum {d['min_ram_gb']} GB RAM")
    if d.get("min_storage_gb"):
        specs.append(f"Minimum {d['min_storage_gb']} GB storage")
    prefs = d.get("preferences") or {}
    if prefs:
        specs.append("Preferences: " + ", ".join(f"{k} {v}" for k, v in sorted(prefs.items())))
    specs_text = "; ".join(specs) or "No minimum RAM/storage specified"
    changes = []
    if d.get("remove_items"):
        changes.append("Remove " + ", ".join(d["remove_items"]))
    if d.get("owned_roles"):
        changes.append("Already owned: " + ", ".join(d["owned_roles"]))
    if d.get("permitted_removals"):
        changes.append("May drop: " + ", ".join(d["permitted_removals"]))
    subs = d.get("permitted_substitution_roles")
    if subs is None:
        changes.append("Compatible core substitutions allowed")
    elif subs:
        changes.append("Substitutions allowed: " + ", ".join(subs))
    else:
        changes.append("No core component substitutions")
    ref = _clean_param(brief.reference)
    return {
        "body_1": ref,
        "body_2": _clean_param(budget),
        "body_3": _clean_param(fulfilment),
        "body_4": _clean_param(specs_text),
        "body_5": _clean_param("; ".join(changes)),
        "body_6": ref,  # Kipps template-fields requires body_6 for second {{1}}
    }


def offer_template_params(quote):
    item_parts = []
    for line in quote.lines.order_by("sku_snapshot"):
        disc = f" (discount {_inr(line.discount_net_paise)} before tax)" if line.discount_net_paise else ""
        item_parts.append(f"{line.quantity}x {line.sku_snapshot} {_inr(line.line_payable_paise)}{disc}")
    if quote.fulfilment == "delivery":
        fee = _inr(quote.delivery_net_paise + quote.delivery_tax_paise)
        fulfilment = f"Delivery to {quote.delivery_address_text}, PIN {quote.destination_pin}: {fee} ({quote.delivery_terms})"
    else:
        fulfilment = "Store pickup, no delivery charge"
    req_parts = []
    if quote.requirements_id:
        d = quote.requirements.data
        if d.get("budget_paise") is not None:
            incl = " incl. delivery" if d.get("fulfilment") == "delivery" and d.get("budget_includes_delivery", True) else ""
            req_parts.append(f"budget <= {_inr(d['budget_paise'])}{incl}")
        if d.get("min_ram_gb"):
            req_parts.append(f">= {d['min_ram_gb']} GB RAM")
        if d.get("min_storage_gb"):
            req_parts.append(f">= {d['min_storage_gb']} GB storage")
        removed = sorted(set(d.get("remove_items") or []))
        if removed:
            req_parts.append("without " + ", ".join(removed))
        if d.get("owned_roles"):
            req_parts.append("owned: " + ", ".join(d["owned_roles"]))
    req_summary = "; ".join(req_parts) or "Original quotation terms"
    exp_ist = timezone.localtime(quote.expires_at, _IST).strftime("%d %b %Y %H:%M")
    ref = _clean_param(quote.reference)
    return {
        "body_1": ref,
        "body_2": _clean_param("; ".join(item_parts)),
        "body_3": _clean_param(fulfilment),
        "body_4": _clean_param(req_summary),
        "body_5": _clean_param(_inr(quote.total_payable_paise)),
        "body_6": _clean_param(exp_ist),
        "body_7": ref,  # Kipps template-fields requires body_7 for second {{1}}
    }


def parse_run_conversation_scope(run):
    """Expects ``<agent_uuid>:<customer_phone_e164>`` in QualificationRun.conversation_ref."""
    raw = (run.conversation_ref or "").strip()
    if ":" not in raw:
        return "", ""
    agent_uuid, _, phone = raw.partition(":")
    return agent_uuid.strip(), normalize_phone(phone)


def resolve_live_caller_context(*, fetcher=None, now=None):
    """Resolve and verify the active live caller strictly from authenticated
    Kipps provider evidence bound to the single open QualificationRun.

    Prevents cross-customer authorization: fails closed if ANY other phone
    number has active inbound messages on the connected WhatsApp agent since
    the qualification run started (or within CROSS_CUSTOMER_WINDOW), or if the
    designated customer has no verified inbound message since run start.

    Returns ``(ProviderConversation, None)`` or ``(None, error_code)``.
    """
    now = now or timezone.now()
    if not settings.LIVE_MODE_ENABLED:
        return None, "live_mode_disabled"
    run = QualificationRun.objects.select_related("deal", "deal__customer").filter(
        status=QualificationRun.Status.OPEN,
        environment=settings.DEALRESCUE_ENV,
    ).first()
    if run is None or now >= run.expires_at:
        return None, "no_valid_qualification_run"

    agent_uuid, expected_customer_phone = parse_run_conversation_scope(run)
    expected_business_phone = normalize_phone(run.sender)
    if not agent_uuid or not expected_customer_phone or not expected_business_phone:
        return None, "incomplete_qualification_scope"
    if expected_customer_phone != normalize_phone(run.deal.customer.phone_e164):
        return None, "qualification_customer_mismatch"

    if fetcher is None:
        from ..providers.kipps import KippsTransport
        fetcher = KippsTransport().fetch_conversations

    try:
        payload = fetcher(agent_uuid)
    except Exception:  # noqa: BLE001
        return None, "provider_fetch_failed"

    results = payload.get("results", []) if isinstance(payload, dict) else []
    activity_floor = min(run.started_at, now - CROSS_CUSTOMER_WINDOW)
    target_thread = None

    # 1. Cross-customer contamination check across EVERY thread on this agent.
    for thread in results:
        if not isinstance(thread, dict):
            continue
        if str(thread.get("whatsapp_agent_uuid") or "") != agent_uuid:
            continue
        thread_phone = normalize_phone(thread.get("phone_number"))
        if not thread_phone:
            continue
        msgs = thread.get("messages") or []
        if thread_phone != expected_customer_phone:
            for m in msgs:
                if not isinstance(m, dict) or m.get("role") != "user":
                    continue
                ts = parse_kipps_timestamp(m.get("created_at"))
                if ts is not None and ts >= activity_floor:
                    return None, "cross_customer_activity_detected"
        else:
            target_thread = thread

    if target_thread is None:
        return None, "no_verified_customer_activity"

    # 2. Verify designated customer has at least one recent inbound user message
    #    bound to the designated business number since run.started_at.
    target_msgs = [m for m in (target_thread.get("messages") or []) if isinstance(m, dict)]
    has_recent_customer_msg = False
    for m in target_msgs:
        if m.get("role") != "user":
            continue
        msg_biz = normalize_phone(m.get("whatsapp_number"))
        if msg_biz and msg_biz != expected_business_phone:
            return None, "business_number_mismatch"
        ts = parse_kipps_timestamp(m.get("created_at"))
        if ts is not None and ts >= run.started_at:
            has_recent_customer_msg = True
    if not has_recent_customer_msg:
        return None, "no_verified_customer_activity"

    # 3. Durably upsert ProviderConversation, inbound messages, and outbound
    #    delivery receipts under customer lock (defeating Kipps's 10-message
    #    window via incremental retention) and screen every newly synced inbound
    #    message for STOP immediately.
    new_stops = []
    with transaction.atomic():
        customer = Customer.objects.select_for_update().get(pk=run.deal.customer_id)
        deal = Deal.objects.select_for_update().get(pk=run.deal_id)
        conv, _ = ProviderConversation.objects.get_or_create(
            deal=deal,
            defaults={
                "provider": "kipps",
                "provider_account": run.provider_account,
                "agent_id": agent_uuid,
                "business_number": expected_business_phone,
                "customer_phone": expected_customer_phone,
                "customer": customer,
                "manual_reply_enabled": bool(target_thread.get("manual_reply_enabled")),
                "last_synced_at": now,
                "created_at": now,
            },
        )
        conv.manual_reply_enabled = bool(target_thread.get("manual_reply_enabled"))
        conv.last_synced_at = now
        conv.save(update_fields=["manual_reply_enabled", "last_synced_at"])

        for m in sorted(target_msgs, key=lambda x: int(x.get("id") or 0)):
            if m.get("role") != "user":
                continue
            rec_id = m.get("id")
            wamid = str(m.get("message_id") or "").strip()
            text = str(m.get("content") or "")[:1000]
            ts = parse_kipps_timestamp(m.get("created_at"))
            if rec_id is None or not wamid or ts is None:
                continue
            row, created = ProviderInboundMessage.objects.get_or_create(
                provider_account=run.provider_account,
                provider_message_id=wamid,
                defaults={
                    "conversation": conv,
                    "provider_record_id": int(rec_id),
                    "sender_phone": expected_customer_phone,
                    "text": text,
                    "received_at": ts,
                    "created_at": now,
                },
            )
            if created and stop_intent.classify(row.text) == stop_intent.OPT_OUT:
                new_stops.append(row)
            if ts > deal.last_activity_at and ts <= now:
                Deal.objects.filter(pk=deal.pk).update(last_activity_at=ts)
                deal.last_activity_at = ts

        _sync_outbound_from_thread_locked(conv, target_msgs, now)

    for stop_row in new_stops:
        dispatch.record_opt_out(
            run.deal.customer_id,
            source="customer_inbound",
            evidence_ref=f"kipps:{stop_row.provider_record_id}",
            now=now,
            is_simulated=False,
        )
        ProviderInboundMessage.objects.filter(pk=stop_row.pk, consumed_action="").update(
            consumed_action="opt_out", consumed_at=now
        )

    from . import presentation
    presentation.promote_live_pending_for_deal(run.deal_id, now=now)

    return conv, None


def _sync_outbound_from_thread_locked(conv, target_msgs, now):
    """Update persisted ProviderOutboundMessage rows from the already-fetched
    authenticated Kipps thread (caller holds Customer -> Deal locks)."""
    assistant_msgs = [m for m in target_msgs if isinstance(m, dict) and m.get("role") == "assistant"]
    if not assistant_msgs:
        return
    pending_rows = list(
        ProviderOutboundMessage.objects.select_for_update()
        .filter(conversation=conv)
        .exclude(delivery_status__in=list(DELIVERED_STATUSES | FAILED_STATUSES))
    )
    for out_row in pending_rows:
        expected = normalize_rendered_text(out_row.rendered_body)
        matches = []
        for m in assistant_msgs:
            m_wamid = str(m.get("message_id") or "").strip()
            if out_row.provider_message_id and m_wamid == out_row.provider_message_id:
                matches = [m]
                break
            m_ts = parse_kipps_timestamp(m.get("created_at"))
            if m_ts is not None and m_ts < out_row.created_at - timedelta(seconds=10):
                continue
            if normalize_rendered_text(m.get("content")) == expected:
                matches.append(m)
        if len(matches) != 1:
            continue
        matched = matches[0]
        raw_status = str(matched.get("delivery_status") or "").lower()
        actual_body = normalize_rendered_text(matched.get("content"))
        m_wamid = str(matched.get("message_id") or out_row.provider_message_id or "").strip()
        out_row.provider_message_id = m_wamid[:160]
        if isinstance(matched.get("id"), int):
            out_row.provider_record_id = matched["id"]
        out_row.provider_content = actual_body
        out_row.delivery_status = raw_status or out_row.delivery_status
        out_row.error_message = str(matched.get("error_message") or "")
        sent_ts = parse_kipps_timestamp(matched.get("sent_at")) or parse_kipps_timestamp(matched.get("created_at"))
        if sent_ts is not None:
            out_row.sent_at = sent_ts
        if raw_status in DELIVERED_STATUSES and actual_body == expected:
            deliv_ts = parse_kipps_timestamp(matched.get("delivered_at"))
            if deliv_ts is None:
                # Q0 observation: Kipps sometimes omits delivered_at on "read" receipts;
                # fall back to sent/created timestamp so replies after delivery remain ordered.
                deliv_ts = sent_ts or parse_kipps_timestamp(matched.get("seen_at")) or now
            out_row.delivered_at = deliv_ts
        out_row.save(update_fields=[
            "provider_message_id", "provider_record_id", "provider_content",
            "delivery_status", "error_message", "sent_at", "delivered_at",
        ])


def find_verified_live_confirmation(conv, *, reference, after_record_id, after_time, now=None):
    """Find an unambiguous, unconsumed customer inbound message in ``conv``
    matching ``CONFIRM <reference>`` strictly after ``after_record_id`` and
    ``after_time``, with zero subsequent customer STOP or decline.
    Never assumes the latest message is the triggering message."""
    now = now or timezone.now()
    rows = list(
        ProviderInboundMessage.objects.filter(
            conversation=conv,
            provider_record_id__gt=after_record_id,
            received_at__gt=after_time,
            received_at__lte=now,
        ).order_by("provider_record_id")
    )
    matches = [r for r in rows if r.consumed_action == "" and confirm_text_ok(r.text, reference)]
    if not matches:
        return None, "no_matching_confirmation"
    if len(matches) > 1:
        return None, "ambiguous_multiple_confirmations"
    chosen = matches[0]
    later = [r for r in rows if r.provider_record_id > chosen.provider_record_id]
    if any(stop_intent.classify(r.text) in (stop_intent.OPT_OUT, stop_intent.DECLINE) for r in later):
        return None, "withdrawn_by_later_stop_or_decline"
    return chosen, None


def resolve_live_source_event(conv, deal, *, requirements_supplied, now=None):
    """Server-side authoritative inbound event selection for live ``find_alternatives``.
    Ignores any model-supplied event reference."""
    now = now or timezone.now()
    latest_brief = deal.requirement_sets.order_by("-revision").first()
    if (latest_brief is not None and latest_brief.status == "proposed"
            and latest_brief.live_presented_message_id is not None
            and latest_brief.presentation_watermark is not None
            and latest_brief.presented_at is not None and latest_brief.reference):
        matched, _reason = find_verified_live_confirmation(
            conv,
            reference=latest_brief.reference,
            after_record_id=latest_brief.presentation_watermark,
            after_time=latest_brief.presented_at,
            now=now,
        )
        if matched is not None:
            return matched
    qs = ProviderInboundMessage.objects.filter(
        conversation=conv, received_at__lte=now
    ).order_by("-provider_record_id")
    for row in qs:
        if row.consumed_action:
            continue
        if stop_intent.classify(row.text) in (stop_intent.OPT_OUT, stop_intent.DECLINE):
            continue
        return row
    return qs.first()


def resolve_live_confirmation_event(conv, deal, *, offer_ref, now=None):
    """Server-side authoritative inbound event selection for live ``confirm_order``.
    Ignores any model-supplied customer_event_ref."""
    from ..models import Order

    now = now or timezone.now()
    existing_order = Order.objects.select_related("quote", "live_acceptance_event").filter(deal=deal).first()
    if (existing_order is not None and existing_order.quote.reference == offer_ref
            and existing_order.live_acceptance_event_id is not None):
        return existing_order.live_acceptance_event, None
    quote = Quote.objects.filter(deal=deal, reference=offer_ref).first()
    if quote is None:
        return None, "quote_missing"
    if (quote.live_presented_message_id is None or quote.presentation_watermark is None
            or quote.presented_at is None):
        return None, "not_presented"
    return find_verified_live_confirmation(
        conv,
        reference=quote.reference,
        after_record_id=quote.presentation_watermark,
        after_time=quote.presented_at,
        now=now,
    )


def honor_pending_live_stops(customer, now):
    """Caller holds customer lock. Applies any unconsumed live STOP messages."""
    applied = []
    pending = ProviderInboundMessage.objects.select_for_update(of=("self",)).filter(
        conversation__customer_id=customer.pk, consumed_action=""
    ).order_by("provider_record_id")
    for row in pending:
        if stop_intent.classify(row.text) != stop_intent.OPT_OUT:
            continue
        dispatch.record_opt_out(
            customer.pk,
            source="customer_inbound",
            evidence_ref=f"kipps:{row.provider_record_id}",
            now=now,
            is_simulated=False,
        )
        row.consumed_action, row.consumed_at = stop_intent.OPT_OUT, now
        row.save(update_fields=["consumed_action", "consumed_at"])
        applied.append(row.provider_message_id)
    if applied:
        customer.refresh_from_db()
    return applied


def honor_pending_live_declines(customer, deal, now):
    """Caller holds customer -> deal locks. Applies any unconsumed live deal declines."""
    conv = ProviderConversation.objects.filter(deal_id=deal.pk).first()
    if conv is None:
        return []
    applied = []
    pending = ProviderInboundMessage.objects.select_for_update(of=("self",)).filter(
        conversation=conv, consumed_action=""
    ).order_by("provider_record_id")
    for row in pending:
        if stop_intent.classify(row.text) != stop_intent.DECLINE:
            continue
        dispatch.record_decline(
            deal.pk,
            source="customer_inbound",
            evidence_ref=f"kipps:{row.provider_record_id}",
            now=now,
            is_simulated=False,
        )
        row.consumed_action, row.consumed_at = stop_intent.DECLINE, now
        row.save(update_fields=["consumed_action", "consumed_at"])
        applied.append(row.provider_message_id)
    if applied:
        deal.refresh_from_db()
    return applied


def has_pending_live_stop(customer):
    """Read-only check for any unconsumed live ProviderInboundMessage STOP
    instruction for this customer, reusing the single authoritative
    ``stop_intent.classify`` classifier."""
    rows = ProviderInboundMessage.objects.filter(
        conversation__customer_id=customer.pk, consumed_action=""
    ).only("text")
    return any(stop_intent.classify(r.text) == stop_intent.OPT_OUT for r in rows)


def has_live_stop_exempt(conv):
    """Read-only rate-limit exemption when the customer sent a genuine live STOP."""
    rows = ProviderInboundMessage.objects.filter(conversation=conv).order_by("-provider_record_id")[:10]
    return any(stop_intent.classify(r.text) == stop_intent.OPT_OUT for r in rows)


def close_live_recovery(conv, *, requested_kind, correlation_id="", now=None):
    """Server-side authoritative live ``close_recovery`` over authenticated
    ProviderInboundMessage rows (ignores model-supplied event refs).
    Preserves STOP precedence over decline and D-07 deal-only decline."""
    if requested_kind not in stop_intent.KINDS:
        raise ValueError("invalid close_recovery request")
    now = now or timezone.now()
    refusal, outcome = None, None
    with transaction.atomic():
        customer = Customer.objects.select_for_update().get(pk=conv.customer_id)
        deal = Deal.objects.select_for_update().get(pk=conv.deal_id)
        rows = list(
            ProviderInboundMessage.objects.select_for_update(of=("self",))
            .filter(conversation=conv)
            .order_by("-provider_record_id")
        )
        unconsumed_stop = next(
            (r for r in rows if r.consumed_action == "" and stop_intent.classify(r.text) == stop_intent.OPT_OUT),
            None,
        )
        replayed_stop = next(
            (r for r in rows if r.consumed_action == stop_intent.OPT_OUT),
            None,
        )
        unconsumed_decline = next(
            (r for r in rows if r.consumed_action == "" and stop_intent.classify(r.text) == stop_intent.DECLINE),
            None,
        )
        replayed_decline = next(
            (r for r in rows if r.consumed_action == stop_intent.DECLINE),
            None,
        )
        if unconsumed_stop is not None:
            dispatch.record_opt_out(
                customer.pk,
                source="customer_inbound",
                evidence_ref=f"kipps:{unconsumed_stop.provider_record_id}",
                now=now,
                correlation_id=correlation_id,
                is_simulated=False,
            )
            unconsumed_stop.consumed_action, unconsumed_stop.consumed_at = stop_intent.OPT_OUT, now
            unconsumed_stop.save(update_fields=["consumed_action", "consumed_at"])
            customer.refresh_from_db()
            deal.refresh_from_db()
            data = {
                "customer_suppressed": customer.opted_out_at is not None,
                "deal_status": deal.status,
                "replayed": False,
            }
            if requested_kind == stop_intent.OPT_OUT:
                outcome = ("OPTED_OUT", data)
            else:
                refusal = stop_intent.StopRefused(
                    409, "ACTION_MISMATCH", dict(data, evidence_action=stop_intent.OPT_OUT, stop_honored=True)
                )
        elif replayed_stop is not None and (
            requested_kind == stop_intent.OPT_OUT
            or (unconsumed_decline is None and (replayed_decline is None or replayed_stop.provider_record_id > replayed_decline.provider_record_id))
        ):
            deal.refresh_from_db()
            data = {
                "customer_suppressed": customer.opted_out_at is not None,
                "deal_status": deal.status,
                "replayed": True,
            }
            if requested_kind == stop_intent.OPT_OUT:
                outcome = ("OPTED_OUT", data)
            else:
                refusal = stop_intent.StopRefused(
                    409, "ACTION_MISMATCH", dict(data, evidence_action=stop_intent.OPT_OUT, stop_honored=True)
                )
        elif unconsumed_decline is not None:
            if requested_kind != stop_intent.DECLINE:
                refusal = stop_intent.StopRefused(409, "ACTION_MISMATCH", {"evidence_action": stop_intent.DECLINE})
            else:
                dispatch.record_decline(
                    deal.pk,
                    source="customer_inbound",
                    evidence_ref=f"kipps:{unconsumed_decline.provider_record_id}",
                    now=now,
                    correlation_id=correlation_id,
                    is_simulated=False,
                )
                unconsumed_decline.consumed_action, unconsumed_decline.consumed_at = stop_intent.DECLINE, now
                unconsumed_decline.save(update_fields=["consumed_action", "consumed_at"])
                deal.refresh_from_db()
                outcome = ("OK", {"deal_status": deal.status, "replayed": False})
        elif replayed_decline is not None:
            if requested_kind != stop_intent.DECLINE:
                refusal = stop_intent.StopRefused(409, "ACTION_MISMATCH", {"evidence_action": stop_intent.DECLINE})
            else:
                deal.refresh_from_db()
                outcome = ("OK", {"deal_status": deal.status, "replayed": True})
        else:
            refusal = stop_intent.StopRefused(422, "NOT_A_STOP_INSTRUCTION")
    if refusal is not None:
        raise refusal
    return outcome

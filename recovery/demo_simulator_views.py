"""Demo-only Simulated Customer Console (Stage 8C.2).

Strictly isolated to DEALRESCUE_ENV == "demo" with LIVE_MODE_ENABLED == False.
Returns HTTP 404 in dev/test or whenever live mode is enabled, and is never
mounted on config.urls_kipps_public.

Every commercial state transition executes strictly through the existing
authoritative backend services (dispatch, stop_intent, quoting, presentation,
orders) using SimulatedTransport. Never writes commercial state directly and
never imitates live WhatsApp provider evidence.
"""
import uuid

from django.conf import settings
from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone

from . import dashboard_queries as dq
from .auth import retailer_staff_required
from .models import (
    Deal, DeliveryAddress, EscalationCase, EscalationReason, Order, QualificationRun, Quote,
    QuoteCandidate, QuoteRequirements, SimulatedConversation, SimulatedInboundMessage, SimulatedMessage,
)
from .providers.simulated import SimulatedTransport
from .services import dispatch, escalation, orders, presentation, quoting, stop_intent
from .services.errors import ApiRefused
from .views import _readonly_current_evaluation


def _ensure_demo_only():
    if settings.DEALRESCUE_ENV != "demo" or settings.LIVE_MODE_ENABLED:
        raise Http404("Simulated customer console is available only in the isolated demo environment.")


def _new_event_ref():
    return f"SIM-EV-{uuid.uuid4().hex[:10].upper()}"


def _handle_post(request, deal):
    if not request.user.has_perm("recovery.change_deal"):
        raise PermissionDenied("change_deal permission is required to execute simulated demo actions.")

    action = (request.POST.get("action") or "").strip()
    transport = SimulatedTransport()
    now = timezone.now()

    if action == "run_outreach":
        dispatch.run_cycle(transport=transport, now=now)
        deal.refresh_from_db()
        if SimulatedConversation.objects.filter(deal=deal).exists():
            messages.success(
                request,
                f"SIMULATED outreach executed via dispatch.run_cycle: {deal.reference} is now {deal.get_status_display()}.",
            )
        else:
            ok, reason = dispatch.eligibility(deal, now)
            messages.warning(
                request,
                f"No outreach authorized for {deal.reference} (eligible={ok}, reason={reason}).",
            )
        return

    conv = SimulatedConversation.objects.filter(deal=deal).first()
    if conv is None:
        messages.error(request, "No simulated conversation exists yet. Execute Step 1 (Recovery Outreach) first.")
        return

    if action == "propose_requirements":
        customer_text = (request.POST.get("customer_message") or "").strip()[:500]
        if not customer_text:
            messages.error(request, "Enter a customer message before proposing requirements.")
            return
        fulfilment = (request.POST.get("fulfilment") or "delivery").strip()
        req = {"fulfilment": fulfilment}
        budget_raw = (request.POST.get("budget_rupees") or "").strip()
        if budget_raw:
            try:
                req["budget_paise"] = int(budget_raw) * 100
                req["budget_includes_delivery"] = fulfilment == "delivery"
            except ValueError:
                messages.error(request, "Budget must be a whole number in rupees (e.g. 54000).")
                return
        ram_raw = (request.POST.get("min_ram_gb") or "").strip()
        if ram_raw:
            try:
                req["min_ram_gb"] = int(ram_raw)
            except ValueError:
                messages.error(request, "Minimum RAM must be a whole integer (e.g. 16).")
                return
        ssd_raw = (request.POST.get("min_storage_gb") or "").strip()
        if ssd_raw:
            try:
                req["min_storage_gb"] = int(ssd_raw)
            except ValueError:
                messages.error(request, "Minimum storage must be a whole integer (e.g. 500).")
                return
        pin = (request.POST.get("destination_pin") or "").strip()
        if fulfilment == "delivery" and pin:
            req["destination_pin"] = pin
        if request.POST.get("owned_monitor"):
            req["owned_roles"] = ["monitor"]

        ev = stop_intent.receive_inbound(conv, reference=_new_event_ref(), author="customer", text=customer_text, now=now)
        try:
            code, data = quoting.find_alternatives(
                deal.pk, requirements=req, source_event_ref=ev.reference, now=now, transport=transport,
            )
            messages.success(
                request,
                f"Backend returned {code}: requirement brief {data.get('brief_ref', '')} presented via SIMULATED message. Customer must reply CONFIRM {data.get('brief_ref', '')}.",
            )
        except (quoting.RequirementsInvalid, ApiRefused) as exc:
            messages.error(request, f"Requirement proposal refused: {exc}")
        return

    if action == "confirm_brief":
        confirm_text = (request.POST.get("confirm_text") or "").strip()[:500]
        if not confirm_text:
            messages.error(request, "Enter the customer confirmation message (e.g. CONFIRM BR-...).")
            return
        ev = stop_intent.receive_inbound(conv, reference=_new_event_ref(), author="customer", text=confirm_text, now=now)
        try:
            code, data = quoting.find_alternatives(
                deal.pk, requirements=None, source_event_ref=ev.reference, now=now, transport=transport,
            )
            if code == "OK":
                n_cand = len(data.get("candidates") or [])
                messages.success(
                    request,
                    f"Requirement brief confirmed and optimization completed ({code}): {n_cand} feasible verified configuration(s) ranked.",
                )
            else:
                messages.warning(
                    request,
                    f"Backend returned {code}: explicit CONFIRM <brief_ref> is required before optimization runs.",
                )
        except (quoting.RequirementsInvalid, ApiRefused) as exc:
            messages.error(request, f"Confirmation / optimization refused: {exc}")
        return

    if action == "create_present_offer":
        cand_ref = (request.POST.get("candidate_ref") or "").strip()
        if not cand_ref:
            messages.error(request, "Select a ranked candidate reference first.")
            return
        try:
            _code, quote = quoting.create_revised_quote(deal.pk, candidate_ref=cand_ref, now=now)
            p_code, quote = presentation.present_quote(quote.pk, now=now, transport=transport)
            messages.success(
                request,
                f"Immutable revised quotation {quote.reference} created and presented ({p_code}). Customer must reply CONFIRM {quote.reference}.",
            )
        except ApiRefused as exc:
            messages.error(request, f"Quotation creation/presentation refused ({exc.code}).")
        return

    if action == "request_discount":
        discount_text = (request.POST.get("discount_message") or "").strip()[:500]
        if not discount_text:
            messages.error(request, "Enter a customer concession request message before escalating.")
            return
        constraints = {}
        req_budget_raw = (request.POST.get("requested_budget_rupees") or "").strip()
        if req_budget_raw:
            try:
                constraints["budget_paise"] = int(req_budget_raw) * 100
            except ValueError:
                messages.error(request, "Requested target budget must be a whole number in rupees.")
                return
        stop_intent.receive_inbound(conv, reference=_new_event_ref(), author="customer", text=discount_text, now=now)
        try:
            case, _created = escalation.escalate(
                deal.pk,
                reason=EscalationReason.PRICE_CONCESSION,
                summary=discount_text[:280],
                constraints=constraints,
                source="agent_function",
                now=now,
                transport=transport,
                is_simulated=True,
            )
            messages.warning(
                request,
                f"No autonomous discount created. Escalation case {case.reference} opened (automation paused; handoff status: {case.get_handoff_status_display()}). Review in Retailer Action Inbox or approve a line discount in Admin.",
            )
        except ApiRefused as exc:
            messages.error(request, f"Escalation refused ({exc.code}).")
        return

    if action == "confirm_order":
        confirm_text = (request.POST.get("confirm_text") or "").strip()[:500]
        if not confirm_text:
            messages.error(request, "Enter the exact quotation acceptance text (e.g. CONFIRM Q-...).")
            return
        focus = (
            Quote.objects.filter(deal=deal, status=Quote.Status.PRESENTED)
            .order_by("-version")
            .first()
        )
        if focus is None:
            messages.error(request, "No currently presented quotation exists to confirm.")
            return
        ev = stop_intent.receive_inbound(conv, reference=_new_event_ref(), author="customer", text=confirm_text, now=now)
        try:
            code, data = orders.confirm_order(
                deal.pk, offer_ref=focus.reference, customer_event_ref=ev.reference, now=now,
            )
            messages.success(
                request,
                f"Backend returned {code}: order {data.get('order_ref')} created (Payment pending · not revenue) and stock reserved atomically.",
            )
        except ApiRefused as exc:
            messages.error(
                request,
                f"Order confirmation refused ({exc.code}): exact CONFIRM {focus.reference} is required.",
            )
        return

    if action == "replay_confirm":
        order = Order.objects.select_related("quote", "acceptance_event").filter(deal=deal).first()
        if order is None or order.acceptance_event_id is None:
            messages.error(request, "No confirmed simulated order exists yet to replay.")
            return
        try:
            code, data = orders.confirm_order(
                deal.pk, offer_ref=order.quote.reference, customer_event_ref=order.acceptance_event.reference, now=now,
            )
            messages.success(
                request,
                f"Idempotent replay returned {code} for existing order {data.get('order_ref')} — 0 duplicate orders and 0 duplicate reservations created.",
            )
        except ApiRefused as exc:
            messages.error(request, f"Replay refused ({exc.code}).")
        return

    messages.error(request, f"Unsupported simulator action: {action!r}.")


def demo_simulator(request, reference):
    """Demo-only Simulated Customer Console."""
    _ensure_demo_only()
    return _demo_simulator_authed(request, reference)


@retailer_staff_required
def _demo_simulator_authed(request, reference):
    deal = get_object_or_404(Deal.objects.select_related("customer"), reference=reference)
    if request.method == "POST":
        _handle_post(request, deal)
        return redirect("recovery:demo_simulator", reference=deal.reference)

    now = timezone.now()
    orig_quote = Quote.objects.filter(deal=deal, kind=Quote.Kind.ORIGINAL).first()
    revised_quotes = list(
        Quote.objects.select_related("candidate__configuration")
        .filter(deal=deal, kind=Quote.Kind.REVISED)
        .order_by("-version")
    )
    focus_quote = next(
        (q for q in revised_quotes if q.status in (Quote.Status.ACCEPTED, Quote.Status.PRESENTED)),
        revised_quotes[0] if revised_quotes else None,
    )
    latest_req = QuoteRequirements.objects.filter(deal=deal).order_by("-revision").first()
    confirmed_req = QuoteRequirements.objects.filter(deal=deal, status="confirmed").order_by("-revision").first()
    candidates = list(
        QuoteCandidate.objects.select_related("configuration")
        .filter(deal=deal)
        .order_by("-requirements__revision", "rank", "reference")[:10]
    )
    candidate_rows = []
    for cand in candidates:
        exp = cand.explanation or {}
        candidate_rows.append({
            "candidate": cand,
            "config_label": exp.get("configuration") or cand.configuration.label,
            "savings_paise": exp.get("savings_vs_previous_paise"),
            "evidence_ref": exp.get("evidence_reference") or cand.configuration.evidence_reference,
            "is_synthetic": any(it.product.is_synthetic for it in cand.configuration.items.select_related("product")),
        })

    order = Order.objects.select_related("quote", "reservation").filter(deal=deal).first()
    order_holds = (
        ", ".join(
            "%s×%d" % (l.product.sku, l.quantity)
            for l in order.reservation.lines.select_related("product").order_by("product__sku")
        )
        if order else ""
    )
    conv = SimulatedConversation.objects.filter(deal=deal).first()
    timeline = []
    if conv is not None:
        for m in SimulatedMessage.objects.filter(conversation=conv):
            timeline.append({
                "ts": m.created_at,
                "direction": "outbound",
                "ref": m.provider_message_id,
                "label": f"DealRescue ({m.template})",
                "body": m.body,
                "status": m.delivery,
            })
        for m in SimulatedInboundMessage.objects.filter(conversation=conv):
            timeline.append({
                "ts": m.received_at,
                "direction": "inbound",
                "ref": m.reference,
                "label": f"SIMULATED CUSTOMER ({deal.customer.masked_phone})",
                "body": m.text,
                "status": m.consumed_action or "recorded",
            })
        timeline.sort(key=lambda x: (x["ts"], 0 if x["direction"] == "outbound" else 1))

    active_addr = (
        DeliveryAddress.objects.filter(customer=deal.customer, active=True)
        .order_by("-verified_at", "-id")
        .first()
    )
    current_eval, _note = _readonly_current_evaluation(deal, orig_quote, confirmed_req, now)
    ok, reason = dispatch.eligibility(deal, now)
    open_case = EscalationCase.objects.filter(deal=deal, status=EscalationCase.Status.OPEN).first()
    active_run = QualificationRun.objects.select_related("deal").filter(
        status=QualificationRun.Status.OPEN, environment=settings.DEALRESCUE_ENV
    ).first()

    return render(request, "recovery/demo_simulator.html", {
        "active_nav": "pipeline",
        "sidebar_counts": dq.sidebar_counts(),
        "now": now,
        "env": settings.DEALRESCUE_ENV,
        "live_enabled": settings.LIVE_MODE_ENABLED,
        "automation_enabled": dispatch.automation_enabled(),
        "active_run": active_run,
        "deal": deal,
        "orig_quote": orig_quote,
        "focus_quote": focus_quote,
        "discount_source_quote": focus_quote or orig_quote,
        "has_synthetic_candidate": any(c["is_synthetic"] for c in candidate_rows),
        "latest_req": latest_req,
        "confirmed_req": confirmed_req,
        "candidate_rows": candidate_rows,
        "current_eval": current_eval,
        "order": order,
        "order_holds": order_holds,
        "conv": conv,
        "timeline": timeline,
        "eligible": ok,
        "eligibility_reason": reason,
        "open_case": open_case,
        "default_pin": active_addr.pin_code if active_addr else "560001",
        "can_operate": request.user.has_perm("recovery.change_deal"),
    })

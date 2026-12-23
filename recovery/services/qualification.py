"""Restricted live qualification controls (integrity cycle, F25; design
"Live execution controls" and "Durable authority").

A run is opened by staff with the ``operate_qualification`` permission,
scoped to environment, tested revision, provider account, sender,
conversation and one deal, with prerequisite evidence and a UTC expiry;
it is closed on proof or failure. ``live_problem`` is evaluated inside the
order transaction, after locking the run row (first in the lock order).
Default after restart is the persisted state; a missing or inconsistent
run is a refusal. Live mode is a hard-coded ``False`` and M1-K is blocked,
so no live mutation can pass today, whatever the run says.

Quarantine (release closure, §6): runs cannot be opened while live mode is
off, and the live gate refuses every request whose presentation and
acceptance evidence is simulated, which is all evidence that exists: no
qualified live provider evidence model exists until M1-K. Remaining
external work: qualify the provider's authenticated customer identity,
delivery receipts, inbound event identity and native pause, then add a
live evidence model and make ``live_problem`` accept only that.

Lock order: QualificationRun -> Customer -> Deal -> ...
"""
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from ..models import Deal, QualificationRun
from .errors import ApiRefused
from .events import record_event

MAX_RUN = timedelta(hours=2)


class QualificationRefused(Exception):
    pass


def open_run(*, deal_id, operator, revision, provider_account, sender, prerequisite_evidence, expires_at,
             conversation_ref="", now=None):
    now = now or timezone.now()
    if not settings.LIVE_MODE_ENABLED:
        raise QualificationRefused("live provider qualification is externally blocked (M1-K) and live mode is "
                                   "disabled: no run can be opened")
    if not (operator or "").strip() or not (prerequisite_evidence or "").strip():
        raise QualificationRefused("operator and prerequisite evidence are required")
    if expires_at <= now or expires_at - now > MAX_RUN:
        raise QualificationRefused("expiry must be in the future and at most %s ahead" % MAX_RUN)
    with transaction.atomic():
        if QualificationRun.objects.select_for_update().filter(status="open").exists():
            raise QualificationRefused("another qualification run is open; close it first")
        deal = Deal.objects.get(pk=deal_id)
        run = QualificationRun.objects.create(
            environment=settings.DEALRESCUE_ENV, revision=revision[:40], provider_account=provider_account[:80],
            sender=sender[:40], conversation_ref=conversation_ref[:80], deal=deal,
            prerequisite_evidence=prerequisite_evidence[:400], operator=operator[:120], started_at=now,
            expires_at=expires_at)
        record_event("qualification.opened", deal=deal, source="staff", now=now,
                     detail={"run": run.pk, "operator": operator[:120], "expires_at": expires_at.isoformat()})
    return run


def close_run(run_id, *, actor, reason, now=None):
    now = now or timezone.now()
    if not (reason or "").strip():
        raise QualificationRefused("a close reason is required")
    with transaction.atomic():
        run = QualificationRun.objects.select_for_update().get(pk=run_id)
        if run.status == QualificationRun.Status.CLOSED:
            return run
        run.status, run.closed_at, run.close_reason = QualificationRun.Status.CLOSED, now, reason[:200]
        run.save(update_fields=["status", "closed_at", "close_reason"])
        record_event("qualification.closed", deal=run.deal, source="staff", now=now,
                     detail={"run": run.pk, "by": actor, "reason": reason[:200]})
    return run


def active_run_for_deal(deal_id, now):
    """Return the open, unexpired QualificationRun matching ``deal_id`` and
    current environment when ``LIVE_MODE_ENABLED`` is True, else None."""
    if not settings.LIVE_MODE_ENABLED:
        return None
    run = QualificationRun.objects.filter(
        status=QualificationRun.Status.OPEN,
        environment=settings.DEALRESCUE_ENV,
        deal_id=deal_id,
    ).first()
    if run is None or now >= run.expires_at:
        return None
    return run


def live_problem(deal_id, now, *, quote=None, live_event=None):
    """Caller is inside the order transaction (before locking the customer, or
    re-checked after locking quote & live_event). Returns an ApiRefused or None.

    Simulated presentation and simulated acceptance evidence NEVER pass this
    gate — only genuine ProviderOutboundMessage + ProviderInboundMessage bound
    to the exact open QualificationRun's account, sender, agent, and customer.
    """
    if not settings.LIVE_MODE_ENABLED:
        return ApiRefused(403, "LIVE_NOT_AUTHORIZED", {"reason": "live mode is disabled"})
    run = QualificationRun.objects.select_for_update().filter(status="open").first()
    if run is None:
        return ApiRefused(403, "LIVE_NOT_AUTHORIZED", {"reason": "no open qualification run"})
    if run.deal_id != deal_id or run.environment != settings.DEALRESCUE_ENV:
        return ApiRefused(403, "LIVE_NOT_AUTHORIZED", {"reason": "outside the qualification scope"})
    if now >= run.expires_at:
        return ApiRefused(403, "LIVE_NOT_AUTHORIZED", {"reason": "qualification run expired"})
    if quote is None or live_event is None or quote.live_presented_message_id is None:
        return ApiRefused(403, "LIVE_NOT_AUTHORIZED", {"reason": "only simulated evidence exists; live provider "
                                                                 "evidence is not qualified (M1-K)"})
    from .kipps_evidence import normalize_phone, parse_run_conversation_scope

    agent_uuid, expected_customer = parse_run_conversation_scope(run)
    expected_sender = normalize_phone(run.sender)
    out_conv = quote.live_presented_message.conversation
    in_conv = live_event.conversation
    if (out_conv.pk != in_conv.pk or out_conv.deal_id != deal_id
            or out_conv.provider_account != run.provider_account
            or out_conv.agent_id != agent_uuid
            or normalize_phone(out_conv.business_number) != expected_sender
            or normalize_phone(out_conv.customer_phone) != expected_customer):
        return ApiRefused(403, "LIVE_NOT_AUTHORIZED", {"reason": "live evidence outside qualification scope"})
    return None

"""Recovery eligibility, claiming, dispatch and reconciliation (M2).

Lock order shared with escalation and opt-out:
    RecoveryControl -> Customer -> Deal -> RecoveryAttempt -> EscalationCase
Every provider call happens outside any database transaction. The protocol
per attempt is:
  tx1 claim:   authorize (state=authorized), deal -> recovery_active
  tx2 start:   recheck consent / deal / expiry under locks, state=sending
  network:     transport.send_initial_outreach
  tx3 result:  provider_accepted | provider_rejected | uncertain
An attempt in "sending" whose outcome was never recorded (crash) becomes
"uncertain" after SEND_STALE_SECONDS and is only reconciled by lookup. It is
never sent again. Once tx2 commits, the message may be in flight; a later
opt-out cannot recall it (disclosed in-flight boundary).
"""
import uuid
from datetime import timedelta
from zoneinfo import ZoneInfo

from django.conf import settings
from django.db import connection, transaction
from django.db.models import Exists, OuterRef
from django.utils import timezone

from ..models import (
    AttemptState, ConsentRecord, Customer, Deal, DealStatus, DeliveryStatus, EscalationReason, Quote,
    RecoveryAttempt, RecoveryControl,
)
from ..providers import OutreachMessage, ProviderUnavailable, SendResult, get_transport
from ._hooks import checkpoint
from .events import record_event

TEMPLATE = "dealrescue_initial_recovery_v1"
LIVE_OUTREACH_TEMPLATE = "dealrescue_recovery_outreach_v1"
_IST = ZoneInfo("Asia/Kolkata")
OPEN_DEAL_STATUSES = (DealStatus.ISSUED, DealStatus.RECOVERY_ACTIVE)


def _cfg(key):
    return settings.RECOVERY[key]


def _decision_time(now):
    """Authoritative decision time, read after the relevant row locks are held.
    Preserves deterministic datetime or callable injection in tests."""
    if callable(now):
        return now()
    return now or timezone.now()


def _lock_control():
    with connection.cursor() as cur:
        cur.execute("INSERT INTO recovery_recoverycontrol (id, automation_enabled, updated_at) "
                    "VALUES (1, true, now()) ON CONFLICT (id) DO NOTHING")
    return RecoveryControl.objects.select_for_update().get(id=1)


def automation_enabled():
    control = RecoveryControl.objects.filter(id=1).first()
    return control is None or control.automation_enabled


def eligibility(deal, now, customer=None):
    """(eligible, reason). Callers that authorize must hold the customer and
    deal locks and pass the locked customer."""
    if deal.status != DealStatus.ISSUED:
        return False, "status_%s" % deal.status
    if RecoveryAttempt.objects.filter(deal_id=deal.pk).exists():
        return False, "already_attempted"
    quote = Quote.objects.filter(deal_id=deal.pk, kind=Quote.Kind.ORIGINAL).first()
    if quote is None:
        return False, "no_quote"
    if not quote.is_valid_at(now):
        return False, "quote_expired"
    if now < deal.last_activity_at + timedelta(seconds=_cfg("IDLE_SECONDS")):
        return False, "not_idle"
    customer = customer or Customer.objects.get(pk=deal.customer_id)
    if customer.opted_out_at is not None:
        return False, "opted_out"
    if customer.opted_in_at is None:
        return False, "no_consent"
    from .stop_intent import unresolved_stop  # late import: stop_intent uses this module

    if unresolved_stop(customer):
        return False, "stop_pending_review"
    if Deal.objects.filter(customer_id=deal.customer_id, status=DealStatus.RECOVERY_ACTIVE).exclude(pk=deal.pk).exists():
        return False, "other_active_recovery"
    return True, "eligible"


def due_at(deal):
    return deal.last_activity_at + timedelta(seconds=_cfg("IDLE_SECONDS"))


def _candidates(now, limit):
    """Unlocked pre-filter; every row is rechecked under locks."""
    return list(
        Deal.objects.filter(
            status=DealStatus.ISSUED,
            last_activity_at__lte=now - timedelta(seconds=_cfg("IDLE_SECONDS")),
            quotes__kind=Quote.Kind.ORIGINAL, quotes__expires_at__gt=now,
            customer__opted_in_at__isnull=False, customer__opted_out_at__isnull=True,
        ).exclude(Exists(RecoveryAttempt.objects.filter(deal=OuterRef("pk"))))
        .order_by("last_activity_at", "id").values_list("id", "customer_id")[:limit]
    )


def claim_due_deals(now=None, transport=None):
    """tx1: authorize at most BATCH_SIZE initial outreaches, never exceeding
    MAX_ACTIVE active recoveries or one active recovery per customer. The
    control-row lock serializes competing workers."""
    scan_now = _decision_time(now)
    transport = transport or get_transport()
    claimed = []
    with transaction.atomic():
        control = _lock_control()
        checkpoint("claim.control_locked")
        if not control.automation_enabled:
            return []
        active = Deal.objects.filter(status=DealStatus.RECOVERY_ACTIVE).count()
        capacity = min(_cfg("BATCH_SIZE"), _cfg("MAX_ACTIVE") - active)
        if capacity <= 0:
            return []
        for deal_id, customer_id in _candidates(scan_now, capacity * 4):
            if len(claimed) >= capacity:
                break
            customer = Customer.objects.select_for_update().get(pk=customer_id)
            checkpoint("claim.customer_locked")
            deal = Deal.objects.select_for_update().get(pk=deal_id)
            decided = _decision_time(now)
            if not transport.is_simulated:
                from . import qualification

                if qualification.active_run_for_deal(deal.pk, decided) is None:
                    continue
            _honor_pending_stops(customer, decided)  # unprocessed customer STOP evidence first
            from . import kipps_evidence
            from .stop_intent import honor_pending_declines

            if kipps_evidence.honor_pending_live_stops(customer, decided):
                customer.refresh_from_db()
                deal.refresh_from_db()
            if honor_pending_declines(customer, deal, decided) or kipps_evidence.honor_pending_live_declines(
                customer, deal, decided
            ):
                deal.refresh_from_db()
            ok, _reason = eligibility(deal, decided, customer=customer)
            if not ok:
                continue
            attempt = RecoveryAttempt.objects.create(
                deal=deal, attempt_key=uuid.uuid4(), transport=transport.name,
                is_simulated=transport.is_simulated, authorized_at=decided,
            )
            deal.status = DealStatus.RECOVERY_ACTIVE
            deal.recovery_started_at = decided
            deal.save(update_fields=["status", "recovery_started_at"])
            record_event("recovery.authorized", deal=deal, customer=customer, source="worker", now=decided,
                         is_simulated=transport.is_simulated, detail={"attempt_key": str(attempt.attempt_key)})
            claimed.append(attempt)
    return claimed


def _lock_chain(attempt_id):
    """Lock customer -> deal -> attempt for an attempt (inside a transaction)."""
    deal_id, customer_id = RecoveryAttempt.objects.filter(pk=attempt_id).values_list(
        "deal_id", "deal__customer_id").get()
    customer = Customer.objects.select_for_update().get(pk=customer_id)
    deal = Deal.objects.select_for_update().get(pk=deal_id)
    attempt = RecoveryAttempt.objects.select_for_update().get(pk=attempt_id)
    return customer, deal, attempt


def _message_for(deal, customer, attempt):
    quote = Quote.objects.get(deal=deal, kind=Quote.Kind.ORIGINAL)
    if not attempt.is_simulated:
        from . import kipps_evidence

        params = kipps_evidence.outreach_template_params(deal, quote)
        body = kipps_evidence.render_template_body(LIVE_OUTREACH_TEMPLATE, params)
        return OutreachMessage(
            attempt_key=str(attempt.attempt_key), to_phone=customer.phone_e164,
            template=LIVE_OUTREACH_TEMPLATE, body=body, deal_id=deal.pk, customer_id=customer.pk,
            meta={"parameters": params},
        )
    rupees = "{:,.2f}".format(quote.total_payable_paise / 100)
    body = ("Hello from the store. Your quotation %s for INR %s is still open until %s IST. "
            "Reply to continue, ask for a person, or reply STOP to opt out."
            % (quote.reference, rupees, timezone.localtime(quote.expires_at, _IST).strftime("%d %b %H:%M")))
    return OutreachMessage(attempt_key=str(attempt.attempt_key), to_phone=customer.phone_e164, template=TEMPLATE,
                           body=body, deal_id=deal.pk, customer_id=customer.pk)


def _start_send(attempt_id, now):
    """tx2: recheck everything under locks at the authoritative decision clock;
    mark sending or cancel."""
    with transaction.atomic():
        customer, deal, attempt = _lock_chain(attempt_id)
        decided = _decision_time(now)
        if attempt.state != AttemptState.AUTHORIZED:
            return None
        from . import kipps_evidence, qualification
        from .stop_intent import honor_pending_declines, unresolved_stop

        if _honor_pending_stops(customer, decided) or kipps_evidence.honor_pending_live_stops(customer, decided):
            deal.refresh_from_db()
            attempt.refresh_from_db()
            if attempt.state != AttemptState.AUTHORIZED:
                return None  # cancelled by the opt-out
        if honor_pending_declines(customer, deal, decided) or kipps_evidence.honor_pending_live_declines(
            customer, deal, decided
        ):
            deal.refresh_from_db()
            attempt.refresh_from_db()
            if attempt.state != AttemptState.AUTHORIZED:
                return None  # cancelled by the customer decline
        if not automation_enabled():
            return None  # stays authorized; resumes when re-enabled
        stop = None
        if not attempt.is_simulated and qualification.active_run_for_deal(deal.pk, decided) is None:
            stop = "outside_qualification_run"
        elif not customer.has_outreach_consent:
            stop = "consent_withdrawn"
        elif unresolved_stop(customer):
            stop = "stop_pending_review"
        elif decided < deal.last_activity_at + timedelta(seconds=_cfg("IDLE_SECONDS")):
            stop = "customer_active"  # verified activity since authorization: not stalled any more
        elif deal.status != DealStatus.RECOVERY_ACTIVE:
            stop = "deal_%s" % deal.status
        elif not Quote.objects.get(deal=deal, kind=Quote.Kind.ORIGINAL).is_valid_at(decided):
            stop = "quote_expired"
        if stop:
            attempt.state, attempt.detail, attempt.outcome_at = AttemptState.CANCELLED, stop, decided
            attempt.save(update_fields=["state", "detail", "outcome_at"])
            record_event("recovery.cancelled", deal=deal, customer=customer, source="worker", now=decided,
                         is_simulated=attempt.is_simulated, detail={"reason": stop})
            return None
        attempt.state, attempt.send_started_at = AttemptState.SENDING, decided
        attempt.save(update_fields=["state", "send_started_at"])
        checkpoint("send.marked_sending")
        return _message_for(deal, customer, attempt)


def _escalate_locked(customer, deal, reason, summary, now):
    from .escalation import open_case_locked

    return open_case_locked(customer, deal, reason=reason, summary=summary, constraints={}, source="worker", now=now)


def _record_send_result(attempt_id, result, now):
    """tx3: record the provider outcome for an attempt we marked sending."""
    with transaction.atomic():
        customer, deal, attempt = _lock_chain(attempt_id)
        decided = _decision_time(now)
        if attempt.state not in (AttemptState.SENDING, AttemptState.UNCERTAIN):
            return attempt
        attempt.outcome_at = decided
        attempt.detail = result.detail[:200]
        if result.outcome == "accepted" and result.provider_message_id:
            attempt.state, attempt.provider_message_id = (
                AttemptState.PROVIDER_ACCEPTED, result.provider_message_id[:100]
            )
        elif result.outcome == "rejected":
            attempt.state = AttemptState.PROVIDER_REJECTED
        else:
            attempt.state = AttemptState.UNCERTAIN
        attempt.save()
        record_event("recovery.dispatch_%s" % attempt.state, deal=deal, customer=customer, source="worker", now=decided,
                     is_simulated=attempt.is_simulated, detail={"attempt_key": str(attempt.attempt_key)})
        if attempt.state == AttemptState.PROVIDER_REJECTED:
            _escalate_locked(customer, deal, EscalationReason.DISPATCH_FAILED,
                             "Initial outreach rejected by provider; review before any new authorization.", decided)
        return attempt


def dispatch_authorized(transport, now=None):
    """Send every authorized attempt exactly once (also resumes attempts whose
    worker died after authorization but before starting the send)."""
    sent = []
    ids = list(RecoveryAttempt.objects.filter(state=AttemptState.AUTHORIZED)
               .order_by("authorized_at", "id").values_list("id", flat=True))
    for attempt_id in ids:
        message = _start_send(attempt_id, now)
        if message is None:
            continue
        try:
            result = transport.send_initial_outreach(message)  # outside any transaction
        except ProviderUnavailable as exc:
            result = SendResult("rejected", detail=str(exc)[:200])
        except Exception as exc:  # noqa: BLE001 - the request may have reached the provider
            result = SendResult("uncertain", detail="transport error: %s" % exc.__class__.__name__)
        _record_send_result(attempt_id, result, now)
        sent.append(attempt_id)
    return sent


def mark_stale_sending_uncertain(now=None):
    scan_now = _decision_time(now)
    stale_delta = timedelta(seconds=_cfg("SEND_STALE_SECONDS"))
    cutoff = scan_now - stale_delta
    marked = []
    for attempt_id in RecoveryAttempt.objects.filter(state=AttemptState.SENDING, send_started_at__lte=cutoff) \
            .values_list("id", flat=True):
        with transaction.atomic():
            customer, deal, attempt = _lock_chain(attempt_id)
            decided = _decision_time(now)
            if attempt.state == AttemptState.SENDING and attempt.send_started_at <= decided - stale_delta:
                attempt.state, attempt.outcome_at = AttemptState.UNCERTAIN, decided
                attempt.detail = "send outcome not recorded (worker stopped mid-send)"
                attempt.save(update_fields=["state", "outcome_at", "detail"])
                record_event("recovery.dispatch_uncertain", deal=deal, customer=customer, source="worker", now=decided,
                             is_simulated=attempt.is_simulated, detail={"attempt_key": str(attempt.attempt_key)})
                marked.append(attempt_id)
    return marked


def lookup_allowed(count, last_lookup_at, now):
    """Shared bounded-lookup rule (outreach and offer presentation): at most
    LOOKUP_MAX lookups, spaced by LOOKUP_INTERVAL_SECONDS."""
    interval = timedelta(seconds=_cfg("LOOKUP_INTERVAL_SECONDS"))
    return count < _cfg("LOOKUP_MAX") and (last_lookup_at is None or last_lookup_at + interval <= now)


def reconcile(transport, now=None):
    """Bounded status lookups: uncertain attempts (was it sent?) and accepted
    attempts with unknown delivery. Each lookup allowance is reserved under
    the attempt's locks and committed *before* the provider call, so
    concurrent workers can never exceed LOOKUP_MAX; lookups run outside
    transactions."""
    candidates = list(RecoveryAttempt.objects.filter(
        lookup_count__lt=_cfg("LOOKUP_MAX"),
        state__in=[AttemptState.UNCERTAIN, AttemptState.PROVIDER_ACCEPTED],
    ).exclude(state=AttemptState.PROVIDER_ACCEPTED, delivery_status__in=["delivered", "failed"])
        .order_by("id").values_list("id", flat=True))
    done = []
    for attempt_id in candidates:
        key = _reserve_lookup(attempt_id, now)
        if key is None:
            continue
        try:
            found = transport.lookup(key)
        except Exception:  # noqa: BLE001 - treat as "no answer"
            found = None
        _apply_lookup(attempt_id, found, now)
        done.append(attempt_id)
    # Recover attempts whose process crashed after reserving the final lookup slot.
    stale_delta = timedelta(seconds=_cfg("SEND_STALE_SECONDS"))
    exhausted_ids = list(RecoveryAttempt.objects.filter(
        state=AttemptState.UNCERTAIN,
        lookup_count__gte=_cfg("LOOKUP_MAX"),
        deal__status__in=OPEN_DEAL_STATUSES,
    ).order_by("id").values_list("id", flat=True))
    for attempt_id in exhausted_ids:
        with transaction.atomic():
            customer, deal, attempt = _lock_chain(attempt_id)
            decided = _decision_time(now)
            if attempt.state != AttemptState.UNCERTAIN or attempt.lookup_count < _cfg("LOOKUP_MAX") \
                    or deal.status not in OPEN_DEAL_STATUSES or deal.cases.filter(status="open").exists():
                continue
            if attempt.last_lookup_at is not None and attempt.last_lookup_at > decided - stale_delta:
                continue  # final lookup may still be in flight
            _escalate_locked(customer, deal, EscalationReason.DISPATCH_UNCERTAIN,
                             "Outreach outcome still unknown after %d status lookups (final lookup interrupted)."
                             % attempt.lookup_count, decided)
            done.append(attempt_id)
    return done


def _reserve_lookup(attempt_id, now):
    with transaction.atomic():
        customer, deal, attempt = _lock_chain(attempt_id)
        decided = _decision_time(now)
        checkpoint("lookup.reserving")
        if attempt.state not in (AttemptState.UNCERTAIN, AttemptState.PROVIDER_ACCEPTED):
            return None
        if attempt.state == AttemptState.PROVIDER_ACCEPTED and attempt.delivery_status != DeliveryStatus.UNKNOWN:
            return None
        if attempt.state == AttemptState.UNCERTAIN and deal.cases.filter(status="open").exists():
            return None
        if not lookup_allowed(attempt.lookup_count, attempt.last_lookup_at, decided):
            return None
        attempt.lookup_count += 1
        attempt.last_lookup_at = decided
        attempt.save(update_fields=["lookup_count", "last_lookup_at"])
        return attempt.attempt_key


def _apply_lookup(attempt_id, found, now):
    """The allowance was reserved by _reserve_lookup (lookup_count already counts it)."""
    with transaction.atomic():
        customer, deal, attempt = _lock_chain(attempt_id)
        decided = _decision_time(now)
        if attempt.state == AttemptState.UNCERTAIN:
            if found is not None and found.found and found.provider_message_id:
                attempt.state = AttemptState.PROVIDER_ACCEPTED
                attempt.provider_message_id = found.provider_message_id[:100]
                attempt.detail = "reconciled: provider has the message"
                _apply_delivery(attempt, found, decided)
            elif found is not None and not found.found:
                attempt.state = AttemptState.NOT_SENT
                attempt.detail = "reconciled: provider has no such message"
            attempt.save()
        elif attempt.state == AttemptState.PROVIDER_ACCEPTED:
            if found is not None and found.found:
                _apply_delivery(attempt, found, decided)
            attempt.save()
        # Shared terminal disposition regardless of prior state (UNCERTAIN or PROVIDER_ACCEPTED).
        if attempt.state == AttemptState.NOT_SENT:
            record_event("recovery.dispatch_not_sent", deal=deal, customer=customer, source="worker", now=decided,
                         is_simulated=attempt.is_simulated)
            _escalate_locked(customer, deal, EscalationReason.DISPATCH_FAILED,
                             "Outreach confirmed not sent after an ambiguous outcome; review before resending.",
                             decided)
        elif attempt.delivery_status == DeliveryStatus.FAILED:
            _escalate_locked(customer, deal, EscalationReason.DELIVERY_FAILED,
                             "Provider reported delivery failure for the initial outreach.", decided)
        elif attempt.state == AttemptState.UNCERTAIN and attempt.lookup_count >= _cfg("LOOKUP_MAX"):
            _escalate_locked(customer, deal, EscalationReason.DISPATCH_UNCERTAIN,
                             "Outreach outcome still unknown after %d status lookups." % attempt.lookup_count,
                             decided)


def _apply_delivery(attempt, found, now):
    """Delivery is tracked separately from provider acceptance."""
    if found.delivery in ("delivered", "failed") and attempt.delivery_status == DeliveryStatus.UNKNOWN:
        attempt.delivery_status, attempt.delivery_at = found.delivery, now
        record_event("recovery.delivery_%s" % found.delivery, deal=attempt.deal, customer=attempt.deal.customer,
                     source="worker", now=now, is_simulated=attempt.is_simulated)


def expire_active(now=None):
    scan_now = _decision_time(now)
    expired = []
    # A deal with a live (prepared or presented) revised quotation is not
    # expired by its older original quotation (M3 integration).
    live_revised = Quote.objects.filter(deal=OuterRef("pk"), kind=Quote.Kind.REVISED,
                                        status__in=[Quote.Status.PREPARED, Quote.Status.PRESENTED],
                                        expires_at__gt=scan_now)
    ids = Deal.objects.filter(status=DealStatus.RECOVERY_ACTIVE, quotes__kind=Quote.Kind.ORIGINAL,
                              quotes__expires_at__lte=scan_now).exclude(Exists(live_revised)) \
        .values_list("id", "customer_id")
    for deal_id, customer_id in list(ids):
        with transaction.atomic():
            customer = Customer.objects.select_for_update().get(pk=customer_id)
            deal = Deal.objects.select_for_update().get(pk=deal_id)
            decided = _decision_time(now)
            if deal.status != DealStatus.RECOVERY_ACTIVE:
                continue
            if not Quote.objects.filter(deal=deal, kind=Quote.Kind.ORIGINAL, expires_at__lte=decided).exists():
                continue
            if Quote.objects.filter(deal=deal, kind=Quote.Kind.REVISED, expires_at__gt=decided,
                                    status__in=[Quote.Status.PREPARED, Quote.Status.PRESENTED]).exists():
                continue
            _close(deal, DealStatus.EXPIRED, decided, "quote_expired")
            record_event("deal.expired", deal=deal, customer=customer, source="worker", now=decided)
            expired.append(deal_id)
    return expired


def _close(deal, status, now, reason):
    deal.status, deal.closed_at = status, now
    deal.save(update_fields=["status", "closed_at"])
    RecoveryAttempt.objects.filter(deal=deal, state=AttemptState.AUTHORIZED).update(
        state=AttemptState.CANCELLED, detail=reason, outcome_at=now)


def run_cycle(transport=None, now=None):
    transport = transport or get_transport()
    from .stop_intent import reconcile_pending_stops

    return {
        # Pass ``now`` through unfrozen so each locked decision boundary reads
        # the authoritative current clock (while preserving deterministic test
        # clocks when a fixed ``now`` is supplied).
        "stops_reconciled": sum(1 for _pk, outcome in reconcile_pending_stops(now)
                                if outcome != "not_stop"),
        "stale_marked_uncertain": len(mark_stale_sending_uncertain(now)),
        "reconciled": len(reconcile(transport, now)),
        "offers_reconciled": len(_reconcile_presentations(transport, now)),
        "briefs_reconciled": len(_reconcile_briefs(transport, now)),
        "expired": len(expire_active(now)),
        "authorized": len(claim_due_deals(now, transport)),
        "sent": len(dispatch_authorized(transport, now)),
    }


class WithdrawalRefused(Exception):
    pass


def _reconcile_presentations(transport, now):
    from .presentation import reconcile_presentations

    return reconcile_presentations(transport, now)


def _reconcile_briefs(transport, now):
    from .presentation import reconcile_briefs

    return reconcile_briefs(transport, now)


def record_opt_out(customer_id, *, source, evidence_ref, decision_key="", actor="", now=None, correlation_id="",
                   is_simulated=False):
    """Customer-wide suppression. Serialized with authorization and send-start
    through the customer row lock; cancels any authorization not yet started.

    Every distinct withdrawal decision advances consent authority (a new
    opt-out record), also while already suppressed, so renewal evidence
    obtained before it is stale. ``decision_key`` is the decision's explicit
    stable identity (stored as the record's evidence_key; unique per
    customer). Under the customer lock:
      * key used by an opt-out with the same source, evidence and actor:
        exact retry, read-only (no record, event, suppression or deal change);
      * key used by anything else, including a renewal: WithdrawalRefused;
      * no key: a distinct decision. Identity is never inferred from the
        actor, the evidence text or an equal payload.
    Customer STOPs are identified by their inbound message, which is consumed
    once under the same lock before this is reached; they pass no key."""
    from ..references import valid_reference

    if decision_key and valid_reference(decision_key) is None:
        raise ValueError("invalid withdrawal decision key")
    now = now or timezone.now()
    with transaction.atomic():
        customer = Customer.objects.select_for_update().get(pk=customer_id)
        checkpoint("optout.customer_locked")
        if decision_key:
            used = ConsentRecord.objects.filter(customer=customer, evidence_key=decision_key).order_by("id").first()
            if used is not None:
                if (used.kind, used.source, used.evidence_ref, used.actor) == ("opt_out", source, evidence_ref, actor):
                    return customer  # exact retry: read-only
                raise WithdrawalRefused("decision %s was already used for a different consent decision"
                                        % decision_key)
        latest = ConsentRecord.objects.filter(customer=customer).order_by("-id").values_list("id", flat=True).first()
        already_suppressed = customer.opted_out_at is not None
        if not already_suppressed:
            customer.opted_out_at = now  # the original suppression time is kept afterwards
            customer.save(update_fields=["opted_out_at"])
        ConsentRecord.objects.create(customer=customer, kind="opt_out", source=source, evidence_ref=evidence_ref,
                                     actor=actor, recorded_at=now, evidence_key=decision_key,
                                     evidence_basis=(latest or 0) if decision_key else None)
        detail = {"evidence_ref": evidence_ref, "already_suppressed": already_suppressed}
        if decision_key:
            detail["decision_key"] = decision_key
        record_event("consent.opt_out", customer=customer, source=source, now=now,
                     correlation_id=correlation_id, is_simulated=is_simulated, detail=detail)
        for deal in Deal.objects.select_for_update().filter(customer=customer, status__in=OPEN_DEAL_STATUSES) \
                .order_by("id"):
            _close(deal, DealStatus.OPTED_OUT, now, "opted_out")
            record_event("deal.opted_out", deal=deal, customer=customer, source=source, now=now,
                         correlation_id=correlation_id, is_simulated=is_simulated)
    return customer


def _honor_pending_stops(customer, now):
    """Customer lock held. Applies unprocessed customer STOP evidence (the
    single authority in services.stop_intent) and refreshes the customer."""
    from .stop_intent import honor_pending_stops

    outcomes = honor_pending_stops(customer, now)
    if outcomes:
        customer.refresh_from_db()
    return outcomes


class RenewalRefused(Exception):
    pass


def record_consent_renewal(customer_id, *, evidence_key, expected_consent_record_id, source, evidence_ref, actor="",
                           now=None, correlation_id=""):
    """Verified renewal of outreach consent (no UI). The only path that
    removes suppression.

    ``evidence_key`` is the stable identity of this renewal evidence (unique
    per customer). ``expected_consent_record_id`` is the id of the latest
    consent record when the evidence was obtained (0 if none). Under the
    customer lock:
      * the same key with the same evidence and basis is an exact retry:
        read-only, no effect (so old evidence never clears a newer STOP);
      * the same key with anything else, or a key already used by a
        withdrawal decision, is refused (conflicting reuse);
      * a new key is accepted only if no consent record was written since
        the evidence was obtained (a newer STOP or opt-out makes it stale);
      * pending STOP evidence received before it is resolved durably.
    A non-blank evidence reference alone is not authorization."""
    from ..references import valid_reference
    from .stop_intent import resolve_pending_on_renewal

    if valid_reference(evidence_key) is None:
        raise ValueError("renewal requires a valid evidence_key")
    if not isinstance(evidence_ref, str) or not evidence_ref.strip():
        raise ValueError("renewal requires an evidence reference")
    if type(expected_consent_record_id) is not int or expected_consent_record_id < 0:
        raise ValueError("renewal requires the consent record id the evidence was obtained under")
    now = now or timezone.now()
    with transaction.atomic():
        customer = Customer.objects.select_for_update().get(pk=customer_id)
        checkpoint("renewal.customer_locked")
        # Any record kind: a key already used by a withdrawal decision is
        # conflicting reuse, never a renewal.
        existing = ConsentRecord.objects.filter(customer=customer, evidence_key=evidence_key).order_by("id").first()
        if existing is not None:
            if (existing.kind, existing.source, existing.evidence_ref, existing.evidence_basis) == (
                    "opt_in", source, evidence_ref, expected_consent_record_id):
                return customer  # exact retry: read-only
            raise RenewalRefused("renewal evidence %s was already used with different content" % evidence_key)
        latest = ConsentRecord.objects.filter(customer=customer).order_by("-id").values_list("id", flat=True).first()
        if expected_consent_record_id != (latest or 0):
            raise RenewalRefused("consent changed after the renewal evidence was obtained (expected record %s, "
                                 "latest %s); obtain fresh evidence" % (expected_consent_record_id, latest or 0))
        record = ConsentRecord.objects.create(customer=customer, kind="opt_in", source=source,
                                              evidence_ref=evidence_ref, actor=actor, recorded_at=now,
                                              evidence_key=evidence_key, evidence_basis=expected_consent_record_id)
        resolve_pending_on_renewal(customer, record, now)  # before the customer row changes
        customer.opted_out_at, customer.opted_in_at, customer.opt_in_evidence = None, now, evidence_ref[:200]
        customer.save(update_fields=["opted_out_at", "opted_in_at", "opt_in_evidence"])
        record_event("consent.opt_in", customer=customer, source=source, now=now, correlation_id=correlation_id,
                     detail={"evidence_ref": evidence_ref, "evidence_key": evidence_key, "renewal": True})
    return customer


def record_decline(deal_id, *, source, evidence_ref, now=None, correlation_id="", is_simulated=False):
    from ..models import EscalationCase, Order

    now = now or timezone.now()
    with transaction.atomic():
        customer_id = Deal.objects.values_list("customer_id", flat=True).get(pk=deal_id)
        customer = Customer.objects.select_for_update().get(pk=customer_id)
        deal = Deal.objects.select_for_update().get(pk=deal_id)
        declinable = deal.status in OPEN_DEAL_STATUSES or (
            deal.status == DealStatus.ESCALATED and not Order.objects.filter(deal=deal).exists()
        )
        if declinable:
            _close(deal, DealStatus.DECLINED, now, "declined")
            for open_case in EscalationCase.objects.select_for_update().filter(
                deal=deal, status=EscalationCase.Status.OPEN
            ).order_by("id"):
                open_case.status = EscalationCase.Status.RESOLVED
                open_case.resolved_at = now
                open_case.updated_at = now
                open_case.save(update_fields=["status", "resolved_at", "updated_at"])
                record_event("escalation.resolved", deal=deal, customer=customer, source=source, now=now,
                             correlation_id=correlation_id, is_simulated=is_simulated,
                             detail={"case": open_case.reference, "by": source,
                                     "reason": "customer_declined_deal", "evidence_ref": evidence_ref})
            record_event("deal.declined", deal=deal, customer=customer, source=source, now=now,
                         correlation_id=correlation_id, is_simulated=is_simulated,
                         detail={"evidence_ref": evidence_ref})
    return deal


def record_activity(deal_id, *, source, now=None):
    """Verified customer activity or retailer-recorded contact resets the idle clock."""
    now = now or timezone.now()
    with transaction.atomic():
        customer_id = Deal.objects.values_list("customer_id", flat=True).get(pk=deal_id)
        customer = Customer.objects.select_for_update().get(pk=customer_id)
        deal = Deal.objects.select_for_update().get(pk=deal_id)
        if now > deal.last_activity_at:
            deal.last_activity_at = now
            deal.save(update_fields=["last_activity_at"])
        record_event("deal.activity", deal=deal, customer=customer, source=source, now=now)
    return deal

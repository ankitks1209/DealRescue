"""The backend authority over customer stop evidence (M2).

One evaluation and one locked application of a stored customer message,
used by every entry point:
  * ``receive_inbound``   - trusted simulated intake. A complete customer
                            STOP is honored in the same transaction, with no
                            AI call and no function-rate budget involved;
  * ``close_recovery``    - the Kipps function. The requested kind is an
                            untrusted hint and never causes an alternative
                            action; a genuine STOP is honored even when the
                            hint is wrong (the request still gets an error);
  * ``honor_pending_stops`` / ``unresolved_stop`` - dispatch authorization
                            and send-start (customer lock held) apply or
                            respect evidence that was never processed.

Classification (``classify``) is a bounded deterministic phrase grammar over
an explicitly normalized message (NFKC, case-fold, typographic apostrophes).
Only letters, apostrophes inside words, spaces and the separators . , ! ; are
allowed, plus the token "opt-out"; anything else (quotes, question marks,
dashes, digits, symbols, other scripts) and anything longer than
MAX_EVIDENCE_CHARS authorizes nothing. The whole message must be STOP
phrases, decline phrases or politeness words. STOP plus decline is a STOP.

Freshness: every message stores ``consent_basis``, the id of the customer's
latest opt-in ConsentRecord at intake, read under the customer lock. Consent
renewal (``dispatch.record_consent_renewal``) takes the same lock and writes
a new opt-in record. A STOP is applied only while its basis is still the
latest opt-in record. Ordering therefore follows the serialized transactions,
never clocks or caller timestamps. Rows from before this mechanism (basis
NULL) are applied only when the customer never opted out (no consent
decision can have intervened); otherwise they are held for retailer review
and block automated outreach without suppressing. Current suppression is
never used as evidence of order, and a held row stays uncertain until a
verified renewal resolves it, so historical evidence cannot write a newer
withdrawal record.

Renewal (``resolve_pending_on_renewal``, called by
dispatch.record_consent_renewal under the customer lock) durably resolves
every STOP message still pending at that moment: it was received before the
renewal, so it cannot override it. Disposition ``superseded`` when its order
was known, ``review_resolved`` when it was held as uncertain. Unscreened
evidence is also reconciled every worker cycle (``reconcile_pending_stops``,
bounded to the rows it selects), not only when a dispatch candidate exists.

Lock order everywhere: customer -> deal -> inbound message.
"""
import re
import unicodedata

from django.db import IntegrityError, transaction
from django.db.models import Max
from django.utils import timezone

from ..models import BusinessEvent, ConsentRecord, Customer, Deal, SimulatedInboundMessage
from ..references import valid_reference
from . import dispatch
from ._hooks import checkpoint
from .events import record_event

OPT_OUT, DECLINE = "opt_out", "decline"
KINDS = (DECLINE, OPT_OUT)
SUPERSEDED_BY_RENEWAL, REVIEW_RESOLVED = "superseded", "review_resolved"
RESOLVED_DISPOSITIONS = (SUPERSEDED_BY_RENEWAL, REVIEW_RESOLVED)
MAX_EVIDENCE_CHARS = 200
MAX_TOKENS = 16
MAX_MESSAGE_CHARS = SimulatedInboundMessage._meta.get_field("text").max_length

_STOP = """
stop | stop messaging | stop messaging me | stop messages | stop all messages | stop texting me
stop contacting me | stop sending messages | stop sending me messages | unsubscribe | unsubscribe me
opt out | optout | do not contact me | don't contact me | do not message me | don't message me
do not text me | don't text me | remove me from your list | no more messages
"""
_DECLINE = """
no thanks | no thank you | no thankyou | not interested | i'm not interested | im not interested
i am not interested | no longer interested | i'm no longer interested | i am no longer interested
not buying | i'm not buying | i am not buying | not for me | i'll pass | i will pass | i decline | decline
not interested in this offer | not interested in this deal | not interested in this quote
"""
_FILLER = "please | thanks | thank you | thankyou | sorry | ok | okay | hi | hello"


def _phrases(block, kind):
    return {tuple(p.split()): kind for p in re.split(r"[|\n]", block) if p.strip()}


PHRASES = {**_phrases(_FILLER, None), **_phrases(_DECLINE, DECLINE), **_phrases(_STOP, OPT_OUT)}
MAX_PHRASE = max(len(p) for p in PHRASES)
_ALLOWED = re.compile(r"[a-z' .,!;\t\n-]*")
_WORD = re.compile(r"[a-z]+(?:'[a-z]+)?")


def tokens(text):
    """Explicit, bounded normalization; None if the text is not eligible."""
    if not isinstance(text, str) or len(text) > MAX_EVIDENCE_CHARS:
        return None
    text = unicodedata.normalize("NFKC", text).replace("\u2019", "'").replace("\u2018", "'").casefold().strip()
    if not _ALLOWED.fullmatch(text):
        return None
    out = []
    for tok in (t for t in re.split(r"[\s.,!;]+", text) if t):
        if tok == "opt-out":
            out += ["opt", "out"]
        elif _WORD.fullmatch(tok):
            out.append(tok)
        else:
            return None  # stray apostrophes (quotes), dashes
    return tuple(out) if 0 < len(out) <= MAX_TOKENS else None


def classify(text):
    """'opt_out', 'decline' or None for one complete customer message."""
    toks = tokens(text)
    if toks is None:
        return None
    readings = {0: [frozenset()]}
    for i in range(len(toks)):
        for kinds in readings.get(i, ()):
            for n in range(1, MAX_PHRASE + 1):
                phrase = toks[i:i + n]
                if len(phrase) == n and phrase in PHRASES:
                    kind = PHRASES[phrase]
                    readings.setdefault(i + n, []).append(kinds | ({kind} if kind else set()))
    results = {OPT_OUT if OPT_OUT in k else (DECLINE if DECLINE in k else None) for k in readings.get(len(toks), [])}
    return results.pop() if len(results) == 1 else None


# --- freshness ---------------------------------------------------------------
CURRENT, SUPERSEDED, UNCERTAIN = "current", "superseded", "uncertain"


def latest_opt_in_id(customer_id):
    return ConsentRecord.objects.filter(customer_id=customer_id, kind="opt_in").aggregate(m=Max("id"))["m"] or 0


def freshness(customer, event):
    """Order of the evidence relative to the consent history. Caller holds
    the customer lock. Current suppression is not evidence of order:
    applying a STOP writes a new withdrawal record (consent authority
    advances), so a historical STOP applied while suppressed would make
    renewal evidence obtained after a later withdrawal stale."""
    if event.consent_basis is not None:
        return CURRENT if event.consent_basis == latest_opt_in_id(customer.pk) else SUPERSEDED
    if event.stop_screen == HELD:
        return UNCERTAIN  # held for review until a verified renewal resolves it
    if not ConsentRecord.objects.filter(customer=customer, kind="opt_out").exists():
        return CURRENT  # never opted out: no consent decision can have intervened
    return UNCERTAIN


def apply_stop_locked(customer, event, *, now, correlation_id=""):
    """Apply one customer STOP message. Caller holds the customer lock and
    has classified the message as a STOP. Returns honored | replayed |
    superseded | uncertain | conflict."""
    if event.consumed_action == OPT_OUT:
        return "replayed"
    if event.consumed_action in RESOLVED_DISPOSITIONS:
        return "superseded"  # resolved by a later verified renewal
    if event.consumed_action:
        return "conflict"
    state = freshness(customer, event)
    if state == SUPERSEDED:
        _screen(event, STALE)
        return "superseded"
    if state == UNCERTAIN:
        _screen(event, HELD)
        if not BusinessEvent.objects.filter(kind="consent.stop_review_required",
                                            detail__inbound=event.reference).exists():
            record_event("consent.stop_review_required", customer=customer, source="customer_event", now=now,
                         is_simulated=True, detail={"inbound": event.reference,
                                                    "reason": "STOP received before consent renewal tracking; "
                                                              "order relative to the renewal is unknown"})
        return "uncertain"
    dispatch.record_opt_out(customer.pk, source="customer_event", evidence_ref="simulated-inbound:%s" % event.reference,
                            now=now, correlation_id=correlation_id, is_simulated=True)
    event.consumed_action, event.consumed_at = OPT_OUT, now
    event.save(update_fields=["consumed_action", "consumed_at"])
    customer.refresh_from_db()
    return "honored"


NOT_STOP, HELD, STALE = "not_stop", "held", "stale"


def _screen(event, value):
    if event.stop_screen != value:
        event.stop_screen = value
        event.save(update_fields=["stop_screen"])


def _pending(customer_id, lock=False):
    """Unconsumed customer STOP evidence of a customer that may still need
    action: unscreened or held (not_stop and stale rows are settled)."""
    qs = SimulatedInboundMessage.objects.filter(conversation__customer_id=customer_id, consumed_action="",
                                                author=SimulatedInboundMessage.Author.CUSTOMER) \
        .exclude(stop_screen__in=(NOT_STOP, STALE)).order_by("id")
    return [e for e in (qs.select_for_update(of=("self",)) if lock else qs) if classify(e.text) == OPT_OUT]


def honor_pending_stops(customer, now):
    """Dispatch paths (customer lock held): apply every unprocessed customer
    STOP of this customer. Returns the outcomes."""
    return [apply_stop_locked(customer, event, now=now) for event in _pending(customer.pk, lock=True)]


def resolve_pending_on_renewal(customer, renewal, now):
    """Called by dispatch.record_consent_renewal with the customer lock held,
    before the customer row is changed. Every STOP still pending was received
    before this renewal: record that it was superseded (order known) or that
    its review hold was resolved (order was uncertain)."""
    resolved = []
    for event in _pending(customer.pk, lock=True):
        held = event.stop_screen == HELD or freshness(customer, event) == UNCERTAIN
        disposition = REVIEW_RESOLVED if held else SUPERSEDED_BY_RENEWAL
        event.consumed_action, event.consumed_at, event.resolved_by_consent = disposition, now, renewal.pk
        event.save(update_fields=["consumed_action", "consumed_at", "resolved_by_consent"])
        record_event("consent.stop_resolved", customer=customer, source=renewal.source, now=now, is_simulated=True,
                     detail={"inbound": event.reference, "disposition": disposition, "renewal": renewal.pk})
        resolved.append((event.reference, disposition))
    return resolved


def _unscreened():
    return SimulatedInboundMessage.objects.filter(consumed_action="", stop_screen="",
                                                  author=SimulatedInboundMessage.Author.CUSTOMER)


def reconcile_pending_stops(now=None, limit=500):
    """Worker step, bounded by its own selection: select at most ``limit``
    unscreened customer message ids in id order; then, per customer (id
    order) in its own transaction, lock the customer, re-read only the
    selected rows that are still unscreened and unconsumed, and process only
    those (non-STOP rows are marked not_stop; STOP rows are consumed or
    marked held / stale). Rows taken by another path in the meantime are
    skipped. Held rows are never selected, so they are not revisited until a
    verified renewal resolves them. Returns ``(id, outcome)`` per processed
    row. Dispatch authorization and send-start keep their exhaustive
    per-customer sweep (``honor_pending_stops``)."""
    selected = {}
    for pk, customer_id in _unscreened().order_by("id").values_list("id", "conversation__customer_id")[:limit]:
        selected.setdefault(customer_id, []).append(pk)
    processed = []
    for customer_id in sorted(selected):
        with transaction.atomic():
            customer = Customer.objects.select_for_update().get(pk=customer_id)
            decided = now() if callable(now) else (now or timezone.now())
            checkpoint("reconcile.customer_locked")
            rows = _unscreened().filter(pk__in=selected[customer_id], conversation__customer_id=customer_id) \
                .order_by("id").select_for_update(of=("self",))
            for event in rows:
                if classify(event.text) == OPT_OUT:
                    processed.append((event.pk, apply_stop_locked(customer, event, now=decided)))
                else:
                    _screen(event, NOT_STOP)
                    processed.append((event.pk, NOT_STOP))
    return processed


def unresolved_stop(customer):
    """True while unprocessed STOP evidence that is not superseded exists
    (read-only; blocks automated outreach)."""
    return any(freshness(customer, event) != SUPERSEDED for event in _pending(customer.pk))


# --- intake ------------------------------------------------------------------
class IntakeRejected(Exception):
    pass


def complete_text_problem(text):
    if type(text) is not str or not text.strip():
        return "text must be a non-empty string"
    if len(text) > MAX_MESSAGE_CHARS:
        return "text is longer than %d characters; it is rejected, never truncated" % MAX_MESSAGE_CHARS
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return "text is not valid Unicode"
    if any(unicodedata.category(c) in ("Cc", "Cs") and c not in "\n\t\r" for c in text):
        return "text contains control characters"
    return None


def receive_inbound(conversation, *, reference, author, text, now=None):
    """Store one simulated inbound message exactly as received and, for a
    complete customer STOP, honor it in the same transaction. A repeated
    delivery (same reference, conversation, author and text) has no effect;
    a different message under a used reference is rejected."""
    if valid_reference(reference) is None:
        raise IntakeRejected("invalid reference")
    if author not in SimulatedInboundMessage.Author.values:
        raise IntakeRejected("invalid author")
    problem = complete_text_problem(text)
    if problem:
        raise IntakeRejected(problem)
    now = now or timezone.now()
    with transaction.atomic():
        customer = Customer.objects.select_for_update().get(pk=conversation.customer_id)
        checkpoint("intake.customer_locked")
        deal = Deal.objects.select_for_update().get(pk=conversation.deal_id)
        existing = SimulatedInboundMessage.objects.select_for_update().filter(reference=reference).first()
        if existing is not None:
            if (existing.conversation_id, existing.author, existing.text) != (conversation.pk, author, text):
                raise IntakeRejected("reference %s already holds a different message" % reference)
            return existing
        try:
            with transaction.atomic():
                is_stop = author == SimulatedInboundMessage.Author.CUSTOMER and classify(text) == OPT_OUT
                event = SimulatedInboundMessage.objects.create(
                    reference=reference, conversation=conversation, author=author, text=text, received_at=now,
                    consent_basis=latest_opt_in_id(customer.pk), stop_screen="" if is_stop else NOT_STOP)
        except IntegrityError:
            raise IntakeRejected("reference %s already used" % reference)
        # Verified customer activity (release closure, §5b): a customer-authored
        # message resets the deal's idle clock, so a customer who is talking is
        # never treated as stalled. Monotonic; no event (the message is the record).
        if author == SimulatedInboundMessage.Author.CUSTOMER and now > deal.last_activity_at:
            Deal.objects.filter(pk=deal.pk).update(last_activity_at=now)
        if is_stop:
            apply_stop_locked(customer, event, now=now)
    return event


def honor_pending_declines(customer, deal, now):
    """Customer and deal locks held (release closure, §1c). A customer-authored
    deal decline that was never processed is authoritative evidence: it is
    applied (deal declined, message consumed) before any commercial action,
    exactly as close_recovery would. Returns the references applied."""
    conv = getattr(deal, "simulated_conversation", None) if hasattr(deal, "simulated_conversation") else None
    if conv is None:
        return []
    applied = []
    pending = SimulatedInboundMessage.objects.select_for_update(of=("self",)).filter(
        conversation=conv, author=SimulatedInboundMessage.Author.CUSTOMER, consumed_action="").order_by("id")
    for event in pending:
        if classify(event.text) != DECLINE:
            continue
        dispatch.record_decline(deal.pk, source="customer_event", evidence_ref="simulated-inbound:%s" % event.reference,
                                now=now, is_simulated=True)
        event.consumed_action, event.consumed_at = DECLINE, now
        event.save(update_fields=["consumed_action", "consumed_at"])
        applied.append(event.reference)
    if applied:
        deal.refresh_from_db()
    return applied


# --- close_recovery ------------------------------------------------------------
class StopRefused(Exception):
    def __init__(self, status, code, data=None):
        super().__init__(code)
        self.status, self.code, self.data = status, code, data or {}


def _customer_event(conversation, ref, lock=False):
    qs = SimulatedInboundMessage.objects.filter(reference=ref, conversation=conversation,
                                                author=SimulatedInboundMessage.Author.CUSTOMER)
    return (qs.select_for_update() if lock else qs).first()


def exempt_from_rate_limit(conversation, payload):
    """A genuine customer STOP of this conversation is processed whatever
    the rate budget (and whatever kind was requested). Read-only; the
    reference is validated before the lookup; never raises."""
    ref = valid_reference(payload.get("customer_event_ref"))
    if payload.get("kind") not in KINDS or ref is None:
        return False
    event = _customer_event(conversation, ref)
    return event is not None and classify(event.text) == OPT_OUT


_STOP_REFUSALS = {"superseded": (409, "EVIDENCE_SUPERSEDED"), "uncertain": (409, "EVIDENCE_REVIEW_REQUIRED"),
                  "conflict": (409, "EVIDENCE_CONFLICT")}


def close_recovery(conversation, ref, requested, *, correlation_id="", now=None):
    """Returns (code, data) or raises StopRefused. A STOP honored on the way
    stays committed even when the request itself is refused."""
    if requested not in KINDS or valid_reference(ref) is None:
        raise ValueError("invalid close_recovery request")
    now = now or timezone.now()
    with transaction.atomic():
        customer = Customer.objects.select_for_update().get(pk=conversation.customer_id)
        deal = Deal.objects.select_for_update().get(pk=conversation.deal_id)
        event = _customer_event(conversation, ref, lock=True)
        checkpoint("stop.evidence_locked")
        refusal, outcome = None, None
        determined = classify(event.text) if event is not None else None
        if event is None:
            refusal = StopRefused(403, "FORBIDDEN")
        elif determined == OPT_OUT:
            status = apply_stop_locked(customer, event, now=now, correlation_id=correlation_id)
            if status in _STOP_REFUSALS:
                refusal = StopRefused(*_STOP_REFUSALS[status])
            else:
                deal.refresh_from_db()
                data = {"customer_suppressed": customer.opted_out_at is not None, "deal_status": deal.status,
                        "replayed": status == "replayed"}
                if requested == OPT_OUT:
                    outcome = ("OPTED_OUT", data)
                else:  # the STOP is honored; the requested decline is not applied
                    refusal = StopRefused(409, "ACTION_MISMATCH", dict(data, evidence_action=OPT_OUT,
                                                                       stop_honored=True))
        elif determined == DECLINE:
            if event.consumed_action and event.consumed_action != DECLINE:
                refusal = StopRefused(409, "EVIDENCE_CONFLICT", {"consumed_action": event.consumed_action})
            elif requested != DECLINE:
                refusal = StopRefused(409, "ACTION_MISMATCH", {"evidence_action": DECLINE})
            elif event.consumed_action == DECLINE:
                deal.refresh_from_db()
                outcome = ("OK", {"deal_status": deal.status, "replayed": True})
            else:
                dispatch.record_decline(deal.pk, source="customer_event",
                                        evidence_ref="simulated-inbound:%s" % event.reference, now=now,
                                        correlation_id=correlation_id, is_simulated=True)
                event.consumed_action, event.consumed_at = DECLINE, now
                event.save(update_fields=["consumed_action", "consumed_at"])
                deal.refresh_from_db()
                outcome = ("OK", {"deal_status": deal.status, "replayed": False})
        else:
            refusal = StopRefused(422, "NOT_A_STOP_INSTRUCTION")
    if refusal is not None:
        raise refusal  # after COMMIT: an honored STOP is not rolled back
    return outcome

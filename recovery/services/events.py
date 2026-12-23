from django.utils import timezone

from ..models import BusinessEvent


def record_event(kind, *, deal=None, customer=None, source, now=None, correlation_id="", is_simulated=False,
                 detail=None):
    """Append an audit event. Callers pass minimal, non-secret detail only."""
    return BusinessEvent.objects.create(
        kind=kind, deal=deal, customer=customer, source=source, correlation_id=correlation_id,
        is_simulated=is_simulated, detail=detail or {}, created_at=now or timezone.now(),
    )

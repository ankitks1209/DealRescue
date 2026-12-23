"""Authentication and trust boundaries.

Integration credential: ``Authorization: Bearer <secret>``, compared in
constant time. It proves who is calling, never which customer.

Trusted context:
- Simulator credential: ``X-DealRescue-Simulated-Conversation`` header names a
  server-created SimulatedConversation.
- Live credential (Stage 7.3 restricted single-customer qualification only):
  fails closed whenever ``LIVE_MODE_ENABLED`` is False. When explicitly enabled
  for an open, unexpired QualificationRun, resolves caller identity strictly
  from authenticated Kipps Developer API evidence with cross-customer exclusion.
  Request bodies (model output) are never used for identity.
"""
import hmac
from dataclasses import dataclass
from functools import wraps

from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied

from .models import ProviderConversation, SimulatedConversation
from .references import valid_reference

MIN_SECRET_LENGTH = 24


@dataclass(frozen=True)
class LiveCallerContext:
    conversation: ProviderConversation
    is_live: bool = True

    @property
    def deal_id(self):
        return self.conversation.deal_id

    @property
    def customer_id(self):
        return self.conversation.customer_id

    @property
    def reference(self):
        return f"KIPPS-{self.conversation.pk}"


def _matches(token, secret):
    return bool(secret) and len(secret) >= MIN_SECRET_LENGTH and hmac.compare_digest(
        token.encode(), secret.encode())


def integration_credential(request):
    header = request.META.get("HTTP_AUTHORIZATION", "")
    if not header.startswith("Bearer "):
        return None
    token = header[len("Bearer "):]
    if not token:
        return None
    if _matches(token, settings.INTEGRATION_SIMULATOR_SECRET):
        return "simulator"
    if _matches(token, settings.INTEGRATION_LIVE_SECRET):
        return "live"
    return None


def resolve_trusted_context(request, credential):
    """SimulatedConversation or LiveCallerContext (with deal_id/customer_id) or None."""
    if credential == "simulator":
        ref = valid_reference(request.META.get("HTTP_X_DEALRESCUE_SIMULATED_CONVERSATION", ""))
        if ref is None:
            return None  # validated before the lookup: no database/encoding error is possible
        return SimulatedConversation.objects.select_related("deal", "customer").filter(reference=ref).first()
    if credential == "live":
        if not settings.LIVE_MODE_ENABLED:
            return None
        from .services import kipps_evidence

        conv, err = kipps_evidence.resolve_live_caller_context()
        if err is not None or conv is None:
            return None
        return LiveCallerContext(conversation=conv)
    return None


def retailer_staff_required(view):
    """Logged-in staff with the recovery view permission; others get 403."""

    @login_required
    @wraps(view)
    def wrapper(request, *args, **kwargs):
        user = request.user
        if not (user.is_active and user.is_staff and user.has_perm("recovery.view_deal")):
            raise PermissionDenied
        return view(request, *args, **kwargs)

    return wrapper

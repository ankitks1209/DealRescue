"""Outbound provider boundary.

Only the simulated transport works in M2. The Kipps transport is a disabled
placeholder: M1-K has not verified any Kipps request/response contract, so no
provider fields are invented here. ``get_transport`` returns the simulator
unless live mode is enabled, and live mode is a hard-coded False.
"""
from dataclasses import dataclass, field

from django.conf import settings


class ProviderUnavailable(RuntimeError):
    """The provider cannot be used (live mode disabled or not qualified)."""


@dataclass(frozen=True)
class SendResult:
    outcome: str  # "accepted" | "rejected" | "uncertain"
    provider_message_id: str = ""
    detail: str = ""


@dataclass(frozen=True)
class LookupResult:
    found: bool
    provider_message_id: str = ""
    delivery: str = "pending"  # pending | delivered | failed


@dataclass(frozen=True)
class HandoffResult:
    status: str  # "simulated" | "confirmed" | "failed" | "uncertain"
    evidence_ref: str = ""
    detail: str = ""


@dataclass(frozen=True)
class OutreachMessage:
    attempt_key: str
    to_phone: str
    template: str
    body: str
    deal_id: int
    customer_id: int
    meta: dict = field(default_factory=dict)


class Transport:
    name = "abstract"
    is_simulated = False

    def send_initial_outreach(self, message):  # pragma: no cover - interface
        raise NotImplementedError

    def send_offer(self, message):  # pragma: no cover - interface
        """Send a revised quotation's exact terms in the deal's conversation
        (idempotent on ``message.attempt_key``). Returns a SendResult."""
        raise NotImplementedError

    def lookup(self, attempt_key):
        """LookupResult, or None if the provider offers no status lookup."""
        return None

    def request_handoff(self, case):  # pragma: no cover - interface
        raise NotImplementedError


def get_transport():
    if settings.LIVE_MODE_ENABLED:
        from .kipps import KippsTransport

        return KippsTransport()
    from .simulated import SimulatedTransport

    return SimulatedTransport()

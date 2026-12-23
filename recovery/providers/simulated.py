"""SIMULATED transport. Not WhatsApp and not Kipps.

Records what a provider would have accepted in clearly named Simulated* tables
so restart reconciliation and the demo journeys have something to query.
Behaviour is deterministic and set per instance:
  send:     "accept" | "reject" | "timeout" (request may have reached the
            simulated provider: the message is recorded, the caller is told
            nothing) | "timeout_not_received" (nothing recorded)
  delivery: "delivered" | "failed" | "pending"
  handoff:  "simulated" | "failed" | "uncertain"
  lookup:   True (supported) | False (unsupported -> None)
A simulated handoff is reported as "simulated", never "confirmed".
"""
import uuid

from django.db import transaction
from django.utils import timezone

from ..models import SimulatedConversation, SimulatedMessage
from . import HandoffResult, LookupResult, SendResult, Transport


class SimulatedTransport(Transport):
    name = "simulated"
    is_simulated = True

    def __init__(self, send="accept", delivery="delivered", handoff="simulated", lookup=True):
        self.send_behaviour = send
        self.delivery_behaviour = delivery
        self.handoff_behaviour = handoff
        self.lookup_supported = lookup
        self.sent = []  # attempt keys this instance was asked to send (test visibility)
        self.handoffs = []

    def _record(self, message):
        with transaction.atomic():
            conv, _ = SimulatedConversation.objects.get_or_create(
                deal_id=message.deal_id,
                defaults={"reference": "SIM-CONV-%s" % uuid.uuid4().hex[:12],
                          "customer_id": message.customer_id, "created_at": timezone.now()},
            )
            # Idempotent on the attempt key, like a provider idempotency key.
            msg, _ = SimulatedMessage.objects.get_or_create(
                attempt_key=message.attempt_key,
                defaults={"conversation": conv, "provider_message_id": "SIM-MSG-%s" % uuid.uuid4().hex[:12],
                          "template": message.template, "body": message.body,
                          "delivery": self.delivery_behaviour, "created_at": timezone.now()},
            )
        return msg

    def send_initial_outreach(self, message):
        self.sent.append(str(message.attempt_key))
        if self.send_behaviour == "reject":
            return SendResult("rejected", detail="SIMULATED provider rejection")
        if self.send_behaviour == "timeout_not_received":
            return SendResult("uncertain", detail="SIMULATED timeout (request never reached provider)")
        msg = self._record(message)
        if self.send_behaviour == "timeout":
            return SendResult("uncertain", detail="SIMULATED timeout after provider received request")
        return SendResult("accepted", provider_message_id=msg.provider_message_id)

    def send_offer(self, message):
        """SIMULATED offer presentation: same recording and behaviours as the
        initial outreach (idempotent on the attempt key)."""
        return self.send_initial_outreach(message)

    def lookup(self, attempt_key):
        if not self.lookup_supported:
            return None
        msg = SimulatedMessage.objects.filter(attempt_key=attempt_key).first()
        if msg is None:
            return LookupResult(found=False)
        return LookupResult(found=True, provider_message_id=msg.provider_message_id, delivery=msg.delivery)

    def request_handoff(self, case):
        self.handoffs.append(case.pk)
        if self.handoff_behaviour == "failed":
            return HandoffResult("failed", detail="SIMULATED handoff failure")
        if self.handoff_behaviour == "uncertain":
            return HandoffResult("uncertain", detail="SIMULATED handoff outcome unknown")
        return HandoffResult("simulated", detail="SIMULATED handoff; native Kipps pause not verified")

"""M2 demonstration harness (isolated demo database only).

  --reset             delete M2 demo data (customers, deals, quotes, attempts,
                      cases, events, simulated records) in one transaction;
                      catalogue rows are untouched
  --setup             create the synthetic journey data: DR-DEMO-A (Journey A),
                      DR-DEMO-B (Journey B), DR-DEMO-C (no consent, never contacted)
  --ensure-staff      create/update the retailer user from DEMO_STAFF_USER /
                      DEMO_STAFF_PASSWORD (read from .env.demo, never printed)
  --claim-only        authorize due deals and stop, simulating a worker that
                      dies after authorization (restart proof)
  --customer-says REF TEXT   record a SIMULATED customer-authored inbound message
                      in the deal's simulated conversation; prints its reference
  --conversation REF  print the deal's simulated conversation reference
  --status            print a JSON summary of persisted M2 state
"""
import json
import os
import uuid

from django.conf import settings
from django.contrib.auth.models import Permission, User
from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction
from django.utils import timezone

from recovery import db_guard
from recovery.models import (
    BusinessEvent, ConsentRecord, Customer, Deal, EscalationCase, Product, Quote, RateCounter, RecoveryAttempt,
    Scenario, SimulatedConversation, SimulatedInboundMessage, SimulatedMessage,
)
from recovery.services import dispatch, stop_intent
from recovery.services.deals import create_deal_with_original_quote, register_customer

JOURNEYS = (
    ("DR-DEMO-A", "+919000000101", "SYNTHETIC Journey A customer", True),
    ("DR-DEMO-B", "+919000000102", "SYNTHETIC Journey B customer", True),
    ("DR-DEMO-C", "+919000000103", "SYNTHETIC customer without consent", False),
)


class Command(BaseCommand):
    help = __doc__

    def add_arguments(self, parser):
        parser.add_argument("--reset", action="store_true")
        parser.add_argument("--setup", action="store_true")
        parser.add_argument("--ensure-staff", action="store_true")
        parser.add_argument("--claim-only", action="store_true")
        parser.add_argument("--customer-says", nargs=2, metavar=("DEAL_REF", "TEXT"))
        parser.add_argument("--message-id", help="stable reference for --customer-says (retries reuse it)")
        parser.add_argument("--conversation", metavar="DEAL_REF")
        parser.add_argument("--status", action="store_true")

    def handle(self, *args, **o):
        if settings.DEALRESCUE_ENV != "demo":
            raise CommandError("demo_m2 runs only with DEALRESCUE_ENV=demo (current: %s)." % settings.DEALRESCUE_ENV)
        identity = db_guard.check_connection(connection)
        if o["reset"]:
            db_guard.assert_destructive_allowed(identity, settings.DEALRESCUE_EXPECTED)
            from recovery.models import Order

            if Order.objects.exists():  # inventory ownership: holds and orders are removed only by demo_m4
                raise CommandError("orders exist (stock may be reserved): run demo_m4 --reset-m4 first; "
                                   "nothing was deleted")
            with transaction.atomic():
                for model in (SimulatedInboundMessage, SimulatedMessage, SimulatedConversation, BusinessEvent,
                              EscalationCase, RecoveryAttempt, RateCounter, ConsentRecord, Quote, Deal, Customer):
                    model.objects.all().delete()
            self.stdout.write("reset: M2 demo data removed (catalogue untouched)")
        if o["setup"]:
            self._setup()
        if o["ensure_staff"]:
            self._staff()
        if o["claim_only"]:
            claimed = dispatch.claim_due_deals()
            self.stdout.write(json.dumps({"claim_only_authorized": [a.deal.reference for a in claimed]}))
        if o["customer_says"]:
            ref, text = o["customer_says"]
            conv = SimulatedConversation.objects.get(deal__reference=ref)
            # Collision-resistant reference (independent messages never share
            # one); an explicit --message-id gives a retry the same reference
            # so a re-delivery is detected.
            reference = o["message_id"] or "%s-IN-%s" % (conv.reference, uuid.uuid4().hex[:16])
            # Trusted simulated intake: stored exactly as given (over-long
            # text is rejected, never truncated); a customer STOP is honored
            # immediately by the backend.
            try:
                msg = stop_intent.receive_inbound(conv, reference=reference,
                                                  author=SimulatedInboundMessage.Author.CUSTOMER, text=text)
            except stop_intent.IntakeRejected as exc:
                raise CommandError("simulated inbound rejected: %s" % exc)
            self.stdout.write(json.dumps({"simulated_inbound": msg.reference, "deal": ref,
                                          "consumed_action": msg.consumed_action or None}))
        if o["conversation"]:
            self.stdout.write(SimulatedConversation.objects.get(deal__reference=o["conversation"]).reference)
        if o["status"]:
            self.stdout.write(json.dumps(self._status(), indent=2, default=str))

    def _setup(self):
        if not Product.objects.filter(sku="CPU-A1").exists():
            raise CommandError("Seed the catalogue first: manage.py seed_demo")
        brief = Scenario.objects.get(key="primary_delivered_54000").brief
        lines = [(Product.objects.get(sku=l["sku"]), l["qty"]) for l in brief["original_lines"]]
        now = timezone.now()
        with transaction.atomic():
            for ref, phone, name, consent in JOURNEYS:
                customer = register_customer(phone, display_name=name, now=now, source="seed",
                                             opt_in_evidence="SYNTHETIC demo consent record" if consent else "")
                create_deal_with_original_quote(customer, ref, lines, now=now)
        self.stdout.write("setup: %s issued at %s; due after %ss idle (demo threshold)"
                          % (", ".join(j[0] for j in JOURNEYS), now.isoformat(), settings.RECOVERY["IDLE_SECONDS"]))

    def _staff(self):
        username = os.environ.get("DEMO_STAFF_USER", "demo-retailer")
        password = os.environ.get("DEMO_STAFF_PASSWORD", "")
        if len(password) < 16:
            raise CommandError("DEMO_STAFF_PASSWORD (>=16 chars) must be set in .env.demo")
        user, _ = User.objects.get_or_create(username=username, defaults={"is_staff": True})
        user.is_staff, user.is_superuser = True, False
        user.set_password(password)
        user.save()
        user.user_permissions.add(Permission.objects.get(codename="view_deal"))
        self.stdout.write("staff user ready: %s (password not printed)" % username)

    def _status(self):
        out = {"now": timezone.now().isoformat(), "deals": []}
        for deal in Deal.objects.order_by("reference"):
            attempts = list(RecoveryAttempt.objects.filter(deal=deal).values(
                "state", "delivery_status", "is_simulated", "lookup_count"))
            cases = list(EscalationCase.objects.filter(deal=deal).values(
                "reference", "reason", "status", "handoff_status", "handoff_simulated"))
            out["deals"].append({
                "reference": deal.reference, "status": deal.status, "eligibility": dispatch.eligibility(
                    deal, timezone.now())[1], "attempts": attempts, "cases": cases,
                "simulated_messages": SimulatedMessage.objects.filter(conversation__deal=deal).count(),
            })
        out["totals"] = {"attempts": RecoveryAttempt.objects.count(),
                         "simulated_messages": SimulatedMessage.objects.count(),
                         "open_cases": EscalationCase.objects.filter(status="open").count(),
                         "events": BusinessEvent.objects.count()}
        return out

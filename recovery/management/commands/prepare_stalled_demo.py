"""Prepare an isolated ₹65,000 genuine-OEM stalled quotation in dealrescue_demo
ready for Stage 8C.1 / Stage 8C.2 demonstration without prematurely running
recovery or creating an order.

Safety guards:
- Refuses to run outside DEALRESCUE_ENV=demo (never touches dev or test).
- Non-destructive and idempotent: preserves existing demo records and loads
  the verified OEM hardware catalogue idempotently.
- Marks the demo customer and deal explicitly as synthetic while referencing
  genuine OEM-verified hardware products so simulated demos remain clearly
  distinguished from live provider evidence.
"""
import json
from datetime import timedelta

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction
from django.utils import timezone

from recovery import db_guard, live_catalogue
from recovery.models import (
    BusinessEvent, BusinessPolicy, Customer, Deal, DeliveryAddress, DeliveryZone, EscalationCase,
    LineDiscount, Order, Product, Quote, QuoteCandidate, QuoteRequirements, RecoveryAttempt,
    Reservation, SimulatedConversation, SimulatedInboundMessage, SimulatedMessage,
)
from recovery.services import deals as deal_svc
from recovery.services import delivery, dispatch, release

DEMO_PHONE = "+919000008001"
DEMO_DEAL_REF = "DR-OEM-STALLED"
DEMO_PIN = "560001"
ORIGINAL_BUILD_SKUS = (
    "CPU-R5-5600GT",
    "MB-B550M-VDHW",
    "RAM-LPX-16G-3200",
    "SSD-SN580-1T",
    "PSU-A550BN-550W",
    "CASE-MATREXX40",
    "MON-LG-24MR400B",
)


class Command(BaseCommand):
    help = "Prepare an isolated ₹65,000 verified-OEM stalled quotation in dealrescue_demo (Stage 8C.1)."

    def add_arguments(self, parser):
        parser.add_argument(
            "--reset",
            action="store_true",
            help="Release any active hold on DR-OEM-STALLED and reset ONLY DR-OEM-STALLED back to its starting stalled state.",
        )

    def _reset_stalled_demo_deal(self):
        identity = db_guard.check_connection(connection)
        db_guard.assert_destructive_allowed(identity, settings.DEALRESCUE_EXPECTED)
        deals = list(Deal.objects.filter(reference=DEMO_DEAL_REF))
        for order in Order.objects.filter(deal__in=deals):
            release.release_reservation(order.pk, actor="prepare_stalled_demo --reset", reason="demo reset")
        with transaction.atomic():
            Reservation.objects.filter(order__deal__in=deals).delete()
            Order.objects.filter(deal__in=deals).delete()
            Quote.objects.filter(deal__in=deals, replaces__isnull=False).delete()
            LineDiscount.objects.filter(deal__in=deals).delete()
            Quote.objects.filter(deal__in=deals, kind="revised").delete()
            QuoteCandidate.objects.filter(deal__in=deals).delete()
            QuoteRequirements.objects.filter(deal__in=deals).delete()
            SimulatedInboundMessage.objects.filter(conversation__deal__in=deals).delete()
            Quote.objects.filter(deal__in=deals).update(presented_message=None, presented_at=None, status="issued")
            SimulatedMessage.objects.filter(conversation__deal__in=deals).delete()
            SimulatedConversation.objects.filter(deal__in=deals).delete()
            BusinessEvent.objects.filter(deal__in=deals).delete()
            EscalationCase.objects.filter(deal__in=deals).delete()
            RecoveryAttempt.objects.filter(deal__in=deals).delete()
            Quote.objects.filter(deal__in=deals).delete()
            Deal.objects.filter(pk__in=[d.pk for d in deals]).delete()

    def handle(self, *args, **options):
        if settings.DEALRESCUE_ENV != "demo":
            raise CommandError("prepare_stalled_demo runs only when DEALRESCUE_ENV=demo.")

        if options.get("reset"):
            self._reset_stalled_demo_deal()

        now = timezone.now()
        live_catalogue.load_genuine_catalogue(verified_by="retailer-tech-lead")
        BusinessPolicy.objects.update_or_create(
            key="default", defaults={"min_gross_margin_bps": 800}
        )
        DeliveryZone.objects.update_or_create(
            pin_code=DEMO_PIN,
            defaults={
                "enabled": True,
                "retailer_backed": True,
                "net_fee_paise": 21186,
                "tax_bps": 1800,
                "net_cost_paise": 15000,
                "lead_time_terms": "Next-day local delivery",
            },
        )

        customer = Customer.objects.filter(phone_e164=DEMO_PHONE).first()
        if customer is None:
            customer = deal_svc.register_customer(
                DEMO_PHONE,
                display_name="Demo Custom-PC Buyer",
                opt_in_evidence="DEMO-ONLY-OPTIN-8C1",
                is_synthetic=True,
                now=now - timedelta(minutes=10),
                source="seed",
            )
        active_addr = DeliveryAddress.objects.filter(customer=customer, active=True).first()
        if active_addr is None or len(active_addr.address_text) > 36:
            delivery.verify_address(
                customer.pk,
                address_text="SYNTHETIC demo address, PIN 560001",
                pin_code=DEMO_PIN,
                verified_by="demo-retailer",
                evidence_ref="DEMO-ONLY-ADDR-8C1",
                now=now - timedelta(minutes=8),
            )

        existing = Deal.objects.filter(reference=DEMO_DEAL_REF).first()
        if existing is not None:
            quote = Quote.objects.filter(deal=existing, kind=Quote.Kind.ORIGINAL).first()
            ok, reason = dispatch.eligibility(existing, now)
            self.stdout.write(json.dumps({
                "status": "already_prepared",
                "deal_ref": existing.reference,
                "quote_ref": quote.reference if quote else None,
                "total_payable_paise": quote.total_payable_paise if quote else None,
                "eligible_now": ok,
                "eligibility_reason": reason,
            }, indent=2))
            return

        prods = {p.sku: p for p in Product.objects.filter(sku__in=ORIGINAL_BUILD_SKUS, is_synthetic=False)}
        missing = [s for s in ORIGINAL_BUILD_SKUS if s not in prods]
        if missing:
            raise CommandError(f"Missing verified OEM products: {missing}")

        # Issued 2 minutes ago -> cleanly past demo IDLE_SECONDS (15s) with ~71h58m validity remaining
        issued_at = now - timedelta(minutes=2)
        deal = deal_svc.create_deal_with_original_quote(
            customer,
            DEMO_DEAL_REF,
            [(prods[sku], 1) for sku in ORIGINAL_BUILD_SKUS],
            now=issued_at,
            is_synthetic=True,
        )
        quote = Quote.objects.get(deal=deal, kind=Quote.Kind.ORIGINAL)
        ok, reason = dispatch.eligibility(deal, now)
        self.stdout.write(json.dumps({
            "status": "prepared",
            "deal_ref": deal.reference,
            "quote_ref": quote.reference,
            "total_payable_paise": quote.total_payable_paise,
            "line_count": quote.lines.count(),
            "eligible_now": ok,
            "eligibility_reason": reason,
        }, indent=2))

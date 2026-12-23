"""Prepare an isolated retailer-intervention demonstration deal (DR-OEM-DISCOUNT)
in dealrescue_demo ready for Stage 8C.3:

- Original quotation Q-DR-OEM-DISCOUNT-v1 (₹65,000.00, 7 verified OEM parts)
- Advanced strictly through existing authoritative backend services
  (dispatch -> stop_intent -> quoting -> presentation) to presented revised
  quotation Q-DR-OEM-DISCOUNT-v2 (₹45,150.00, Intel i5-12400 OEM build).
- Ready for customer price-concession escalation -> Action Inbox -> staff-only
  LineDiscount approval (e.g. ₹1,000 net / 100000 paise off CPU-I5-12400 ->
  Q-DR-OEM-DISCOUNT-v3 at ₹43,970.00) -> explicit CONFIRM -> Order & stock hold.

Safety guards:
- Strictly refuses to run outside DEALRESCUE_ENV=demo.
- Leaves DR-OEM-STALLED, DR-DEMO-*, DR-M4-*, and dealrescue_dev untouched.
- --reset deletes ONLY DR-OEM-DISCOUNT after db_guard.assert_destructive_allowed.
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
from recovery.providers.simulated import SimulatedTransport
from recovery.services import deals as deal_svc
from recovery.services import delivery, dispatch, presentation, quoting, release, stop_intent

DEMO_PHONE = "+919000008002"
DEMO_DEAL_REF = "DR-OEM-DISCOUNT"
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
    help = "Prepare isolated DR-OEM-DISCOUNT in dealrescue_demo for Stage 8C.3 retailer-intervention walkthrough."

    def add_arguments(self, parser):
        parser.add_argument(
            "--reset",
            action="store_true",
            help="Release any active hold on DR-OEM-DISCOUNT and reset ONLY DR-OEM-DISCOUNT back to presented v2.",
        )

    def _reset_discount_demo_deal(self):
        identity = db_guard.check_connection(connection)
        db_guard.assert_destructive_allowed(identity, settings.DEALRESCUE_EXPECTED)
        deals = list(Deal.objects.filter(reference=DEMO_DEAL_REF))
        for order in Order.objects.filter(deal__in=deals):
            release.release_reservation(order.pk, actor="prepare_discount_demo --reset", reason="demo reset")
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
            raise CommandError("prepare_discount_demo runs only when DEALRESCUE_ENV=demo.")

        if options.get("reset"):
            self._reset_discount_demo_deal()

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

        idle = timedelta(seconds=settings.RECOVERY["IDLE_SECONDS"])
        # Choose an issuance timestamp strictly earlier than any other currently ISSUED
        # demo deal (such as DR-OEM-STALLED) so dispatch.run_cycle authorizes ONLY DR-OEM-DISCOUNT.
        earliest_other = (
            Deal.objects.filter(status="issued")
            .exclude(reference=DEMO_DEAL_REF)
            .order_by("last_activity_at")
            .values_list("last_activity_at", flat=True)
            .first()
        )
        t_issue = now - idle - timedelta(minutes=10)
        if earliest_other is not None and earliest_other <= t_issue + idle + timedelta(minutes=5):
            candidate_issue = earliest_other - idle - timedelta(minutes=10)
            if now - candidate_issue < timedelta(hours=60):
                t_issue = candidate_issue
        t_dispatch = t_issue + idle + timedelta(minutes=2)

        customer = Customer.objects.filter(phone_e164=DEMO_PHONE).first()
        if customer is None:
            customer = deal_svc.register_customer(
                DEMO_PHONE,
                display_name="Demo Intervention Buyer",
                opt_in_evidence="DEMO-ONLY-OPTIN-8C3",
                is_synthetic=True,
                now=t_issue - timedelta(minutes=5),
                source="seed",
            )
        active_addr = DeliveryAddress.objects.filter(customer=customer, active=True).first()
        if active_addr is None or len(active_addr.address_text) > 36:
            delivery.verify_address(
                customer.pk,
                address_text="SYNTHETIC demo address, PIN 560001",
                pin_code=DEMO_PIN,
                verified_by="demo-retailer",
                evidence_ref="DEMO-ONLY-ADDR-8C3",
                now=t_issue - timedelta(minutes=3),
            )

        existing = Deal.objects.filter(reference=DEMO_DEAL_REF).first()
        if existing is not None:
            latest_q = existing.quotes.order_by("-version").first()
            self.stdout.write(json.dumps({
                "status": "already_prepared",
                "deal_ref": existing.reference,
                "deal_status": existing.status,
                "latest_quote_ref": latest_q.reference if latest_q else None,
                "latest_total_payable_paise": latest_q.total_payable_paise if latest_q else None,
            }, indent=2))
            return

        prods = {p.sku: p for p in Product.objects.filter(sku__in=ORIGINAL_BUILD_SKUS, is_synthetic=False)}
        missing = [s for s in ORIGINAL_BUILD_SKUS if s not in prods]
        if missing:
            raise CommandError(f"Missing verified OEM products: {missing}")

        deal = deal_svc.create_deal_with_original_quote(
            customer,
            DEMO_DEAL_REF,
            [(prods[sku], 1) for sku in ORIGINAL_BUILD_SKUS],
            now=t_issue,
            is_synthetic=True,
        )
        transport = SimulatedTransport()
        dispatch.run_cycle(transport=transport, now=t_dispatch)
        conv = SimulatedConversation.objects.filter(deal=deal).first()
        if conv is None:
            raise CommandError("Failed to authorize simulated recovery outreach for DR-OEM-DISCOUNT.")

        ev1 = stop_intent.receive_inbound(
            conv, reference="SIM-8C3-REQ-1", author="customer",
            text="₹65,000 is above my budget. I need delivery to 560001 within ₹54,000 incl. delivery, 16 GB RAM, and I already own a monitor.",
        )
        req = {
            "fulfilment": "delivery",
            "destination_pin": DEMO_PIN,
            "budget_paise": 5_400_000,
            "budget_includes_delivery": True,
            "min_ram_gb": 16,
            "owned_roles": ["monitor"],
        }
        code, data = quoting.find_alternatives(
            deal.pk, requirements=req, source_event_ref=ev1.reference,
            transport=transport,
        )
        if code != "REQUIREMENTS_UNCONFIRMED":
            raise CommandError(f"Unexpected requirement proposal result: {code}")

        ev2 = stop_intent.receive_inbound(
            conv, reference="SIM-8C3-CONF-1", author="customer",
            text=f"CONFIRM {data['brief_ref']}",
        )
        code2, data2 = quoting.find_alternatives(
            deal.pk, requirements=None, source_event_ref=ev2.reference,
            transport=transport,
        )
        if code2 != "OK" or not data2.get("candidates"):
            raise CommandError(f"Unexpected optimization result: {code2}")

        _c, v2 = quoting.create_revised_quote(
            deal.pk, candidate_ref=data2["candidates"][0]["candidate_ref"],
        )
        p_code, v2 = presentation.present_quote(v2.pk, transport=transport)
        if p_code != "OK":
            raise CommandError(f"Failed to present revised quotation {v2.reference}: {p_code}")
        deal.refresh_from_db()

        self.stdout.write(json.dumps({
            "status": "prepared",
            "deal_ref": deal.reference,
            "deal_status": deal.status,
            "v2_quote_ref": v2.reference,
            "v2_quote_pk": v2.pk,
            "v2_total_payable_paise": v2.total_payable_paise,
            "offer_text_len": len(presentation.offer_text(v2)),
        }, indent=2))

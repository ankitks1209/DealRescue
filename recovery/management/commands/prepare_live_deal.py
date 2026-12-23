"""Auditable, SKU-keyed preparation of the isolated live qualification deal
and authorized retirement of a defective un-dispatched fixture (Stage 8B.0).

Safeguards:
- Never rewrites lines on an immutable historical Quote.
- Retires a defective fixture strictly via existing authorized locked lifecycle
  services (escalation.escalate(..., request_handoff=False) + resolve_case),
  refusing if any attempt, requirement, candidate, order, case, or qualification
  run already exists on that deal.
- Maps every QuoteLine strictly by SKU key from authoritative Product rows
  (never positional zip), validating exact per-SKU net + GST arithmetic.
- Explicitly discloses artificially aged demonstration fixture timestamps in
  BusinessEvent.detail["fixture_aging_note"].
- Safely repeatable (idempotent) and fail-closed on unexpected existing state.
"""
import json
from datetime import timedelta

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from recovery.models import (
    BusinessEvent, Customer, Deal, DealStatus, DeliveryAddress, EscalationCase, Order, Product,
    QualificationRun, Quote, QuoteCandidate, QuoteLine, QuoteRequirements, RecoveryAttempt,
)
from recovery.services import dispatch, escalation, pricing
from recovery.services.events import record_event

ORIGINAL_BUILD_SKUS = (
    "CPU-R5-5600GT",
    "MB-B550M-VDHW",
    "RAM-LPX-16G-3200",
    "SSD-SN580-1T",
    "PSU-A550BN-550W",
    "CASE-MATREXX40",
    "MON-LG-24MR400B",
)


def _expected_lines(products_by_sku):
    pairs = [(products_by_sku[sku], 1) for sku in ORIGINAL_BUILD_SKUS]
    priced = pricing.price_lines(pairs)
    by_sku = {line["sku"]: line for line in priced["lines"]}
    if set(by_sku.keys()) != set(ORIGINAL_BUILD_SKUS):
        raise CommandError("priced line SKUs do not match requested build SKUs")
    return priced["payable"], by_sku


def _retire_defective_deal(deal_ref, *, actor, replacement_ref, now):
    deal = Deal.objects.select_related("customer").filter(reference=deal_ref).first()
    if deal is None:
        raise CommandError(f"Retire target deal {deal_ref!r} does not exist.")
    if deal.status == DealStatus.ESCALATED:
        cases = list(EscalationCase.objects.filter(deal=deal))
        if (
            len(cases) == 1
            and cases[0].status == EscalationCase.Status.RESOLVED
            and replacement_ref in (cases[0].summary or "")
        ):
            return {"action": "already_retired", "case_ref": cases[0].reference}
        raise CommandError(f"Deal {deal_ref!r} is already escalated in unexpected state; refusing.")
    if deal.status != DealStatus.ISSUED:
        raise CommandError(f"Deal {deal_ref!r} has status {deal.status!r} (expected 'issued'); refusing.")

    # Reconfirm zero downstream commercial records exist on the defective deal
    blockers = {
        "attempts": RecoveryAttempt.objects.filter(deal=deal).count(),
        "requirements": QuoteRequirements.objects.filter(deal=deal).count(),
        "candidates": QuoteCandidate.objects.filter(deal=deal).count(),
        "orders": Order.objects.filter(deal=deal).count(),
        "cases": EscalationCase.objects.filter(deal=deal).count(),
        "qruns": QualificationRun.objects.filter(deal=deal).count(),
    }
    nonzero = {k: v for k, v in blockers.items() if v > 0}
    if nonzero:
        raise CommandError(
            f"Refusing to retire {deal_ref!r}: downstream records already exist ({nonzero})."
        )

    summary = (
        f"Retired defective un-dispatched Stage 7.6 fixture ({deal_ref}: QuoteLine SKU/price zip mismatch); "
        f"historical quote preserved unchanged and replaced by {replacement_ref}."
    )
    case, created = escalation.escalate(
        deal.pk,
        reason="other",
        summary=summary,
        source="staff",
        request_handoff=False,
        now=now,
        is_simulated=False,
    )
    if not created:
        raise CommandError(f"Unexpected pre-existing escalation case on {deal_ref!r}.")
    escalation.resolve_case(case.pk, actor=actor, now=now)
    return {"action": "retired", "case_ref": case.reference}


class Command(BaseCommand):
    help = "Auditably retire a defective un-dispatched live fixture and prepare a SKU-verified replacement deal."

    def add_arguments(self, parser):
        parser.add_argument("--retire-deal", default="", help="Optional defective deal reference to retire first.")
        parser.add_argument("--deal-ref", default="DEAL-LIVE-002", help="Target deal reference.")
        parser.add_argument("--quote-ref", default="Q-LIVE-002", help="Target original quotation reference.")
        parser.add_argument("--customer-id", type=int, default=None, help="Target non-synthetic customer ID.")
        parser.add_argument("--actor", required=True, help="Authorized staff/operator identifier.")
        parser.add_argument(
            "--idle-hours",
            type=int,
            default=30,
            help="Demonstration fixture idle age in hours (explicitly disclosed in audit metadata).",
        )

    def handle(self, *args, **options):
        actor = (options["actor"] or "").strip()
        if not actor:
            raise CommandError("--actor must be non-empty.")
        deal_ref = options["deal_ref"].strip()
        quote_ref = options["quote_ref"].strip()
        retire_ref = (options["retire_deal"] or "").strip()
        idle_hours = int(options["idle_hours"])
        if idle_hours < 0 or idle_hours >= 72:
            raise CommandError("--idle-hours must be between 0 and 71.")

        products_by_sku = {p.sku: p for p in Product.objects.filter(sku__in=ORIGINAL_BUILD_SKUS, is_synthetic=False)}
        missing_skus = [s for s in ORIGINAL_BUILD_SKUS if s not in products_by_sku]
        if missing_skus:
            raise CommandError(f"Missing genuine OEM products in catalogue: {missing_skus}")
        expected_total, expected_by_sku = _expected_lines(products_by_sku)

        now = timezone.now()
        retire_info = None
        if retire_ref:
            retire_info = _retire_defective_deal(
                retire_ref, actor=actor, replacement_ref=deal_ref, now=now
            )

        # Resolve consenting non-synthetic customer
        if options["customer_id"] is not None:
            customer = Customer.objects.filter(pk=options["customer_id"], is_synthetic=False).first()
        else:
            non_synth = list(Customer.objects.filter(is_synthetic=False).order_by("pk"))
            if len(non_synth) != 1:
                raise CommandError(
                    f"Expected exactly 1 non-synthetic customer when --customer-id omitted (found {len(non_synth)})."
                )
            customer = non_synth[0]
        if customer is None:
            raise CommandError("Target non-synthetic customer not found.")
        if customer.opted_in_at is None or customer.opted_out_at is not None:
            raise CommandError("Target customer does not hold active opt-in consent.")
        if not DeliveryAddress.objects.filter(customer=customer, active=True).exists():
            raise CommandError("Target customer has no active verified delivery address.")

        existing_deal = Deal.objects.filter(reference=deal_ref).first()
        if existing_deal is not None:
            existing_quote = Quote.objects.filter(deal=existing_deal, kind=Quote.Kind.ORIGINAL).first()
            if (
                existing_deal.customer_id == customer.pk
                and existing_quote is not None
                and existing_quote.reference == quote_ref
                and existing_quote.total_payable_paise == expected_total
                and {
                    (l.sku_snapshot, l.quantity, l.line_net_paise, l.line_tax_paise)
                    for l in existing_quote.lines.all()
                }
                == {
                    (sku, 1, expected_by_sku[sku]["net"], expected_by_sku[sku]["tax"])
                    for sku in ORIGINAL_BUILD_SKUS
                }
            ):
                self.stdout.write(json.dumps({
                    "status": "already_prepared",
                    "retired_deal": retire_ref or None,
                    "retire_info": retire_info,
                    "deal_ref": existing_deal.reference,
                    "quote_ref": existing_quote.reference,
                    "total_payable_paise": existing_quote.total_payable_paise,
                }, indent=2, sort_keys=True))
                return
            raise CommandError(
                f"Deal {deal_ref!r} already exists with unexpected state or line pricing; refusing."
            )

        if Quote.objects.filter(reference=quote_ref).exists():
            raise CommandError(f"Quote reference {quote_ref!r} already exists; refusing.")

        other_open = list(
            Deal.objects.filter(customer=customer, status__in=[DealStatus.ISSUED, DealStatus.RECOVERY_ACTIVE])
            .values_list("reference", flat=True)
        )
        if other_open:
            raise CommandError(
                f"Customer already has active/issued deal(s) {other_open}; retire them explicitly first."
            )

        fixture_issued_at = now - timedelta(hours=idle_hours)
        fixture_expires_at = fixture_issued_at + timedelta(seconds=settings.RECOVERY["ORIGINAL_QUOTE_SECONDS"])

        with transaction.atomic():
            deal = Deal.objects.create(
                reference=deal_ref,
                customer=customer,
                status=DealStatus.ISSUED,
                last_activity_at=fixture_issued_at,
                is_synthetic=False,
            )
            quote = Quote.objects.create(
                deal=deal,
                reference=quote_ref,
                version=1,
                kind=Quote.Kind.ORIGINAL,
                status=Quote.Status.ISSUED,
                issued_at=fixture_issued_at,
                expires_at=fixture_expires_at,
                total_payable_paise=expected_total,
            )
            line_audit = []
            for sku in ORIGINAL_BUILD_SKUS:
                prod = products_by_sku[sku]
                p_line = expected_by_sku[sku]
                ql = QuoteLine.objects.create(
                    quote=quote,
                    product=prod,
                    sku_snapshot=prod.sku,
                    name_snapshot=prod.name,
                    quantity=1,
                    unit_net_price_paise=prod.net_unit_price_paise,
                    tax_bps=prod.tax_bps,
                    line_net_paise=p_line["net"],
                    line_tax_paise=p_line["tax"],
                    unit_net_cost_paise=prod.net_unit_cost_paise,
                )
                line_audit.append({
                    "sku": ql.sku_snapshot,
                    "qty": ql.quantity,
                    "tax_bps": ql.tax_bps,
                    "net_paise": ql.line_net_paise,
                    "tax_paise": ql.line_tax_paise,
                    "payable_paise": ql.line_payable_paise,
                })
            if sum(x["payable_paise"] for x in line_audit) != expected_total:
                raise CommandError("Persisted line sum mismatch; aborting transaction.")
            record_event(
                "deal.issued",
                deal=deal,
                customer=customer,
                source="staff",
                now=now,
                detail={
                    "quote": quote.reference,
                    "total_payable_paise": expected_total,
                    "actor": actor,
                    "fixture_aging_note": (
                        f"Demonstration fixture timestamp artificially aged by {idle_hours}h "
                        "(not actual customer activity)."
                    ),
                },
            )

        eligible, reason = dispatch.eligibility(deal, now)
        self.stdout.write(json.dumps({
            "status": "prepared",
            "retired_deal": retire_ref or None,
            "retire_info": retire_info,
            "deal_ref": deal.reference,
            "quote_ref": quote.reference,
            "total_payable_paise": quote.total_payable_paise,
            "eligible_now": eligible,
            "eligibility_reason": reason,
            "lines": line_audit,
        }, indent=2, sort_keys=True))

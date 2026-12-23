"""Customers, consent capture and original quotation issuance (M2).

Issuing the *original* quotation snapshots catalogue prices with the approved
arithmetic (integer paise, line tax rounded half up). Revised quotations and
candidate search are M3.
"""
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from ..models import ConsentRecord, Customer, Deal, Quote, QuoteLine, normalize_phone
from .events import record_event


def line_tax(net_paise, tax_bps):
    return (net_paise * tax_bps + 5000) // 10000


@transaction.atomic
def register_customer(phone, display_name="", opt_in_evidence="", is_synthetic=True, now=None, source="staff"):
    now = now or timezone.now()
    customer = Customer.objects.create(
        phone_e164=normalize_phone(phone), display_name=display_name, is_synthetic=is_synthetic,
        opted_in_at=now if opt_in_evidence else None, opt_in_evidence=opt_in_evidence,
    )
    if opt_in_evidence:
        ConsentRecord.objects.create(customer=customer, kind="opt_in", source=source,
                                     evidence_ref=opt_in_evidence, recorded_at=now)
        record_event("consent.opt_in", customer=customer, source=source, now=now,
                     detail={"evidence_ref": opt_in_evidence})
    return customer


@transaction.atomic
def create_deal_with_original_quote(customer, reference, lines, now=None, is_synthetic=True):
    """lines: iterable of (Product, quantity). Prices come from the product
    records at issuance; nothing is passed in as an amount."""
    now = now or timezone.now()
    lines = list(lines)
    if not lines:
        raise ValueError("an original quotation needs at least one line")
    deal = Deal.objects.create(reference=reference, customer=customer, last_activity_at=now,
                               is_synthetic=is_synthetic)
    quote = Quote.objects.create(
        deal=deal, reference="Q-%s-v1" % reference, version=1, kind=Quote.Kind.ORIGINAL, issued_at=now,
        expires_at=now + timedelta(seconds=settings.RECOVERY["ORIGINAL_QUOTE_SECONDS"]),
        total_payable_paise=1,  # replaced below once lines are priced
    )
    total = 0
    for product, qty in lines:
        net = qty * product.net_unit_price_paise
        tax = line_tax(net, product.tax_bps)
        QuoteLine.objects.create(
            quote=quote, product=product, sku_snapshot=product.sku, name_snapshot=product.name, quantity=qty,
            unit_net_price_paise=product.net_unit_price_paise, tax_bps=product.tax_bps, line_net_paise=net,
            line_tax_paise=tax, unit_net_cost_paise=product.net_unit_cost_paise,
        )
        total += net + tax
    Quote.objects.filter(pk=quote.pk).update(total_payable_paise=total)
    record_event("deal.issued", deal=deal, customer=customer, source="staff", now=now,
                 detail={"quote": quote.reference, "total_payable_paise": total})
    return deal

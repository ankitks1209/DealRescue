"""Verified delivery addresses (integrity cycle, F20).

A delivery offer needs the customer's active address recorded by retailer
staff (Admin, or this service with the staff actor), whose PIN is an
enabled, retailer-backed zone. The model never supplies an address; a PIN
hint that differs from the verified address is a clarification, not a
substitute. In simulation the addresses are SYNTHETIC.

Lock order: Customer -> DeliveryAddress.
"""
from django.db import transaction
from django.utils import timezone

from ..models import Customer, DeliveryAddress, DeliveryZone
from .events import record_event


class AddressRefused(Exception):
    pass


def verify_address(customer_id, *, address_text, pin_code, verified_by, evidence_ref, now=None):
    """Record a staff-verified address; it replaces the previous active one."""
    now = now or timezone.now()
    address_text, verified_by, evidence_ref = (address_text or "").strip(), (verified_by or "").strip(), \
        (evidence_ref or "").strip()
    if not (address_text and verified_by and evidence_ref):
        raise AddressRefused("address text, verifying staff member and evidence are required")
    if not (isinstance(pin_code, str) and len(pin_code) == 6 and pin_code.isascii() and pin_code.isdigit()):
        raise AddressRefused("PIN must be six digits")
    with transaction.atomic():
        customer = Customer.objects.select_for_update().get(pk=customer_id)
        DeliveryAddress.objects.select_for_update().filter(customer=customer, active=True).update(active=False)
        address = DeliveryAddress.objects.create(customer=customer, address_text=address_text[:160], pin_code=pin_code,
                                                 verified_by=verified_by[:120], verified_at=now,
                                                 evidence_ref=evidence_ref[:200])
        record_event("delivery.address_verified", customer=customer, source="staff", now=now,
                     detail={"address": address.pk, "pin": pin_code, "verified_by": verified_by[:120]})
    return address


def active_address(customer_id):
    return DeliveryAddress.objects.filter(customer_id=customer_id, active=True).first()


def serviceable_zone(pin_code):
    zone = DeliveryZone.objects.filter(pin_code=pin_code).first()
    if zone is None or not zone.enabled or not zone.retailer_backed:
        return None
    return zone

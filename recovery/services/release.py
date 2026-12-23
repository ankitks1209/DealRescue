"""Staff release of an unpaid, unfulfilled reservation (M4).

Staff-only (Admin action); no Kipps route reaches it. Lock order:
Customer -> Deal -> Order -> Reservation -> Product (SKU) -> Inventory (SKU).
The reservation status and the holds change in one transaction; the
deferred inventory triggers (0022) check the result at COMMIT. Atomic and
idempotent: a repeated release changes nothing and never frees stock twice.
On-hand stock is unchanged; only ``reserved`` drops, by exactly this
reservation's lines. The order is never reopened or recreated, and the deal
stays ``confirmed``. A customer opt-out or an expired quotation after
confirmation does not release anything, and the 24 h review flag
(``Order.review_overdue``) never releases anything by itself.
"""
from django.db import transaction
from django.utils import timezone

from ..models import Customer, Deal, Order, Reservation
from ._hooks import checkpoint
from .inventory import lock_stock
from .events import record_event


class ReleaseRefused(Exception):
    pass


def release_reservation(order_id, *, actor, reason, now=None):
    """Returns (order, released_now). ``released_now`` is False on an
    idempotent repeat."""
    now = now or timezone.now()
    actor, reason = (actor or "").strip(), (reason or "").strip()
    if not actor or not reason:
        raise ReleaseRefused("a release needs the staff actor and a reason")
    with transaction.atomic():
        deal_id, customer_id = Order.objects.values_list("deal_id", "customer_id").get(pk=order_id)
        customer = Customer.objects.select_for_update().get(pk=customer_id)
        deal = Deal.objects.select_for_update().get(pk=deal_id)
        order = Order.objects.select_for_update().get(pk=order_id)
        checkpoint("release.order_locked")
        reservation = Reservation.objects.select_for_update().get(order=order)
        if reservation.status == Reservation.Status.RELEASED:
            return order, False
        if order.payment_status != Order.Payment.PENDING:  # unreachable today: payment is never collected
            raise ReleaseRefused("only unpaid orders can be released")
        lines = list(reservation.lines.select_related("product").order_by("product__sku"))
        # Product -> Inventory in SKU order, the same order as confirmation.
        _products, inventory = lock_stock([l.product_id for l in lines])
        checkpoint("release.inventory_locked")
        for line in lines:
            inv = inventory[line.product_id]
            if inv.reserved < line.quantity:
                raise ReleaseRefused("inventory inconsistent for %s: reserved %d < %d"
                                     % (line.product.sku, inv.reserved, line.quantity))
            inv.reserved -= line.quantity
            inv.save(update_fields=["reserved"])
        reservation.status, reservation.released_at = Reservation.Status.RELEASED, now
        reservation.save(update_fields=["status", "released_at"])
        order.status, order.released_at, order.released_by, order.release_reason = (
            Order.Status.RELEASED, now, actor[:120], reason[:200])
        order.save(update_fields=["status", "released_at", "released_by", "release_reason"])
        record_event("order.reservation_released", deal=deal, customer=customer, source="staff", now=now,
                     detail={"order": order.reference, "actor": actor, "reason": reason[:200],
                             "lines": [{"sku": l.product.sku, "quantity": l.quantity} for l in lines]})
    return order, True

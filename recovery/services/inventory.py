"""Inventory ownership (integrity cycle, invariant I1/I2).

``Inventory.reserved`` belongs to the reservation services only: order
confirmation adds holds, staff release removes them. It always equals the
sum of active reservation lines of that product; deferred constraint
triggers (migration 0022) refuse any COMMIT where it does not, whichever
code path wrote it. ``on_hand`` is the physical stock the retailer records;
it changes only here (Admin stock edits, stock loss, stock receipt) and can
never drop below the units reserved for confirmed orders.

Lock order: Product rows (SKU order) -> Inventory rows (SKU order). The
order and release services take the same two steps after their business
rows (customer, deal, quote or order, reservation).
"""
from django.db import transaction
from django.utils import timezone

from ..models import Inventory, Product
from ._hooks import checkpoint
from .events import record_event


class InventoryRefused(Exception):
    pass


def lock_stock(product_ids):
    """Caller is inside a transaction. Locks the products and their
    inventory rows in SKU order; returns ({id: Product}, {product_id: Inventory})."""
    products = {p.pk: p for p in Product.objects.select_for_update().filter(pk__in=list(product_ids)).order_by("sku")}
    inventory = {i.product_id: i for i in Inventory.objects.select_for_update(of=("self",)).filter(
        product_id__in=list(products)).select_related("product").order_by("product__sku")}
    return products, inventory


def _change_on_hand(sku, compute, *, actor, reason, kind, now, expected_on_hand=None):
    actor, reason = (actor or "").strip(), (reason or "").strip()
    if not actor or not reason:
        raise InventoryRefused("a stock change needs the staff actor and a reason")
    now = now or timezone.now()
    with transaction.atomic():
        product = Product.objects.filter(sku=sku).values_list("pk", flat=True).first()
        if product is None:
            raise InventoryRefused("unknown SKU %s" % sku)
        _products, inventory = lock_stock([product])
        inv = inventory.get(product)
        if inv is None:
            raise InventoryRefused("%s has no inventory record" % sku)
        checkpoint("inventory.locked")
        if expected_on_hand is not None and inv.on_hand != expected_on_hand:
            raise InventoryRefused("%s stock changed to %d since it was read (%d); reload and retry"
                                   % (sku, inv.on_hand, expected_on_hand))
        before = inv.on_hand
        after = compute(inv)
        if type(after) is not int or after < 0:
            raise InventoryRefused("stock for %s cannot become %r" % (sku, after))
        if after < inv.reserved:
            raise InventoryRefused("%s: %d units are reserved for confirmed orders; on hand cannot drop to %d "
                                   "(release a reservation first)" % (sku, inv.reserved, after))
        if after != before:
            inv.on_hand = after
            inv.save(update_fields=["on_hand"])  # never ``reserved``
            record_event("inventory.%s" % kind, source="staff", now=now,
                         detail={"sku": sku, "on_hand_before": before, "on_hand_after": after,
                                 "reserved": inv.reserved, "actor": actor, "reason": reason[:200]})
    return inv


def set_on_hand(sku, on_hand, *, actor, reason, expected_on_hand=None, now=None):
    """Retailer stock count (Admin edit). ``expected_on_hand`` is the value
    the form was based on (optimistic check under the row lock)."""
    return _change_on_hand(sku, lambda inv: on_hand, actor=actor, reason=reason, kind="adjusted", now=now,
                           expected_on_hand=expected_on_hand)


def record_stock_loss(sku, quantity, *, actor, reason, now=None):
    """Units lost, damaged or sold outside DealRescue: only unreserved units
    can be lost through this path."""
    if type(quantity) is not int or quantity < 1:
        raise InventoryRefused("a stock loss needs a positive quantity")
    return _change_on_hand(sku, lambda inv: inv.on_hand - quantity, actor=actor, reason=reason, kind="loss",
                           now=now)


def record_stock_receipt(sku, quantity, *, actor, reason, now=None):
    if type(quantity) is not int or quantity < 1:
        raise InventoryRefused("a stock receipt needs a positive quantity")
    return _change_on_hand(sku, lambda inv: inv.on_hand + quantity, actor=actor, reason=reason, kind="receipt",
                           now=now)


def available(product_id):
    inv = Inventory.objects.filter(product_id=product_id).first()
    return None if inv is None else inv.on_hand - inv.reserved

"""M4: material concurrency on real PostgreSQL connections (one per thread).

Deterministic synchronization: a named checkpoint pauses thread A while it
holds its locks; the test waits until PostgreSQL reports thread B waiting on
a lock, then releases A. Each test asserts the threads used different
backend PIDs and checks the persisted outcome, never timing.
"""
from datetime import timedelta

from django.test import TransactionTestCase

from recovery.models import Customer, Deal, DealStatus, Inventory, Order, Reservation
from recovery.services import _hooks, dispatch, orders, release
from recovery.services.errors import ApiRefused
from recovery.tests.m34_support import Journey, stock
from recovery.tests.test_m2_concurrency import Gate, Runner, wait_for_lock_waiter


def reserved(sku):
    return Inventory.objects.get(product__sku=sku).reserved


class ReservationRaces(TransactionTestCase):
    def race(self, first, first_fn, hook, second, second_fn):
        gate, run = Gate(first), Runner()
        with _hooks.installed(**{hook: gate}):
            run.start(first, first_fn)
            self.assertTrue(gate.reached.wait(10), "%s never reached %s" % (first, hook))
            run.start(second, second_fn)
            wait_for_lock_waiter()
            gate.release.set()
            run.join()
        self.assertNotEqual(run.pids[first], run.pids[second], "connections were not independent")
        return run

    def prepared(self, n=2):
        """n customers with presented and accepted offers for the same limited stock."""
        journeys = [Journey() for _ in range(n)]
        out = []
        for j in journeys:
            quote = j.offer()
            out.append((j, quote, j.accept(quote)))
        return out

    def confirm_fn(self, j, quote, event):
        return lambda: orders.confirm_order(j.deal.pk, offer_ref=quote.reference, customer_event_ref=event.reference,
                                            now=j.t + timedelta(minutes=10))

    def test_competing_orders_for_the_last_unit_cannot_oversell(self):
        (j1, q1, e1), (j2, q2, e2) = self.prepared()
        stock("CPU-B1", on_hand=1)
        run = self.race("first", self.confirm_fn(j1, q1, e1), "order.stock_reserved",
                        "second", self.confirm_fn(j2, q2, e2))
        self.assertEqual(run.results["first"][0], "CONFIRMED")
        loser = run.errors.get("second")
        self.assertIsInstance(loser, ApiRefused, run.errors)
        self.assertEqual(loser.code, "STOCK_CHANGED")
        self.assertEqual(Order.objects.count(), 1)
        self.assertEqual(Order.objects.get().deal_id, j1.deal.pk)
        inv = Inventory.objects.get(product__sku="CPU-B1")
        self.assertEqual((inv.on_hand, inv.reserved), (1, 1))
        # the loser holds nothing: the other components are reserved once (by the winner) only
        for sku in ("MB-B1", "RAM-16", "SSD-512", "PSU-1", "CASE-1"):
            self.assertEqual(reserved(sku), 1, sku)
        self.assertEqual(Deal.objects.get(pk=j2.deal.pk).status, DealStatus.ESCALATED)  # retailer case, no order
        self.assertEqual(Reservation.objects.count(), 1)

    def test_duplicate_concurrent_confirmations_create_one_order(self):
        ((j, quote, event),) = self.prepared(1)
        call = self.confirm_fn(j, quote, event)
        run = self.race("first", call, "order.stock_reserved", "second", call)
        self.assertEqual(run.errors, {}, run.errors)
        self.assertEqual(sorted(r[0] for r in run.results.values()), ["ALREADY_CONFIRMED", "CONFIRMED"])
        self.assertEqual(Order.objects.count(), 1)
        self.assertEqual([reserved(s) for s in ("CPU-B1", "MB-B1", "RAM-16", "SSD-512", "PSU-1", "CASE-1")], [1] * 6)

    def test_opt_out_commits_before_confirmation(self):
        ((j, quote, event),) = self.prepared(1)
        run = self.race("optout", lambda: dispatch.record_opt_out(j.cid, source="staff", evidence_ref="TEST-ONLY call",
                                                                  now=j.t + timedelta(minutes=8)),
                        "optout.customer_locked", "confirm", self.confirm_fn(j, quote, event))
        self.assertNotIn("optout", run.errors)
        self.assertIsInstance(run.errors.get("confirm"), ApiRefused, run.errors)
        self.assertEqual(run.errors["confirm"].code, "OPTED_OUT")
        self.assertEqual(Order.objects.count(), 0)
        self.assertEqual(Inventory.objects.filter(reserved__gt=0).count(), 0)

    def test_confirmation_commits_before_opt_out_and_the_order_survives_it(self):
        ((j, quote, event),) = self.prepared(1)
        run = self.race("confirm", self.confirm_fn(j, quote, event), "order.stock_reserved",
                        "optout", lambda: dispatch.record_opt_out(j.cid, source="staff", evidence_ref="TEST-ONLY call",
                                                                  now=j.t + timedelta(minutes=11)))
        self.assertEqual(run.errors, {}, run.errors)
        self.assertEqual(run.results["confirm"][0], "CONFIRMED")
        self.assertIsNotNone(Customer.objects.get(pk=j.cid).opted_out_at)
        self.assertEqual(Order.objects.get().status, "confirmed")
        self.assertEqual(Deal.objects.get(pk=j.deal.pk).status, DealStatus.CONFIRMED)
        self.assertEqual(reserved("CPU-B1"), 1)

    def test_release_commits_before_a_competing_order_for_the_freed_unit(self):
        (j1, q1, e1), (j2, q2, e2) = self.prepared()
        stock("CPU-B1", on_hand=1)
        orders.confirm_order(j1.deal.pk, offer_ref=q1.reference, customer_event_ref=e1.reference,
                             now=j1.t + timedelta(minutes=10))
        order1 = Order.objects.get(deal=j1.deal)
        self.assertEqual(reserved("CPU-B1"), 1)
        run = self.race("release", lambda: release.release_reservation(order1.pk, actor="staff-a",
                                                                       reason="customer called", now=j1.t + DAY_),
                        "release.inventory_locked", "confirm", self.confirm_fn(j2, q2, e2))
        self.assertEqual(run.errors, {}, run.errors)
        self.assertEqual(run.results["confirm"][0], "CONFIRMED")
        self.assertEqual(reserved("CPU-B1"), 1)  # exactly the second order's unit
        self.assertEqual(sorted(Order.objects.values_list("status", flat=True)), ["confirmed", "released"])
        self.assertEqual(Inventory.objects.get(product__sku="CPU-B1").on_hand, 1)

    def test_order_first_then_release_leaves_a_consistent_stock_count(self):
        (j1, q1, e1), (j2, q2, e2) = self.prepared()
        stock("CPU-B1", on_hand=1)
        orders.confirm_order(j1.deal.pk, offer_ref=q1.reference, customer_event_ref=e1.reference,
                             now=j1.t + timedelta(minutes=10))
        with self.assertRaises(ApiRefused) as ctx:  # the competing order loses while the hold exists
            self.confirm_fn(j2, q2, e2)()
        self.assertEqual(ctx.exception.code, "STOCK_CHANGED")
        release.release_reservation(Order.objects.get(deal=j1.deal).pk, actor="staff-a", reason="x", now=j1.t + DAY_)
        self.assertEqual(reserved("CPU-B1"), 0)
        self.assertEqual(Order.objects.count(), 1)


DAY_ = timedelta(hours=24)

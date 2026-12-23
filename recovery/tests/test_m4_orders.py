"""M4: authorized confirmation, atomic order and reservation, idempotency,
revalidation, rollback and staff release. Simulated identity boundary only.
"""
from datetime import timedelta

from django.contrib.auth.models import Permission, User
from django.test import Client, TestCase

from recovery.models import (
    AttemptState, BusinessEvent, BusinessPolicy, ConsentRecord, Customer, Deal, DealStatus, DeliveryZone,
    EscalationCase, Inventory, Order, OrderLine, Product, Quote, RecoveryAttempt, Reservation, ReservationLine,
)
from recovery.services import _hooks, dispatch, orders, release
from recovery.services.errors import ApiRefused
from recovery.tests.helpers import DAY, M2_NOW
from recovery.tests.m34_support import CONFIGS, Journey, RUPEE, TOTAL, stock

SKUS = sorted(CONFIGS["B"] + ("PSU-1", "CASE-1"))


def holds():
    return {i.product.sku: (i.on_hand, i.reserved) for i in Inventory.objects.select_related("product")}


def state(deal):
    """Everything an order could touch, for no-effect comparisons."""
    return (Order.objects.count(), OrderLine.objects.count(), Reservation.objects.count(),
            ReservationLine.objects.count(), holds(), Deal.objects.get(pk=deal.pk).status,
            tuple(Quote.objects.filter(deal=deal).order_by("version").values_list("status", flat=True)),
            BusinessEvent.objects.filter(kind__in=["order.confirmed", "inventory.reserved"]).count())


class ConfirmOrder(TestCase):
    def setUp(self):
        self.j = Journey()
        self.quote = self.j.offer()
        self.event = self.j.accept(self.quote)

    def confirm(self, now=None, quote=None, event=None):
        return orders.confirm_order(self.j.deal.pk, offer_ref=(quote or self.quote).reference,
                                    customer_event_ref=(event or self.event).reference,
                                    now=now or self.j.t + timedelta(minutes=10))

    def test_valid_confirmation_creates_one_order_and_reserves_stock(self):
        before = holds()
        code, data = self.confirm()
        self.assertEqual(code, "CONFIRMED")
        order = Order.objects.get(deal=self.j.deal)
        self.assertEqual((order.status, order.payment_status, order.total_payable_paise, order.fulfilment,
                          order.delivery_payable_paise), ("confirmed", "pending", TOTAL["B"], "delivery", 25_000))
        self.assertEqual((order.quote_id, order.acceptance_event_id, order.customer_id),
                         (self.quote.pk, self.event.pk, self.j.cid))
        self.assertEqual(sorted((l.sku_snapshot, l.quantity) for l in order.lines.all()), [(s, 1) for s in SKUS])
        self.assertEqual(sum(l.line_net_paise + l.line_tax_paise for l in order.lines.all()) + 25_000,
                         order.total_payable_paise)
        self.assertEqual(order.review_due_at - order.confirmed_at, timedelta(hours=24))
        res = order.reservation
        self.assertEqual((res.status, sorted((l.product.sku, l.quantity) for l in res.lines.all())),
                         ("active", [(s, 1) for s in SKUS]))
        after = holds()
        for sku, (on_hand, reserved) in before.items():
            self.assertEqual(after[sku], (on_hand, reserved + (1 if sku in SKUS else 0)), sku)
        self.assertEqual(Deal.objects.get(pk=self.j.deal.pk).status, DealStatus.CONFIRMED)
        self.assertEqual(Quote.objects.get(pk=self.quote.pk).status, "accepted")
        self.assertEqual([data["status"], data["payment_status"]], ["confirmed", "pending"])
        kinds = list(BusinessEvent.objects.filter(deal=self.j.deal, kind__startswith="order.").values_list(
            "kind", flat=True)) + list(BusinessEvent.objects.filter(deal=self.j.deal, kind="inventory.reserved")
                                       .values_list("kind", flat=True))
        self.assertEqual(sorted(kinds), ["inventory.reserved", "order.confirmed"])
        self.assertFalse(RecoveryAttempt.objects.filter(deal=self.j.deal, state=AttemptState.AUTHORIZED).exists())

    def test_replay_returns_the_existing_order_without_any_effect(self):
        first = self.confirm()
        snapshot = state(self.j.deal)
        events = BusinessEvent.objects.count()
        for _ in range(2):
            code, data = self.confirm(now=self.j.t + timedelta(hours=3))
            self.assertEqual((code, data["order_ref"]), ("ALREADY_CONFIRMED", first[1]["order_ref"]))
        self.assertEqual(state(self.j.deal), snapshot)
        self.assertEqual(BusinessEvent.objects.count(), events)

    def test_replay_still_works_after_opt_out_and_expiry(self):
        first = self.confirm()
        self.j.say("STOP", now=self.j.t + timedelta(hours=1))  # opt-out after confirmation
        self.assertIsNotNone(Customer.objects.get(pk=self.j.cid).opted_out_at)
        self.assertEqual(Order.objects.get(deal=self.j.deal).status, "confirmed")  # the order is not cancelled
        self.assertEqual(Deal.objects.get(pk=self.j.deal.pk).status, DealStatus.CONFIRMED)
        self.assertEqual(Reservation.objects.get(order__deal=self.j.deal).status, "active")
        code, data = self.confirm(now=self.quote.expires_at + DAY)
        self.assertEqual((code, data["order_ref"]), ("ALREADY_CONFIRMED", first[1]["order_ref"]))

    def test_a_second_confirm_message_for_the_same_offer_changes_nothing(self):
        self.confirm()
        snapshot = state(self.j.deal)
        again = self.j.say("CONFIRM %s" % self.quote.reference, now=self.j.t + timedelta(hours=1))
        code, _data = self.confirm(event=again, now=self.j.t + timedelta(hours=1))
        self.assertEqual(code, "ALREADY_CONFIRMED")
        self.assertEqual(state(self.j.deal), snapshot)
        self.assertEqual(Order.objects.get(deal=self.j.deal).acceptance_event_id, self.event.pk)

    def assert_refused_without_effect(self, code, status=409, **kw):
        snapshot = state(self.j.deal)
        with self.assertRaises(ApiRefused) as ctx:
            self.confirm(**kw)
        self.assertEqual((ctx.exception.status, ctx.exception.code), (status, code))
        if ctx.exception.data.get("escalated"):  # the retailer case (and the deal status) is the only effect
            snapshot = snapshot[:5] + (DealStatus.ESCALATED,) + snapshot[6:]
        self.assertEqual(state(self.j.deal), snapshot)
        return ctx.exception

    def test_unverified_acceptance_is_refused(self):
        t = self.j.t + timedelta(minutes=10)
        for text in ("yes", "ok confirm it", "CONFIRM", "CONFIRM Q-OTHER-v9", "please CONFIRM %s" % self.quote.reference,
                     "CONFIRM %s now" % self.quote.reference, "Don't CONFIRM %s" % self.quote.reference):
            with self.subTest(text=text):
                self.assert_refused_without_effect("ACCEPTANCE_UNVERIFIED", event=self.j.say(text, now=t))
        agent = self.j.say("CONFIRM %s" % self.quote.reference, now=t, author="agent")
        self.assertEqual(self.assert_refused_without_effect("FORBIDDEN", 403, event=agent).code, "FORBIDDEN")

    def test_acceptance_before_the_offer_was_presented_is_refused(self):
        early = self.j.say("CONFIRM %s" % self.quote.reference, now=self.quote.presented_at - timedelta(minutes=1))
        self.assert_refused_without_effect("ACCEPTANCE_UNVERIFIED", event=early)

    def test_offer_that_was_never_presented_cannot_be_accepted(self):
        from recovery.services import quoting

        _c, data = self.j.find(budget_paise=70_000 * RUPEE, verified=True)
        prepared = quoting.create_revised_quote(self.j.deal.pk, candidate_ref=data["candidates"][1]["candidate_ref"],
                                                now=self.j.t)[1]  # supersedes the presented one; not presented
        event = self.j.accept(prepared, now=self.j.t + timedelta(minutes=5))
        self.assert_refused_without_effect("ACCEPTANCE_UNVERIFIED", quote=prepared, event=event)

    def test_other_customers_and_other_deals_cannot_confirm(self):
        other = Journey()
        foreign_event = other.say("CONFIRM %s" % self.quote.reference, now=self.j.t + timedelta(minutes=10))
        self.assert_refused_without_effect("FORBIDDEN", 403, event=foreign_event)
        with self.assertRaises(ApiRefused) as ctx:  # the offer of another deal
            orders.confirm_order(other.deal.pk, offer_ref=self.quote.reference,
                                 customer_event_ref=foreign_event.reference, now=self.j.t + timedelta(minutes=10))
        self.assertEqual(ctx.exception.status, 403)
        self.assertEqual(Order.objects.count(), 0)

    def test_superseded_offer_cannot_be_accepted(self):
        from recovery.services import presentation, quoting

        _c, data = self.j.find(budget_paise=70_000 * RUPEE, verified=True)
        second = quoting.create_revised_quote(self.j.deal.pk, candidate_ref=data["candidates"][1]["candidate_ref"],
                                              now=self.j.t)[1]
        presentation.present_quote(second.pk, transport=self.j.transport, now=self.j.t)
        self.assertEqual(Quote.objects.get(pk=self.quote.pk).status, "superseded")
        self.assert_refused_without_effect("OFFER_EXPIRED_OR_SUPERSEDED")  # the old version's valid CONFIRM text
        self.assertEqual(EscalationCase.objects.count(), 0)  # superseded is not an expired acceptance
        fresh = self.j.accept(second, now=self.j.t + timedelta(minutes=6))
        code, data = self.confirm(quote=second, event=fresh)
        self.assertEqual((code, data["offer_ref"]), ("CONFIRMED", second.reference))

    def test_expired_offer_cannot_create_an_order_and_opens_a_case(self):
        exc = self.assert_refused_without_effect("OFFER_EXPIRED_OR_SUPERSEDED", now=self.quote.expires_at)
        self.assertTrue(exc.data.get("escalated"))
        self.assertEqual(EscalationCase.objects.filter(deal=self.j.deal, status="open").count(), 1)

    def test_just_before_expiry_is_accepted(self):
        event = self.j.say("CONFIRM %s" % self.quote.reference, now=self.quote.expires_at - timedelta(seconds=2))
        code, _data = self.confirm(event=event, now=self.quote.expires_at - timedelta(seconds=1))
        self.assertEqual(code, "CONFIRMED")

    def test_opt_out_before_confirmation_wins(self):
        self.j.say("Please stop messaging me", now=self.j.t + timedelta(minutes=8))
        self.assert_refused_without_effect("OPTED_OUT", now=self.j.t + timedelta(minutes=9))
        self.assertEqual(Order.objects.count(), 0)
        self.assertEqual(holds(), {k: (v[0], 0) for k, v in holds().items()})

    def test_suppressed_customer_cannot_confirm_even_when_the_deal_is_still_open(self):
        Customer.objects.filter(pk=self.j.cid).update(opted_out_at=self.j.t)  # e.g. suppressed by another channel
        self.assertEqual(Deal.objects.get(pk=self.j.deal.pk).status, DealStatus.RECOVERY_ACTIVE)
        self.assert_refused_without_effect("OPTED_OUT")

    def test_unprocessed_stop_evidence_is_honored_before_confirming(self):
        from recovery.models import SimulatedInboundMessage

        SimulatedInboundMessage.objects.create(  # a legacy row nobody has screened yet
            reference="LEG-STOP-1", conversation=self.j.conv, author="customer", text="STOP",
            received_at=self.j.t + timedelta(minutes=7), consent_basis=None)
        with self.assertRaises(ApiRefused) as ctx:
            self.confirm()
        self.assertEqual(ctx.exception.code, "OPTED_OUT")
        # the honored STOP stays committed even though the confirmation was refused
        self.assertIsNotNone(Customer.objects.get(pk=self.j.cid).opted_out_at)
        self.assertEqual((Order.objects.count(), Reservation.objects.count(), Deal.objects.get(
            pk=self.j.deal.pk).status), (0, 0, DealStatus.OPTED_OUT))
        self.assertEqual(sum(r for _o, r in holds().values()), 0)

    def test_escalated_deal_cannot_confirm(self):
        from recovery.services import escalation

        escalation.escalate(self.j.deal.pk, reason="other", source="staff", now=self.j.t)
        self.assert_refused_without_effect("ESCALATED")

    def test_committed_price_is_preserved_when_the_catalogue_price_rises(self):
        Product.objects.filter(sku="CPU-B1").update(net_unit_price_paise=1_800_000)
        code, data = self.confirm()
        self.assertEqual((code, data["total_payable_paise"]), ("CONFIRMED", TOTAL["B"]))
        self.assertEqual(OrderLine.objects.get(order__deal=self.j.deal, sku_snapshot="CPU-B1").line_net_paise,
                         1_483_051)

    def test_cost_increase_that_breaks_the_margin_policy_is_a_policy_conflict(self):
        Product.objects.filter(sku="CPU-B1").update(net_unit_cost_paise=1_600_000)  # above the committed price
        exc = self.assert_refused_without_effect("BUSINESS_POLICY_CHANGED")
        self.assertTrue(exc.data["escalated"])
        self.assertEqual(Deal.objects.get(pk=self.j.deal.pk).status, DealStatus.ESCALATED)

    def test_combined_margin_is_rechecked_with_the_current_delivery_cost(self):
        DeliveryZone.objects.filter(pin_code="999001").update(net_cost_paise=300_000)
        self.assert_refused_without_effect("BUSINESS_POLICY_CHANGED")

    def test_withdrawn_delivery_service_is_refused(self):
        DeliveryZone.objects.filter(pin_code="999001").update(enabled=False, retailer_backed=False)
        exc = self.assert_refused_without_effect("DELIVERY_UNSUPPORTED")
        self.assertEqual(EscalationCase.objects.get(deal=self.j.deal).reason, "delivery_unsupported")

    def test_revoked_configuration_is_refused(self):
        from recovery.models import CompatibilityConfiguration
        from recovery.services.verification import revoke_configuration

        cfg = self.quote.candidate.configuration
        revoke_configuration(cfg.pk, expected_revision=cfg.evidence_revision, actor="test")
        self.assert_refused_without_effect("UNSUPPORTED_DATA")

    def test_insufficient_stock_rolls_everything_back_and_escalates(self):
        stock("MB-B1", on_hand=0)  # one required component is unavailable (sold elsewhere); others in stock
        snapshot_holds = holds()
        exc = self.assert_refused_without_effect("STOCK_CHANGED")
        self.assertEqual(exc.data["skus"], ["MB-B1"])
        self.assertEqual(holds(), snapshot_holds)  # no partial reservation of the other five components
        self.assertEqual(Reservation.objects.count(), 0)
        case = EscalationCase.objects.get(deal=self.j.deal)
        self.assertEqual((case.status, case.reason), ("open", "other"))
        self.assertIn("MB-B1", case.summary)

    def test_failure_after_stock_was_updated_leaves_no_partial_state(self):
        before = (holds(), state(self.j.deal))

        def explode(name):
            raise RuntimeError("TEST-ONLY failure after the holds were written")

        with _hooks.installed(**{"order.stock_reserved": explode}), self.assertRaises(RuntimeError):
            self.confirm()
        self.assertEqual((holds(), state(self.j.deal)), before)
        code, _ = self.confirm()  # the retry after the failure succeeds exactly once
        self.assertEqual(code, "CONFIRMED")
        self.assertEqual(Order.objects.count(), 1)
        self.assertEqual(sum(r for _o, r in holds().values()), 6)

    def test_inventory_never_goes_negative_available(self):
        self.confirm()
        for inv in Inventory.objects.all():
            self.assertGreaterEqual(inv.on_hand - inv.reserved, 0)


class ReleaseReservation(TestCase):
    def setUp(self):
        self.j = Journey()
        self.t = self.j.t + timedelta(minutes=10)
        self.quote = self.j.offer()
        orders.confirm_order(self.j.deal.pk, offer_ref=self.quote.reference,
                             customer_event_ref=self.j.accept(self.quote).reference, now=self.t)
        self.order = Order.objects.get(deal=self.j.deal)

    def test_release_frees_only_this_reservation_and_is_idempotent(self):
        other = Journey()  # a second order for the same SKUs
        q2 = other.offer()
        orders.confirm_order(other.deal.pk, offer_ref=q2.reference, customer_event_ref=other.accept(q2).reference,
                             now=self.t)
        self.assertEqual(holds()["CPU-B1"], (5, 2))
        order, released = release.release_reservation(self.order.pk, actor="staff-a", reason="customer called", now=self.t)
        self.assertTrue(released)
        self.assertEqual(holds()["CPU-B1"], (5, 1))  # the other order's hold is untouched
        self.assertEqual(Reservation.objects.get(order=other.deal.order).status, "active")
        events = BusinessEvent.objects.count()
        for _ in range(3):  # repeated release never frees more stock
            self.assertFalse(release.release_reservation(self.order.pk, actor="staff-b", reason="again",
                                                         now=self.t + DAY)[1])
        self.assertEqual(holds()["CPU-B1"], (5, 1))
        self.assertEqual(BusinessEvent.objects.count(), events)
        order.refresh_from_db()
        self.assertEqual((order.status, order.released_by, order.release_reason, order.payment_status),
                         ("released", "staff-a", "customer called", "pending"))
        self.assertEqual(Deal.objects.get(pk=self.j.deal.pk).status, DealStatus.CONFIRMED)  # never reopened
        self.assertEqual(Order.objects.filter(deal=self.j.deal).count(), 1)

    def test_replay_after_release_reports_the_current_status_and_releases_nothing_again(self):
        release.release_reservation(self.order.pk, actor="staff-a", reason="stock needed elsewhere", now=self.t)
        code, data = orders.confirm_order(self.j.deal.pk, offer_ref=self.quote.reference,
                                          customer_event_ref=self.order.acceptance_event.reference,
                                          now=self.t + DAY)
        self.assertEqual((code, data["status"]), ("ALREADY_CONFIRMED", "released"))
        self.assertEqual(holds()["CPU-B1"], (5, 0))

    def test_release_needs_actor_and_reason(self):
        for actor, reason in (("", "x"), ("staff", ""), ("staff", "   ")):
            with self.subTest(actor=actor, reason=reason), self.assertRaises(release.ReleaseRefused):
                release.release_reservation(self.order.pk, actor=actor, reason=reason)
        self.assertEqual(Reservation.objects.get(order=self.order).status, "active")

    def test_overdue_flag_is_computed_and_never_releases_anything(self):
        self.assertFalse(self.order.review_overdue(self.order.review_due_at - timedelta(seconds=1)))
        self.assertTrue(self.order.review_overdue(self.order.review_due_at))
        dispatch.run_cycle(now=self.order.review_due_at + DAY)  # the worker does not touch it
        self.assertEqual(Reservation.objects.get(order=self.order).status, "active")
        self.assertEqual(holds()["CPU-B1"], (5, 1))

    def test_database_rejects_inconsistent_inventory(self):
        from django.db import IntegrityError, transaction

        with self.assertRaises(IntegrityError), transaction.atomic():
            Inventory.objects.filter(product__sku="CPU-B1").update(reserved=6)  # reserved > on_hand
        with self.assertRaises(IntegrityError), transaction.atomic():
            Order.objects.filter(pk=self.order.pk).update(payment_status="paid")
        with self.assertRaises(IntegrityError), transaction.atomic():
            Order.objects.filter(pk=self.order.pk).update(status="released")  # release needs its audit fields


class AdminRelease(TestCase):
    def setUp(self):
        self.j = Journey()
        quote = self.j.offer()
        orders.confirm_order(self.j.deal.pk, offer_ref=quote.reference,
                             customer_event_ref=self.j.accept(quote).reference, now=self.j.t + timedelta(minutes=10))
        self.order = Order.objects.get(deal=self.j.deal)

    def staff(self, name, perms):
        user = User.objects.create_user(name, password="TEST-ONLY-staff-pass", is_staff=True)
        user.user_permissions.set(Permission.objects.filter(content_type__app_label="recovery", codename__in=perms))
        client = Client()
        client.force_login(user)
        return client

    def post(self, client, reason="customer cancelled by phone"):
        return client.post("/admin/recovery/order/", {
            "action": "release_selected_reservations", "_selected_action": [self.order.pk],
            "release_reason": reason})

    def test_staff_with_change_permission_releases_through_the_admin_action(self):
        r = self.post(self.staff("changer", ["view_order", "change_order"]))
        self.assertEqual(r.status_code, 302)
        self.assertEqual(Reservation.objects.get(order=self.order).status, "released")
        self.assertEqual(holds()["CPU-B1"], (5, 0))
        self.assertEqual(Order.objects.get(pk=self.order.pk).released_by, "changer")

    def test_view_only_staff_cannot_release_and_a_reason_is_required(self):
        self.post(self.staff("viewer", ["view_order"]))
        self.assertEqual(Reservation.objects.get(order=self.order).status, "active")
        self.post(self.staff("changer", ["view_order", "change_order"]), reason="")
        self.assertEqual(Reservation.objects.get(order=self.order).status, "active")

    def test_orders_cannot_be_edited_or_deleted_in_the_admin(self):
        client = self.staff("changer", ["view_order", "change_order", "delete_order"])
        self.assertEqual(client.get("/admin/recovery/order/add/").status_code, 403)
        client.post("/admin/recovery/order/%d/change/" % self.order.pk, {"status": "released"})
        client.post("/admin/recovery/order/%d/delete/" % self.order.pk, {"post": "yes"})
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, "confirmed")
        r = client.get("/admin/recovery/order/")
        self.assertContains(r, self.order.reference)

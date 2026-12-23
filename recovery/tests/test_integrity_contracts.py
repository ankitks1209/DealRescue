"""Integrity cycle: the confirmed defects F01-F17 and F23 as behavioural
contracts (docs/evidence/integrity/00_ownership_matrix.md). Written and run
RED against HEAD 652324f before any production change.
"""
from datetime import timedelta
from unittest import mock

from django.contrib.auth.models import Permission, User
from django.db import IntegrityError, connection, transaction
from django.test import Client, TestCase, TransactionTestCase

from recovery import seeding
from recovery.models import (
    BusinessEvent, Deal, DealStatus, EscalationCase, Inventory, Order, Product, Quote, QuoteCandidate,
    ReservationLine,
)
from recovery.providers.simulated import SimulatedTransport
from recovery.services import _hooks, dispatch, orders, presentation, quoting
from recovery.services.errors import ApiRefused
from recovery.tests.helpers import DAY
from recovery.tests.m34_support import DEMO_REQ, Journey, RUPEE, TOTAL
from recovery.tests.test_m2_concurrency import Gate, Runner, wait_for_lock_waiter

CORE_B = ("CASE-1", "CPU-B1", "MB-B1", "PSU-1", "RAM-16", "SSD-512")


def holds():
    return {i.product.sku: (i.on_hand, i.reserved) for i in Inventory.objects.select_related("product")}


def check_deferred_constraints():
    """Evaluate deferred constraint triggers now (a TestCase never commits)."""
    with transaction.atomic(), connection.cursor() as cur:
        cur.execute("SET CONSTRAINTS ALL IMMEDIATE")


def confirmed_journey():
    j = Journey()
    quote = j.offer()
    orders.confirm_order(j.deal.pk, offer_ref=quote.reference, customer_event_ref=j.accept(quote).reference,
                         now=j.t + timedelta(minutes=10))
    return j, quote


def refused(call):
    try:
        call()
    except ApiRefused as exc:
        return exc
    raise AssertionError("not refused")


# --- WP A: inventory ownership ---------------------------------------------------
class InventoryOwnership(TestCase):
    def test_f01_reseed_never_overwrites_active_holds(self):
        confirmed_journey()
        before = holds()
        try:
            seeding.load_all()
        except seeding.SeedError:
            pass
        self.assertEqual(holds(), before, "the reseed changed stock that is reserved for an order")
        self.assertEqual(holds()["CPU-B1"], (5, 1))

    def test_f02_admin_inventory_edit_cannot_overwrite_reservations_or_identity(self):
        confirmed_journey()
        inv = Inventory.objects.get(product__sku="CPU-B1")
        other = Product.objects.get(sku="CPU-A1")
        user = User.objects.create_user("stock-clerk", password="TEST-ONLY-pass-1234", is_staff=True)
        user.user_permissions.set(Permission.objects.filter(codename__in=["view_inventory", "change_inventory",
                                                                          "delete_inventory"]))
        client = Client()
        client.force_login(user)
        client.post("/admin/recovery/inventory/%d/change/" % inv.pk,
                    {"product": inv.product_id, "on_hand": 9, "reserved": 0})
        client.post("/admin/recovery/inventory/%d/change/" % inv.pk,
                    {"product": other.pk, "on_hand": 5, "reserved": 1})
        client.post("/admin/recovery/inventory/%d/delete/" % inv.pk, {"post": "yes"})
        inv = Inventory.objects.filter(pk=inv.pk).select_related("product").first()
        self.assertIsNotNone(inv, "an inventory row holding a reservation was deleted")
        self.assertEqual((inv.product.sku, inv.reserved), ("CPU-B1", 1))

    def test_f04_reserved_cannot_drift_from_reservation_lines(self):
        confirmed_journey()
        for change in (dict(reserved=0), dict(reserved=2, on_hand=5)):
            with self.subTest(change=change), self.assertRaises(IntegrityError), transaction.atomic():
                Inventory.objects.filter(product__sku="CPU-B1").update(**change)
                check_deferred_constraints()
        with self.assertRaises(IntegrityError), transaction.atomic():  # a hold without inventory accounting
            ReservationLine.objects.filter(product__sku="CPU-B1").update(quantity=2)
            check_deferred_constraints()
        self.assertEqual(holds()["CPU-B1"], (5, 1))


# --- WP B: customer and commercial authority ------------------------------------
class CommercialAuthority(TestCase):
    def setUp(self):
        self.j = Journey()

    def test_f06_agent_hint_cannot_relax_established_hard_requirements(self):
        self.assertEqual(self.j.find()[0], "OK")
        for relaxed in ({"min_ram_gb": None}, {"min_ram_gb": 8}, {"budget_paise": 70_000 * RUPEE},
                        {"budget_includes_delivery": False}):
            with self.subTest(relaxed=relaxed):
                try:
                    code, data = self.j.find(**relaxed)
                except ApiRefused as exc:
                    code = exc.code
                self.assertEqual(code, "REQUIREMENT_CHANGE_UNVERIFIED")
        # Corrected (release closure, §1a): the unconfirmed proposals are stored as such; the authoritative
        # set is the latest *confirmed* brief, which must be unchanged.
        latest = self.j.deal.requirement_sets.filter(status="confirmed").order_by("-revision").first()
        self.assertEqual((latest.revision, latest.data["min_ram_gb"], latest.data["budget_paise"]),
                         (1, 16, 54_000 * RUPEE))
        self.assertEqual(self.j.find(budget_paise=53_900 * RUPEE)[0], "OK")  # tightening is allowed

    def test_f07_future_dated_confirmation_is_refused(self):
        quote = self.j.offer()
        future = self.j.accept(quote, now=self.j.t + timedelta(hours=2))
        exc = refused(lambda: orders.confirm_order(self.j.deal.pk, offer_ref=quote.reference,
                                                   customer_event_ref=future.reference,
                                                   now=self.j.t + timedelta(minutes=10)))
        self.assertEqual(exc.code, "ACCEPTANCE_UNVERIFIED")
        self.assertEqual(Order.objects.count(), 0)

    def test_f09_expired_commercial_window_is_not_revived_by_a_revised_quote(self):
        original = Quote.objects.get(deal=self.j.deal, kind="original")
        late = original.expires_at + timedelta(minutes=1)
        exc = refused(lambda: self.j.find(now=late))
        self.assertEqual(exc.code, "OFFER_EXPIRED_OR_SUPERSEDED")
        code, data = self.j.find()  # candidate found while the window was open
        exc = refused(lambda: quoting.create_revised_quote(
            self.j.deal.pk, candidate_ref=data["candidates"][0]["candidate_ref"], now=late))
        self.assertEqual(exc.code, "OFFER_EXPIRED_OR_SUPERSEDED")
        self.assertFalse(Quote.objects.filter(deal=self.j.deal, kind="revised").exists())

    def test_f10_customer_decline_after_confirm_blocks_the_order(self):
        quote = self.j.offer()
        accept = self.j.accept(quote)
        self.j.say("Not interested", now=self.j.t + timedelta(minutes=6))
        exc = refused(lambda: orders.confirm_order(self.j.deal.pk, offer_ref=quote.reference,
                                                   customer_event_ref=accept.reference,
                                                   now=self.j.t + timedelta(minutes=10)))
        self.assertEqual(exc.code, "ACCEPTANCE_WITHDRAWN")
        self.assertEqual((Order.objects.count(), holds()["CPU-B1"]), (0, (5, 0)))

    def test_f11_offer_on_superseded_requirements_cannot_be_confirmed(self):
        quote = self.j.offer()
        self.j.find(budget_paise=53_900 * RUPEE)  # the customer tightened the budget after the offer
        accept = self.j.accept(quote)
        exc = refused(lambda: orders.confirm_order(self.j.deal.pk, offer_ref=quote.reference,
                                                   customer_event_ref=accept.reference,
                                                   now=self.j.t + timedelta(minutes=10)))
        self.assertEqual(exc.code, "OFFER_EXPIRED_OR_SUPERSEDED")
        self.assertEqual(Order.objects.count(), 0)


class DecisionTimeAfterLocks(TransactionTestCase):
    """F08: expiry is evaluated at the guarded decision, after the lock wait."""

    def test_f08_confirmation_that_waited_past_expiry_is_refused(self):
        j = Journey()
        quote = j.offer()
        accept = j.accept(quote, now=quote.expires_at - timedelta(minutes=2))
        clock = [quote.expires_at - timedelta(minutes=1)]
        gate, run = Gate("holder"), Runner()

        def hold_customer_lock():
            from recovery.services.escalation import escalate  # noqa: F401  (import before locking)
            from recovery.models import Customer

            with transaction.atomic():
                Customer.objects.select_for_update().get(pk=j.cid)
                gate("holder")

        with mock.patch("django.utils.timezone.now", lambda: clock[0]):
            run.start("holder", hold_customer_lock)
            self.assertTrue(gate.reached.wait(10))
            run.start("confirm", lambda: orders.confirm_order(j.deal.pk, offer_ref=quote.reference,
                                                              customer_event_ref=accept.reference))
            wait_for_lock_waiter()
            clock[0] = quote.expires_at + timedelta(seconds=1)  # the lock wait outlasted the offer
            gate.release.set()
            run.join()
        self.assertIsInstance(run.errors.get("confirm"), ApiRefused, run.errors)
        self.assertEqual(run.errors["confirm"].code, "OFFER_EXPIRED_OR_SUPERSEDED")
        self.assertEqual(Order.objects.count(), 0)


# --- WP C: quotation correctness -----------------------------------------------
class QuotationContracts(TestCase):
    def setUp(self):
        self.j = Journey()

    def test_f12_candidate_is_bound_to_cost_and_policy_versions_not_only_total(self):
        code, data = self.j.find()
        ref = data["candidates"][0]["candidate_ref"]
        Product.objects.filter(sku="CPU-B1").update(net_unit_cost_paise=1_305_000)  # price and total unchanged
        exc = refused(lambda: quoting.create_revised_quote(self.j.deal.pk, candidate_ref=ref, now=self.j.t))
        self.assertEqual(exc.code, "STALE_CANDIDATE")

    def test_f13_removal_semantics(self):
        try:  # a core component cannot be removed by request
            code, data = self.j.find(permitted_removals=["CPU-A1"], remove_items=["CPU-A1"])
        except quoting.RequirementsInvalid:
            code = "INVALID"
        self.assertEqual(code, "NEED_CLARIFICATION")
        # permitted (optional) removal: both keeping and removing the monitor are evaluated
        code, data = self.j.find(budget_paise=80_000 * RUPEE, verified=True)
        # 4 verified configurations x {keep, drop} the monitor
        self.assertEqual(data.get("combinations"), 8, "the optional monitor removal was applied as a forced removal")
        kept = [r for r in data["rejected"] if r.get("dropped") == []]  # B/8 GB with the monitor: fails RAM only
        self.assertEqual([r["reasons"] for r in kept], [["ram_below_minimum:8<16"]])
        # explicit removal is always applied
        code, data = self.j.find(budget_paise=80_000 * RUPEE, permitted_removals=None, remove_items=["MON-1"],
                                 verified=True)
        self.assertTrue(all("MON-1" not in [l["sku"] for l in c["lines"]] for c in data["candidates"]))

    def test_f15_missing_authoritative_data_is_not_infeasibility(self):
        Inventory.objects.filter(product__sku="CPU-B1").delete()  # no stock record at all
        code, data = self.j.find()
        self.assertEqual(code, "UNSUPPORTED_DATA")
        self.assertFalse(data.get("proven_minimum"))

    def test_f16_savings_use_the_original_quotation_snapshot(self):
        Product.objects.filter(sku="MON-1").update(net_unit_price_paise=100_000)  # monitor repriced after issuance
        code, data = self.j.find()
        top = data["candidates"][0]
        self.assertEqual(top["reference_total_payable_paise"], TOTAL["A"])  # 65,000 - 7,500 snapshot + 250
        self.assertEqual(top["savings_vs_reference_paise"], TOTAL["A"] - TOTAL["B"])

    def test_f17_incomplete_search_opens_a_retailer_review(self):
        from django.conf import settings
        from django.test import override_settings

        with override_settings(RECOVERY=dict(settings.RECOVERY, SEARCH_MAX_COMBINATIONS=2)):
            code, data = self.j.find(budget_paise=70_000 * RUPEE)
        self.assertEqual(code, "SEARCH_INCOMPLETE")
        self.assertEqual(EscalationCase.objects.filter(deal=self.j.deal, status="open").count(), 1)


# --- WP D (defect part): bounded presentation reconciliation -------------------------
class PresentationReconciliation(TestCase):
    def test_f23_uncertain_send_is_reconciled_not_resent(self):
        j = Journey()
        code, data = j.find()
        _c, quote = quoting.create_revised_quote(j.deal.pk, candidate_ref=data["candidates"][0]["candidate_ref"],
                                                 now=j.t)
        timeout = SimulatedTransport(send="timeout")  # the provider received it; the caller was told nothing
        self.assertEqual(presentation.present_quote(quote.pk, transport=timeout, now=j.t)[0], "OFFER_NOT_PRESENTED")
        presentation.present_quote(quote.pk, transport=timeout, now=j.t + timedelta(minutes=1))
        self.assertEqual(len(timeout.sent), 1, "an ambiguous send was repeated blindly")
        dispatch.run_cycle(transport=timeout, now=j.t + timedelta(minutes=2))  # bounded lookup
        self.assertEqual(Quote.objects.get(pk=quote.pk).status, "presented")

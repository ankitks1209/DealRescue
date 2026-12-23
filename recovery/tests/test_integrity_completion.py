"""Integrity cycle WP D and the remaining contracts: retailer discounts,
original acceptance, verified delivery address, oracle, scope comparisons,
presentation reconciliation, atomic refusal cases, qualification controls,
inventory services and Admin, decline paths. Persisted outcomes only.
"""
from datetime import timedelta
from unittest import mock

from django.contrib.auth.models import Permission, User
from django.db import IntegrityError, transaction
from django.test import Client, TestCase, TransactionTestCase, override_settings

from recovery.models import (
    BusinessEvent, CompatibilityConfiguration, Customer, Deal, DealStatus, EscalationCase, Inventory, LineDiscount,
    Order, Product, QualificationRun, Quote, QuoteLine,
)
from recovery.providers.simulated import SimulatedTransport
from recovery.services import (
    _hooks, comparison, delivery, discounts, dispatch, inventory, orders, presentation, qualification, quoting,
)
from recovery.services.errors import ApiRefused
from recovery.tests.helpers import DAY
from recovery.tests.m34_support import SIM, Journey, RUPEE, TOTAL, config_key, stock, verify_address
from recovery.tests.quote_oracle import Oracle
from recovery.tests.test_m2_concurrency import Gate, Runner, wait_for_lock_waiter


def refused(call):
    try:
        call()
    except ApiRefused as exc:
        return exc
    raise AssertionError("not refused")


def holds():
    return {i.product.sku: (i.on_hand, i.reserved) for i in Inventory.objects.select_related("product")}


def confirm(j, quote, minutes=10, event=None):
    return orders.confirm_order(j.deal.pk, offer_ref=quote.reference,
                                customer_event_ref=(event or j.accept(quote)).reference,
                                now=j.t + timedelta(minutes=minutes))


# --- F18: retailer-approved exact discounts ------------------------------------------
@override_settings(INTEGRATION_SIMULATOR_SECRET=SIM)
class RetailerDiscounts(TestCase):
    def setUp(self):
        self.j = Journey()

    # Corrected contract (release closure, §4e): an approval names the exact source version, line and amount
    # and issues the one replacement it authorizes; it no longer applies to any later offer of the deal.
    def approve(self, quote, sku, amount, by="manager-a"):
        return discounts.approve(source_quote_id=quote.pk, sku=sku, amount_net_paise=amount, approved_by=by,
                                 reason="TEST-ONLY match offer", now=self.j.t)

    def present(self, quote):
        return presentation.present_quote(quote.pk, transport=self.j.transport, now=self.j.t)[1]

    def test_exact_discount_is_applied_taxed_on_the_discounted_net_and_carried_to_the_order(self):
        source = self.j.offer()
        discount, quote = self.approve(source, "CPU-B1", 50_000)
        line = QuoteLine.objects.get(quote=quote, sku_snapshot="CPU-B1")
        # hand-derived: (1,483,051 - 50,000) = 1,433,051 net; 18 % = 257,949.18 -> 257,949; line 1,691,000
        self.assertEqual((line.line_net_paise, line.line_tax_paise, line.discount_net_paise),
                         (1_433_051, 257_949, 50_000))
        self.assertEqual(quote.total_payable_paise, TOTAL["B"] - 59_000)
        self.assertEqual((discount.replacement_total_paise, discount.source_quote_id, quote.replaces_id),
                         (TOTAL["B"] - 59_000, source.pk, source.pk))
        self.assertEqual(Quote.objects.get(pk=source.pk).status, "superseded")
        quote = self.present(quote)
        self.assertIn("retailer discount INR 500.00", presentation.offer_text(quote))
        code, data = confirm(self.j, quote)
        self.assertEqual((code, data["total_payable_paise"]), ("CONFIRMED", TOTAL["B"] - 59_000))
        self.assertEqual(Order.objects.get().lines.get(sku_snapshot="CPU-B1").discount_net_paise, 50_000)

    def test_no_stacking_and_no_margin_override(self):
        source = self.j.offer()
        with self.assertRaises(discounts.DiscountRefused):  # 300,000 off breaks the 8 % merchandise margin
            self.approve(source, "CPU-B1", 300_000)
        self.assertEqual((LineDiscount.objects.count(), Quote.objects.get(pk=source.pk).status), (0, "presented"))
        _d, replacement = self.approve(source, "CPU-B1", 50_000)
        with self.assertRaises(discounts.DiscountRefused):  # the discounted line cannot be discounted again
            self.approve(replacement, "CPU-B1", 1_000, by="manager-b")
        with self.assertRaises(IntegrityError), transaction.atomic():  # the database refuses stacking too
            LineDiscount.objects.create(deal=self.j.deal, product=Product.objects.get(sku="CPU-B1"),
                                        amount_net_paise=1, reason="x", approved_by="y", approved_at=self.j.t,
                                        source_quote=replacement, source_line=replacement.lines.first(),
                                        terms_key="x", replacement_total_paise=1)

    def test_revoked_discount_after_presentation_blocks_the_order_and_opens_a_case(self):
        source = self.j.offer()
        d, quote = self.approve(source, "CPU-B1", 50_000)
        quote = self.present(quote)
        discounts.revoke(d.pk, actor="manager-a")
        exc = refused(lambda: confirm(self.j, quote))
        self.assertEqual((exc.code, exc.data["escalated"]), ("BUSINESS_POLICY_CHANGED", True))
        self.assertEqual(Order.objects.count(), 0)
        self.assertEqual(EscalationCase.objects.get(deal=self.j.deal).reason, "price_concession")

    def test_the_agent_has_no_discount_path(self):
        event = self.j.say("give me a discount")
        r = self.j.api("find_alternatives", {"requirements": {"fulfilment": "pickup", "discount_paise": 5000},
                                             "source_event_ref": event.reference})
        self.assertEqual(r.status_code, 400)
        self.assertEqual(LineDiscount.objects.count(), 0)


# --- F19: original quotation acceptance ----------------------------------------------
@override_settings(INTEGRATION_SIMULATOR_SECRET=SIM)
class OriginalAcceptance(TestCase):
    def test_original_offer_is_presented_with_exact_snapshot_terms_and_accepted(self):
        j = Journey(real_clock=True)
        Product.objects.filter(sku="CPU-A1").update(net_unit_price_paise=1_800_000)  # catalogue changed later
        r = j.api("present_original_offer", {})
        self.assertEqual((r.status_code, r.json()["code"], r.json()["data"]["presented"]), (200, "OK", True))
        original = Quote.objects.get(deal=j.deal, kind="original")
        self.assertEqual((original.status, original.total_payable_paise), ("presented", 65_000 * RUPEE))
        self.assertIn("Pickup from the store", original.presented_message.body)
        accept = j.say("CONFIRM %s" % original.reference)
        r = j.api("confirm_order", {"offer_ref": original.reference, "customer_event_ref": accept.reference})
        self.assertEqual((r.status_code, r.json()["code"]), (200, "CONFIRMED"))
        order = Order.objects.get(deal=j.deal)
        self.assertEqual((order.total_payable_paise, order.fulfilment, order.payment_status),
                         (65_000 * RUPEE, "pickup", "pending"))  # the snapshot price, never repriced
        self.assertIn("MON-1", [l.sku_snapshot for l in order.lines.all()])
        self.assertEqual(holds()["MON-1"], (3, 1))

    def test_original_cannot_be_presented_or_accepted_once_a_revised_version_exists(self):
        j = Journey()
        presentation.present_quote(Quote.objects.get(deal=j.deal, kind="original").pk, transport=j.transport, now=j.t)
        original = Quote.objects.get(deal=j.deal, kind="original")
        stale_accept = j.accept(original)
        j.offer()  # a revised version supersedes the presented original
        original.refresh_from_db()
        self.assertEqual(original.status, "superseded")
        exc = refused(lambda: orders.confirm_order(j.deal.pk, offer_ref=original.reference,
                                                   customer_event_ref=stale_accept.reference,
                                                   now=j.t + timedelta(minutes=10)))
        self.assertEqual(exc.code, "OFFER_EXPIRED_OR_SUPERSEDED")

    def test_original_without_a_verified_core_cannot_be_ordered(self):
        j = Journey(verify=("A512", "B", "B8"))  # the original core (A, 1 TB) is not verified
        original = Quote.objects.get(deal=j.deal, kind="original")
        # Corrected (release closure, §2b): the shared safeguards now refuse it already at presentation,
        # so it can never reach confirmation; the refusal and its case are unchanged.
        exc = refused(lambda: presentation.present_quote(original.pk, transport=j.transport, now=j.t))
        self.assertEqual((exc.code, exc.data["escalated"]), ("UNSUPPORTED_DATA", True))
        self.assertEqual((Order.objects.count(), Quote.objects.get(pk=original.pk).status), (0, "issued"))


# --- F20: verified delivery address ---------------------------------------------------
class DeliveryAddressAuthority(TestCase):
    def test_offer_carries_the_verified_address_and_a_changed_address_blocks_the_order(self):
        j = Journey()
        quote = j.offer()
        self.assertIn("SYNTHETIC test address, block 999001", presentation.offer_text(quote))
        self.assertEqual(quote.delivery_address.pin_code, "999001")
        verify_address(j.cid, pin="999001")  # re-verified: the presented address is no longer the active one
        exc = refused(lambda: confirm(j, quote))
        self.assertEqual((exc.code, exc.data["escalated"]), ("DELIVERY_UNSUPPORTED", True))
        self.assertEqual(Order.objects.count(), 0)

    def test_pin_hint_must_match_the_verified_address(self):
        j = Journey()
        code, data = j.find(destination_pin="999002")
        self.assertEqual((code, data["missing"]), ("NEED_CLARIFICATION", ["destination_pin"]))


# --- F21: independent oracle -------------------------------------------------------------
class OracleAgreement(TestCase):
    VERIFIED = ("A-NO-MONITOR", "A-SSD512", "B-SWAP", "B-RAM8")
    CASES = {
        "demo 54,000 delivered, 16 GB, monitor optional": dict(
            fulfilment="delivery", destination_pin="999001", budget_paise=5_400_000, min_ram_gb=16,
            permitted_removals=["MON-1"]),
        "pickup 58,000, 16 GB, monitor optional": dict(
            fulfilment="pickup", budget_paise=5_800_000, min_ram_gb=16, permitted_removals=["MON-1"]),
        "delivered, no budget, owns a monitor": dict(fulfilment="delivery", destination_pin="999001",
                                                     owned_roles=["monitor"]),
        "delivered 70,000, 16 GB, monitor optional": dict(
            fulfilment="delivery", destination_pin="999001", budget_paise=7_000_000, min_ram_gb=16,
            permitted_removals=["MON-1"]),
        "boundary 49,250 delivered, no RAM minimum, monitor removed": dict(
            fulfilment="delivery", destination_pin="999001", budget_paise=4_925_000, remove_items=["MON-1"]),
    }

    def test_production_search_equals_the_exhaustive_oracle(self):
        oracle = Oracle(self.VERIFIED)
        oracle.self_check()
        j = Journey()
        original_lines = [(l.sku_snapshot, l.quantity) for l in Quote.objects.get(deal=j.deal, kind="original").lines.all()]
        for name, raw in self.CASES.items():
            with self.subTest(case=name):
                req, missing = quoting.normalize_requirements(raw)
                ctx, problem = quoting.context(quoting.Original.of_deal(j.deal), req, deal_id=j.deal.pk,
                                               customer_id=j.cid)
                self.assertIsNone(problem)
                found = quoting.search(ctx)
                feasible, rejected = oracle.enumerate(original_lines, raw)
                self.assertEqual([(c["canonical_key"], c["total"]) for c in found["candidates"]],
                                 [(r["key"], r["total"]) for r in feasible])
                self.assertEqual(found["combinations"], len(feasible) + len(rejected))
                self.assertEqual(found["complete"], True)
                self.assertEqual(found["code"], "OK" if feasible else "NO_FEASIBLE_OFFER")

    def test_hand_derived_demo_totals(self):
        oracle = Oracle(self.VERIFIED)
        feasible, rejected = oracle.enumerate(
            [(s, 1) for s in ("CPU-A1", "MB-A1", "RAM-16", "SSD-1T", "PSU-1", "CASE-1", "MON-1")],
            dict(fulfilment="delivery", destination_pin="999001", remove_items=["MON-1"]))
        expected = oracle.expected["demo_totals_paise"]
        self.assertEqual(sorted(r["total"] for r in feasible), sorted([expected["B8_delivered_no_monitor"],
                                                          expected["B_delivered_no_monitor"],
                                                          expected["A512_delivered_no_monitor"],
                                                          expected["A_delivered_no_monitor"]]))


# --- F22: bounded versus expanded comparison ---------------------------------------------
class ScopeComparison(TestCase):
    def test_catalogue_delivery_and_combined_comparisons_on_identical_inputs(self):
        Journey()  # catalogue with the four TEST-ONLY verified configurations
        before = (holds(), BusinessEvent.objects.count(), Quote.objects.count())
        report = comparison.compare()
        cat = report["catalogue_only"]
        self.assertEqual((cat["bounded"]["best"]["total_payable_paise"], cat["expanded"]["best"]["total_payable_paise"]),
                         (55_000 * RUPEE, 53_500 * RUPEE))  # family A 512 GB vs family B, both pickup
        self.assertEqual(cat["expanded_saves_paise"], 1_500 * RUPEE)
        dev = report["delivery_only"]
        self.assertEqual((dev["pickup"]["best"]["total_payable_paise"], dev["delivery"]["best"]["total_payable_paise"]),
                         (57_500 * RUPEE, TOTAL["A"]))
        self.assertEqual(dev["delivery_adds_paise"], 250 * RUPEE)
        comb = report["combined"]
        self.assertEqual(comb["bounded"]["code"], "DELIVERY_UNSUPPORTED")
        self.assertEqual(comb["bounded_pickup"]["code"], "NO_FEASIBLE_OFFER")  # A/512 GB pickup 55,000 > 54,000
        self.assertEqual(comb["expanded"]["best"]["total_payable_paise"], TOTAL["B"])
        self.assertTrue(comb["incremental_recovery"].startswith("expanded scope yields an offer"))
        self.assertEqual((holds(), BusinessEvent.objects.count(), Quote.objects.count()), before)  # read-only


# --- F23: bounded presentation reconciliation ---------------------------------------------
class PresentationProtocol(TestCase):
    def prepared(self):
        j = Journey()
        _c, data = j.find()
        return j, quoting.create_revised_quote(j.deal.pk, candidate_ref=data["candidates"][0]["candidate_ref"],
                                               now=j.t)[1]

    def test_unknown_outcome_after_bounded_lookups_opens_a_case_and_never_resends(self):
        j, quote = self.prepared()
        lost = SimulatedTransport(send="timeout_not_received", lookup=False)  # no lookup support at all
        presentation.present_quote(quote.pk, transport=lost, now=j.t)
        for n in range(4):
            dispatch.run_cycle(transport=lost, now=j.t + timedelta(minutes=10 * (n + 1)))
        quote.refresh_from_db()
        self.assertEqual((quote.status, quote.presentation_state, quote.presentation_lookups),
                         ("prepared", "uncertain", 3))
        self.assertEqual(len(lost.sent), 1)
        self.assertEqual(EscalationCase.objects.get(deal=j.deal).reason, "dispatch_uncertain")

    def test_confirmed_not_sent_opens_a_case(self):
        j, quote = self.prepared()
        presentation.present_quote(quote.pk, transport=SimulatedTransport(send="timeout_not_received"), now=j.t)
        dispatch.run_cycle(transport=SimulatedTransport(), now=j.t + timedelta(minutes=1))
        quote.refresh_from_db()
        self.assertEqual(quote.presentation_state, "failed")
        self.assertEqual(EscalationCase.objects.get(deal=j.deal).reason, "dispatch_failed")


# --- F24: atomic refusal and case ----------------------------------------------------------
class AtomicRefusalCase(TestCase):
    def test_the_case_commits_with_the_refusal_even_if_the_handoff_fails(self):
        j = Journey()
        quote = j.offer()
        stock("CPU-B1", on_hand=0)
        broken = SimulatedTransport(handoff="failed")
        with mock.patch("recovery.services.escalation.get_transport", lambda: broken):
            exc = refused(lambda: confirm(j, quote))
        case = EscalationCase.objects.get(deal=j.deal)
        self.assertEqual((exc.code, exc.data["case_reference"]), ("STOCK_CHANGED", case.reference))
        self.assertEqual((case.status, case.handoff_status), ("open", "failed"))
        self.assertEqual(Deal.objects.get(pk=j.deal.pk).status, DealStatus.ESCALATED)


# --- F25: restricted live qualification controls -----------------------------------------
class QualificationControls(TestCase):
    def setUp(self):
        self.j = Journey()
        self.quote = self.j.offer()
        self.event = self.j.accept(self.quote)

    def live_confirm(self, minutes=10):
        return orders.confirm_order(self.j.deal.pk, offer_ref=self.quote.reference,
                                    customer_event_ref=self.event.reference,
                                    now=self.j.t + timedelta(minutes=minutes), live=True)

    # Corrected setup (release closure, §6 quarantine): runs can only be opened with live mode on, so every
    # run in these tests is opened under an explicit LIVE_MODE_ENABLED override.
    def open_run(self, deal=None, minutes=60):
        with override_settings(LIVE_MODE_ENABLED=True):
            return self._open_run(deal, minutes)

    def _open_run(self, deal=None, minutes=60):
        return qualification.open_run(deal_id=(deal or self.j.deal).pk, operator="operator-a", revision="TEST",
                                      provider_account="TEST-ACCOUNT", sender="TEST-SENDER",
                                      prerequisite_evidence="TEST-ONLY prerequisites",
                                      expires_at=self.j.t + timedelta(minutes=minutes), now=self.j.t)

    def test_live_mutation_is_refused_while_live_mode_is_disabled_even_with_an_open_run(self):
        self.open_run()
        self.assertEqual(refused(self.live_confirm).code, "LIVE_NOT_AUTHORIZED")
        self.assertEqual(Order.objects.count(), 0)

    @override_settings(LIVE_MODE_ENABLED=True)
    def test_scope_expiry_and_closure_are_enforced_inside_the_order_transaction(self):
        self.assertEqual(refused(self.live_confirm).data["reason"], "no open qualification run")
        other = Journey()
        run = self.open_run(deal=other.deal)
        self.assertEqual(refused(self.live_confirm).data["reason"], "outside the qualification scope")
        qualification.close_run(run.pk, actor="operator-a", reason="wrong deal")
        run = self.open_run(minutes=5)
        self.assertEqual(refused(lambda: self.live_confirm(minutes=6)).data["reason"], "qualification run expired")
        qualification.close_run(run.pk, actor="operator-a", reason="expired")
        self.assertEqual(Order.objects.count(), 0)
        # Corrected expectation (release closure, §6): a matching open run no longer passes the gate at all,
        # because the only presentation and acceptance evidence that exists is simulated.
        self.open_run()
        exc = refused(self.live_confirm)
        self.assertEqual((exc.code, Order.objects.count()), ("LIVE_NOT_AUTHORIZED", 0))
        with self.assertRaises(qualification.QualificationRefused):
            qualification.open_run(deal_id=self.j.deal.pk, operator="", revision="x", provider_account="x",
                                   sender="x", prerequisite_evidence="x", expires_at=self.j.t + DAY, now=self.j.t)

    def test_exact_replay_after_the_run_closed_is_read_only(self):
        code, data = orders.confirm_order(self.j.deal.pk, offer_ref=self.quote.reference,
                                          customer_event_ref=self.event.reference, now=self.j.t + timedelta(minutes=10))
        run = self.open_run()
        qualification.close_run(run.pk, actor="operator-a", reason="proof captured")
        before = (holds(), BusinessEvent.objects.count())
        with override_settings(LIVE_MODE_ENABLED=True):
            code, replay = self.live_confirm(minutes=20)
        self.assertEqual((code, replay["order_ref"]), ("ALREADY_CONFIRMED", data["order_ref"]))
        self.assertEqual((holds(), BusinessEvent.objects.count()), before)

    def test_only_one_open_run_and_operator_permission(self):
        self.open_run()
        with self.assertRaises(qualification.QualificationRefused):
            self.open_run()
        user = User.objects.create_user("clerk", password="TEST-ONLY-pass-1234", is_staff=True)
        user.user_permissions.set(Permission.objects.filter(codename__in=["view_qualificationrun",
                                                                          "add_qualificationrun"]))
        client = Client()
        client.force_login(user)
        self.assertEqual(client.get("/admin/recovery/qualificationrun/add/").status_code, 403)
        self.assertEqual(QualificationRun.objects.count(), 1)


# --- inventory services, Admin, decline paths ---------------------------------------------
class InventoryServices(TestCase):
    def setUp(self):
        self.j = Journey()
        quote = self.j.offer()
        confirm(self.j, quote)

    def test_stock_changes_never_touch_reserved_and_never_drop_below_it(self):
        inventory.record_stock_loss("CPU-B1", 3, actor="clerk", reason="TEST-ONLY damaged")
        self.assertEqual(holds()["CPU-B1"], (2, 1))
        with self.assertRaises(inventory.InventoryRefused):
            inventory.record_stock_loss("CPU-B1", 2, actor="clerk", reason="would cut into the reservation")
        with self.assertRaises(inventory.InventoryRefused):
            inventory.set_on_hand("CPU-B1", 0, actor="clerk", reason="count")
        with self.assertRaises(inventory.InventoryRefused):
            inventory.set_on_hand("CPU-B1", 9, actor="clerk", reason="count", expected_on_hand=5)  # stale form
        inventory.record_stock_receipt("CPU-B1", 4, actor="clerk", reason="TEST-ONLY delivery")
        self.assertEqual(holds()["CPU-B1"], (6, 1))
        self.assertEqual(BusinessEvent.objects.filter(kind__in=["inventory.loss", "inventory.receipt"]).count(), 2)

    def test_admin_stock_edit_goes_through_the_service(self):
        user = User.objects.create_user("clerk", password="TEST-ONLY-pass-1234", is_staff=True)
        user.user_permissions.set(Permission.objects.filter(codename__in=["view_inventory", "change_inventory"]))
        client = Client()
        client.force_login(user)
        inv = Inventory.objects.get(product__sku="CPU-B1")
        # Corrected request (release closure, §5d): the form now carries the on-hand value it rendered.
        client.post("/admin/recovery/inventory/%d/change/" % inv.pk, {"on_hand": 7, "stock_reason": "recount",
                                                                      "expected_on_hand": 5})
        self.assertEqual(holds()["CPU-B1"], (7, 1))
        client.post("/admin/recovery/inventory/%d/change/" % inv.pk, {"on_hand": 0, "stock_reason": "recount",
                                                                      "expected_on_hand": 7})
        self.assertEqual(holds()["CPU-B1"], (7, 1))  # refused: one unit is reserved
        self.assertTrue(BusinessEvent.objects.filter(kind="inventory.adjusted", detail__actor="clerk").exists())


@override_settings(INTEGRATION_SIMULATOR_SECRET=SIM)
class DeclinePaths(TestCase):
    def test_decline_closes_only_the_deal_and_never_cancels_a_confirmed_order(self):
        j = Journey()
        quote = j.offer()
        confirm(j, quote)
        decline = j.say("Not interested", now=j.t + timedelta(minutes=30))
        stop_close = j.api("close_recovery", {"kind": "decline", "customer_event_ref": decline.reference})
        self.assertIn(stop_close.status_code, (200, 409))
        self.assertEqual((Deal.objects.get(pk=j.deal.pk).status, Order.objects.get().status),
                         (DealStatus.CONFIRMED, "confirmed"))
        self.assertEqual(holds()["CPU-B1"], (5, 1))

    def test_decline_before_confirmation_closes_the_deal_and_blocks_the_order(self):
        j = Journey()
        quote = j.offer()
        accept = j.accept(quote)
        decline = j.say("No thanks, not buying", now=j.t + timedelta(minutes=6))
        from recovery.services import stop_intent

        stop_intent.close_recovery(j.conv, decline.reference, "decline", now=j.t + timedelta(minutes=7))
        exc = refused(lambda: orders.confirm_order(j.deal.pk, offer_ref=quote.reference,
                                                   customer_event_ref=accept.reference,
                                                   now=j.t + timedelta(minutes=8)))
        self.assertEqual(exc.code, "DEAL_CLOSED")
        self.assertEqual((Deal.objects.get(pk=j.deal.pk).status, Order.objects.count()), (DealStatus.DECLINED, 0))


# --- concurrency: stock loss against confirmation of the last unit --------------------------
class StockLossRace(TransactionTestCase):
    def race(self, first, first_fn, hook, second, second_fn):
        gate, run = Gate(first), Runner()
        with _hooks.installed(**{hook: gate}):
            run.start(first, first_fn)
            self.assertTrue(gate.reached.wait(10), "%s never reached %s" % (first, hook))
            run.start(second, second_fn)
            wait_for_lock_waiter()
            gate.release.set()
            run.join()
        self.assertNotEqual(run.pids[first], run.pids[second])
        return run

    def setUp(self):
        self.j = Journey()
        self.quote = self.j.offer()
        self.event = self.j.accept(self.quote)
        stock("CPU-B1", on_hand=1)

    def confirm(self):
        return orders.confirm_order(self.j.deal.pk, offer_ref=self.quote.reference,
                                    customer_event_ref=self.event.reference, now=self.j.t + timedelta(minutes=10))

    def lose(self):
        return inventory.record_stock_loss("CPU-B1", 1, actor="clerk", reason="TEST-ONLY dropped")

    def test_loss_first_then_the_order_finds_no_stock(self):
        run = self.race("loss", self.lose, "inventory.locked", "confirm", self.confirm)
        self.assertNotIn("loss", run.errors)
        self.assertEqual(run.errors["confirm"].code, "STOCK_CHANGED")
        self.assertEqual((holds()["CPU-B1"], Order.objects.count()), ((0, 0), 0))

    def test_order_first_then_the_loss_cannot_take_the_reserved_unit(self):
        run = self.race("confirm", self.confirm, "order.stock_reserved", "loss", self.lose)
        self.assertEqual(run.results["confirm"][0], "CONFIRMED")
        self.assertIsInstance(run.errors.get("loss"), inventory.InventoryRefused, run.errors)
        self.assertEqual((holds()["CPU-B1"], Order.objects.count()), ((1, 1), 1))

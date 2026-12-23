"""Supported product release closure: each item of
docs/evidence/release/00_scope_and_limitation.md reproduced through its
supported entry point (the labels are authorization sections, not audit
IDs: the audit is not in the workspace). Written and run RED against
a5dc1bd before any production change.
"""
import inspect
import re
import threading
from datetime import timedelta
from unittest import mock

from django.contrib.auth.models import Permission, User
from django.db import connection
from django.test import Client, TestCase, TransactionTestCase, override_settings

from recovery.models import (
    AttemptState, CompatibilityConfiguration, Deal, DealStatus, DeliveryZone, EscalationCase, Inventory, Order,
    Product, Quote, QuoteCandidate, RecoveryAttempt, SimulatedConversation,
)
from recovery.providers.simulated import SimulatedTransport
from recovery.services import _hooks, discounts, dispatch, inventory, orders, presentation, qualification, quoting
from recovery.services.errors import ApiRefused
from recovery.tests.helpers import DAY, M2_NOW, SECOND, m2_deal, mark_verified_for_test
from recovery.tests.m34_support import DEMO_REQ, Journey, RUPEE, config_key, verify_address
from recovery.tests.test_m2_concurrency import Gate, Runner, wait_for_lock_waiter


def refused(call):
    try:
        call()
    except ApiRefused as exc:
        return exc
    raise AssertionError("not refused")


def prepared(j, **override):
    code, data = j.find(**override)
    assert code == "OK", (code, data)
    return quoting.create_revised_quote(j.deal.pk, candidate_ref=data["candidates"][0]["candidate_ref"], now=j.t)[1]


def confirm(j, quote, event, minutes=10, now=None):
    return orders.confirm_order(j.deal.pk, offer_ref=quote.reference, customer_event_ref=event.reference,
                                now=now or j.t + timedelta(minutes=minutes))


def approve_discount(j, quote, sku, amount):
    """Adapter: the approval API is bound to a source quotation after the
    correction (§4e); before it, only to the deal."""
    params = inspect.signature(discounts.approve).parameters
    if "source_quote_id" in params:
        return discounts.approve(source_quote_id=quote.pk, sku=sku, amount_net_paise=amount, approved_by="manager-a",
                                 reason="TEST-ONLY price match", now=j.t)
    return discounts.approve(j.deal.pk, sku, amount, approved_by="manager-a", reason="TEST-ONLY price match")


# --- §1 customer authority ---------------------------------------------------------------
class CustomerAuthority(TestCase):
    def test_1a_model_hint_is_a_proposal_until_the_customer_confirms_it(self):
        j = Journey()
        objection = j.say("Too expensive, I need something cheaper")
        code, data = quoting.find_alternatives(j.deal.pk, requirements=dict(DEMO_REQ),
                                               source_event_ref=objection.reference, now=j.t)
        self.assertEqual(code, "REQUIREMENTS_UNCONFIRMED", "a model hint was used for optimization unconfirmed")
        self.assertEqual(QuoteCandidate.objects.count(), 0)
        confirm_msg = j.say("CONFIRM %s" % data["brief_ref"], now=j.t + timedelta(minutes=1))
        code, data = quoting.find_alternatives(j.deal.pk, requirements=dict(DEMO_REQ),
                                               source_event_ref=confirm_msg.reference, now=j.t + timedelta(minutes=2))
        self.assertEqual((code, data["candidates"][0]["total_payable_paise"]), ("OK", 5_375_000))

    def test_1b_staff_change_tied_to_an_unrelated_message_is_not_authoritative(self):
        j = Journey()
        self.assertEqual(j.find()[0], "OK")
        hello = j.say("hello")
        relaxed = dict(DEMO_REQ, min_ram_gb=8, budget_paise=70_000 * RUPEE)
        quoting.record_verified_requirements(j.deal.pk, requirements=relaxed, source_event_ref=hello.reference,
                                             authorized_by="staff-a", now=j.t)
        try:
            code, _data = quoting.find_alternatives(j.deal.pk, requirements=relaxed, source_event_ref=hello.reference,
                                                    now=j.t)
        except ApiRefused as exc:
            code = exc.code
        self.assertIn(code, ("REQUIREMENT_CHANGE_UNVERIFIED", "REQUIREMENTS_UNCONFIRMED"))
        self.assertFalse(QuoteCandidate.objects.filter(requirements__data__min_ram_gb=8).exists())

    def test_1c_unprocessed_customer_decline_stops_presentation(self):
        j = Journey()
        quote = prepared(j)
        j.say("Not interested", now=j.t + timedelta(minutes=1))
        exc = refused(lambda: presentation.present_quote(quote.pk, transport=j.transport,
                                                         now=j.t + timedelta(minutes=2)))
        self.assertEqual(exc.code, "DEAL_DECLINED")
        self.assertEqual((Deal.objects.get(pk=j.deal.pk).status, Quote.objects.get(pk=quote.pk).status),
                         (DealStatus.DECLINED, "prepared"))


# --- §2 shared commercial authorization -----------------------------------------------------
class SharedAuthorization(TestCase):
    def test_2a_stale_prepared_quote_cannot_be_presented_after_a_cost_change(self):
        j = Journey()
        quote = prepared(j)
        Product.objects.filter(sku="CPU-B1").update(net_unit_cost_paise=1_500_000)  # margin now below 8 %
        exc = refused(lambda: presentation.present_quote(quote.pk, transport=j.transport, now=j.t))
        self.assertEqual(exc.code, "BUSINESS_POLICY_CHANGED")
        self.assertEqual(Quote.objects.get(pk=quote.pk).status, "prepared")

    def test_2a_stale_prepared_quote_cannot_be_presented_after_a_price_change(self):
        j = Journey()
        quote = prepared(j)
        Product.objects.filter(sku="CPU-B1").update(net_unit_price_paise=1_484_000)
        exc = refused(lambda: presentation.present_quote(quote.pk, transport=j.transport, now=j.t))
        self.assertEqual(exc.code, "OFFER_EXPIRED_OR_SUPERSEDED")
        self.assertEqual(Quote.objects.get(pk=quote.pk).status, "prepared")

    def test_2b_original_quote_without_a_verified_core_is_not_presented(self):
        j = Journey(verify=("A512", "B", "B8"))
        original = Quote.objects.get(deal=j.deal, kind="original")
        exc = refused(lambda: presentation.present_quote(original.pk, transport=j.transport, now=j.t))
        self.assertEqual(exc.code, "UNSUPPORTED_DATA")
        self.assertEqual(Quote.objects.get(pk=original.pk).status, "issued")


# --- §3 presentation and order transaction -------------------------------------------------
class PresentationAndOrder(TestCase):
    def test_3a_pending_delivery_is_not_presentation(self):
        j = Journey()
        quote = prepared(j)
        code, quote = presentation.present_quote(quote.pk, transport=SimulatedTransport(delivery="pending"), now=j.t)
        self.assertEqual((code, quote.status), ("OFFER_NOT_PRESENTED", "prepared"))
        exc = refused(lambda: confirm(j, quote, j.accept(quote)))
        self.assertEqual(exc.code, "ACCEPTANCE_UNVERIFIED")

    def test_3b_acceptance_at_the_same_instant_as_presentation_is_refused(self):
        j = Journey()
        quote = j.offer()
        same = j.say("CONFIRM %s" % quote.reference, now=quote.presented_at)
        self.assertEqual(refused(lambda: confirm(j, quote, same)).code, "ACCEPTANCE_UNVERIFIED")

    def test_3b_acceptance_stored_before_the_presentation_was_recorded_is_refused(self):
        j = Journey()
        quote = prepared(j)
        early = j.say("CONFIRM %s" % quote.reference, now=j.t + timedelta(minutes=5))  # stored first, later timestamp
        presentation.present_quote(quote.pk, transport=j.transport, now=j.t)
        self.assertEqual(refused(lambda: confirm(j, Quote.objects.get(pk=quote.pk), early)).code,
                         "ACCEPTANCE_UNVERIFIED")
        self.assertEqual(Order.objects.count(), 0)

    def test_3d_mandatory_tax_change_after_presentation_is_a_policy_conflict(self):
        j = Journey()
        quote = j.offer()
        Product.objects.filter(sku="CPU-B1").update(tax_bps=2800)
        exc = refused(lambda: confirm(j, quote, j.accept(quote)))
        self.assertEqual((exc.code, Order.objects.count()), ("BUSINESS_POLICY_CHANGED", 0))

    def test_3d_delivery_terms_change_after_presentation_is_refused(self):
        j = Journey()
        quote = j.offer()
        DeliveryZone.objects.filter(pin_code="999001").update(lead_time_terms="SYNTHETIC: within 7 business days")
        exc = refused(lambda: confirm(j, quote, j.accept(quote)))
        self.assertEqual((exc.code, Order.objects.count()), ("DELIVERY_UNSUPPORTED", 0))

    def test_3e_acceptance_time_evidence_is_persisted_with_the_order(self):
        j = Journey()
        quote = j.offer()
        event = j.accept(quote)
        confirm(j, quote, event)
        evidence = getattr(Order.objects.get(), "acceptance_evidence", None)
        self.assertIsInstance(evidence, dict)
        for key in ("event_reference", "event_text", "event_received_at", "presented_message", "presented_at",
                    "quote_version", "requirements_revision", "decided_at", "configuration_evidence_revision",
                    "policy_revision", "line_tax_bps"):
            self.assertIn(key, evidence)
        self.assertEqual(evidence["event_text"], event.text)


class DecisionAfterStockLocks(TransactionTestCase):
    def test_3c_time_is_read_after_waiting_for_the_stock_locks(self):
        j = Journey()
        quote = j.offer()
        accept = j.accept(quote, now=quote.expires_at - timedelta(minutes=2))
        clock = [quote.expires_at - timedelta(minutes=1)]
        gate, run = Gate("clerk"), Runner()
        with mock.patch("django.utils.timezone.now", lambda: clock[0]), \
                _hooks.installed(**{"inventory.locked": gate}):
            run.start("clerk", lambda: inventory.set_on_hand("CPU-B1", 5, actor="clerk", reason="TEST-ONLY count"))
            self.assertTrue(gate.reached.wait(10))
            run.start("confirm", lambda: orders.confirm_order(j.deal.pk, offer_ref=quote.reference,
                                                              customer_event_ref=accept.reference))
            wait_for_lock_waiter()
            clock[0] = quote.expires_at + timedelta(seconds=1)  # the stock lock wait outlasted the offer
            gate.release.set()
            run.join()
        self.assertIsInstance(run.errors.get("confirm"), ApiRefused, run.errors)
        self.assertEqual(run.errors["confirm"].code, "OFFER_EXPIRED_OR_SUPERSEDED")
        self.assertEqual(Order.objects.count(), 0)


# --- §4 quotation optimization ---------------------------------------------------------------
class Optimization(TestCase):
    def test_4a_explicitly_empty_substitutions_allow_none_in_the_bounded_scope(self):
        j = Journey()
        req, _missing = quoting.normalize_requirements({"fulfilment": "pickup", "permitted_substitution_roles": []})
        ctx, problem = quoting.context(quoting.Original.of_deal(j.deal), req, deal_id=j.deal.pk, customer_id=j.cid,
                                       scope="bounded")
        self.assertIsNone(problem)
        found = quoting.search(ctx)
        self.assertEqual({c["cfg"].canonical_key for c in found["candidates"]}, {config_key("A")})

    def test_4c_combination_failing_a_hard_rule_is_infeasible_even_with_missing_data(self):
        j = Journey(verify=("A", "A512", "B"))
        Product.objects.filter(sku="RAM-8").update(attributes={"memory_type": "SYN-MEM-1"})  # capacity unknown
        mark_verified_for_test(CompatibilityConfiguration.objects.get(canonical_key=config_key("B8")))
        code, data = j.find(budget_paise=40_000 * RUPEE)
        self.assertEqual(code, "NO_FEASIBLE_OFFER")  # 49,250 is over the budget whatever its RAM

    def test_4d_owned_core_role_is_a_clarification_not_silently_ignored(self):
        j = Journey()
        code, data = j.find(owned_roles=["cpu"])
        self.assertEqual(code, "NEED_CLARIFICATION")

    def test_4d_dropped_accessory_counts_as_a_changed_role_in_ranking(self):
        j = Journey()
        # payable 2,500 (and a cost inside the 8 % margin): creates a price tie at 57,750
        Product.objects.filter(sku="MON-1").update(net_unit_price_paise=211_864, net_unit_cost_paise=190_000)
        code, data = j.find(budget_paise=70_000 * RUPEE, permitted_substitution_roles=["storage"], verified=True)
        totals = [c["total_payable_paise"] for c in data["candidates"]]
        self.assertEqual(totals, [5_525_000, 5_775_000, 5_775_000])
        # tie at 57,750: "A, monitor dropped" (1 change) vs "A 512 GB, monitor kept" (1 change) -> SKU order
        self.assertIn("MON-1", [l["sku"] for l in data["candidates"][1]["lines"]])

    def test_4e_discount_applies_only_to_the_authorized_replacement_terms(self):
        j = Journey()
        quote = j.offer()
        approve_discount(j, quote, "CPU-B1", 50_000)
        other = j.offer(fulfilment="pickup", destination_pin=None)  # different terms: pickup
        self.assertEqual(other.lines.get(sku_snapshot="CPU-B1").discount_net_paise, 0)


# --- §5 recovery and inventory safeguards -----------------------------------------------------
class LookupAllowance(TransactionTestCase):
    def test_5a_two_workers_cannot_exceed_the_lookup_allowance(self):
        deal = m2_deal(M2_NOW - DAY)
        dispatch.run_cycle(transport=SimulatedTransport(send="timeout", lookup=False), now=M2_NOW)
        RecoveryAttempt.objects.filter(deal=deal).update(lookup_count=2)
        gate, calls = Gate("first"), []

        class Gated(SimulatedTransport):
            def lookup(self, key):
                calls.append(threading.current_thread().name)
                gate(threading.current_thread().name)
                return None

        transport = Gated(send="timeout", lookup=False)
        run = Runner()
        run.start("first", lambda: dispatch.reconcile(transport, now=M2_NOW + DAY))
        self.assertTrue(gate.reached.wait(10))
        run.start("second", lambda: dispatch.reconcile(transport, now=M2_NOW + DAY))
        run.threads[-1].join(10)
        gate.release.set()
        run.join()
        self.assertEqual(run.errors, {}, run.errors)
        self.assertEqual((calls, RecoveryAttempt.objects.get(deal=deal).lookup_count), (["first"], 3))


class ActivityAndCases(TestCase):
    def test_5b_customer_message_resets_the_idle_clock(self):
        deal = m2_deal(M2_NOW - DAY)
        conv = SimulatedConversation.objects.create(reference="SIM-CONV-rc0001", deal=deal, customer_id=deal.customer_id,
                                                    created_at=M2_NOW)
        from recovery.services import stop_intent

        stop_intent.receive_inbound(conv, reference="RC-ACT-1", author="customer", text="Is it still available?",
                                    now=M2_NOW)
        self.assertEqual(Deal.objects.get(pk=deal.pk).last_activity_at, M2_NOW)
        self.assertEqual(dispatch.eligibility(Deal.objects.get(pk=deal.pk), M2_NOW + SECOND)[1], "not_idle")

    def test_5b_send_start_rechecks_recent_activity(self):
        deal = m2_deal(M2_NOW - DAY)
        attempt = dispatch.claim_due_deals(now=M2_NOW)[0]
        dispatch.record_activity(deal.pk, source="retailer_contact", now=M2_NOW + SECOND)
        self.assertIsNone(dispatch._start_send(attempt.pk, M2_NOW + 2 * SECOND))
        attempt.refresh_from_db()
        self.assertEqual((attempt.state, attempt.detail), (AttemptState.CANCELLED, "customer_active"))

    def test_5c_unsupported_delivery_opens_a_retailer_case(self):
        # Stage 2: only requirements the customer confirmed may open a case (an unconfirmed proposal
        # for an unsupported zone opens none: test_stage2_authority).
        j = Journey()
        self.assertEqual(j.find()[0], "OK")  # the customer confirmed delivery to the verified address
        DeliveryZone.objects.filter(pin_code="999001").update(enabled=False)  # the retailer stops serving it
        code, _data = j.find()
        self.assertEqual(code, "DELIVERY_UNSUPPORTED")
        self.assertEqual(EscalationCase.objects.get(deal=j.deal).reason, "delivery_unsupported")

    def test_5d_stale_admin_stock_edit_is_refused(self):
        Journey()
        user = User.objects.create_user("clerk", password="TEST-ONLY-pass-1234", is_staff=True)
        user.user_permissions.set(Permission.objects.filter(codename__in=["view_inventory", "change_inventory"]))
        client = Client()
        client.force_login(user)
        inv = Inventory.objects.get(product__sku="CPU-B1")
        page = client.get("/admin/recovery/inventory/%d/change/" % inv.pk).content.decode()
        rendered = re.search(r'name="expected_on_hand" value="(\d+)"', page)
        inventory.set_on_hand("CPU-B1", 4, actor="other-clerk", reason="TEST-ONLY count")  # changed meanwhile
        client.post("/admin/recovery/inventory/%d/change/" % inv.pk,
                    {"on_hand": 7, "stock_reason": "recount", "expected_on_hand": rendered.group(1) if rendered else 5})
        self.assertEqual(Inventory.objects.get(pk=inv.pk).on_hand, 4, "a stale form overwrote a newer stock count")


class InventoryPreflight(TransactionTestCase):
    def test_5e_migration_refuses_active_reservations_without_an_inventory_row(self):
        from recovery.tests.test_migration_reversal import leaf, migrate_to

        head = leaf()[1]
        j = Journey(address=False)
        quote = j.offer(fulfilment="pickup", destination_pin=None)
        confirm(j, quote, j.accept(quote))
        pid = Product.objects.get(sku="CPU-B1").pk
        # disposable DB only: release 0023's reverse guard so the database can be taken back below 0022
        from recovery.models import QuoteRequirements

        QuoteRequirements.objects.update(status="proposed", confirmed_event=None, confirmed_at=None)
        Order.objects.update(evidence_version=0)
        migrate_to("0021_quotes_orders_reservations")  # no inventory triggers below 0022
        with connection.cursor() as cur:
            cur.execute("DELETE FROM recovery_inventory WHERE product_id = %s", [pid])
        try:
            with self.assertRaises(Exception):
                migrate_to(head)
        finally:
            with connection.cursor() as cur:
                cur.execute("SELECT count(*) FROM recovery_inventory WHERE product_id = %s", [pid])
                if not cur.fetchone()[0]:
                    cur.execute("INSERT INTO recovery_inventory (product_id, on_hand, reserved) VALUES (%s, 5, 1)",
                                [pid])
            migrate_to(head)


# --- §6 restricted provider qualification ------------------------------------------------------
class Qualification(TestCase):
    def open_run(self, j):
        return qualification.open_run(deal_id=j.deal.pk, operator="operator-a", revision="TEST",
                                      provider_account="TEST-ACCOUNT", sender="TEST-SENDER",
                                      prerequisite_evidence="TEST-ONLY prerequisites",
                                      expires_at=j.t + timedelta(minutes=60), now=j.t)

    def test_6_runs_cannot_be_opened_while_live_provider_qualification_is_blocked(self):
        j = Journey()
        with self.assertRaises(qualification.QualificationRefused):
            self.open_run(j)

    def test_6_simulated_evidence_never_passes_the_live_gate(self):
        j = Journey()
        quote = j.offer()  # offers need live mode off (synthetic catalogue)
        event = j.accept(quote)
        with override_settings(LIVE_MODE_ENABLED=True):
            self.open_run(j)
            exc = refused(lambda: orders.confirm_order(j.deal.pk, offer_ref=quote.reference,
                                                       customer_event_ref=event.reference,
                                                       now=j.t + timedelta(minutes=10), live=True))
        self.assertEqual(exc.code, "LIVE_NOT_AUTHORIZED")
        self.assertEqual(Order.objects.count(), 0)


# --- §4f oracle and comparisons qualified against the approved ranking contract -----------------
class OracleQualification(TestCase):
    VERIFIED = ("A-NO-MONITOR", "A-SSD512", "B-SWAP", "B-RAM8")
    ORIGINAL = [(s, 1) for s in ("CPU-A1", "MB-A1", "RAM-16", "SSD-1T", "PSU-1", "CASE-1", "MON-1")]
    TIE = {"MON-1": {"net_unit_price_paise": 211_864, "net_unit_cost_paise": 190_000}}  # MON-1 payable 2,500
    CASES = {
        "preference decides between near totals": (dict(fulfilment="pickup", budget_paise=7_000_000,
                                                        permitted_removals=["MON-1"],
                                                        preferences={"storage_min_gb": 1000}), {}),
        "price tie broken by changed roles incl. drops, then SKU order": (dict(
            fulfilment="delivery", destination_pin="999001", budget_paise=7_000_000,
            permitted_removals=["MON-1"], permitted_substitution_roles=["storage"]), TIE),
        "explicitly empty substitutions": (dict(fulfilment="pickup", permitted_substitution_roles=[],
                                                permitted_removals=["MON-1"]), {}),
        "omitted substitutions": (dict(fulfilment="pickup", permitted_removals=["MON-1"]), {}),
        "owned monitor, 16 GB minimum, delivered": (dict(fulfilment="delivery", destination_pin="999001",
                                                        min_ram_gb=16, owned_roles=["monitor"]), {}),
    }

    def production(self, j, raw, scope):
        req, _missing = quoting.normalize_requirements(raw)
        ctx, problem = quoting.context(quoting.Original.of_deal(j.deal), req, deal_id=j.deal.pk, customer_id=j.cid,
                                       scope=scope)
        if problem is not None:
            return None
        return [(c["canonical_key"], c["total"]) for c in quoting.search(ctx)["candidates"]]

    def test_search_order_equals_the_oracle_in_every_scope(self):
        from recovery.tests.quote_oracle import Oracle

        oracle = Oracle(self.VERIFIED)
        oracle.self_check()
        for name, (raw, overrides) in self.CASES.items():
            for scope in ("expanded", "bounded", "original_configuration"):
                with self.subTest(case=name, scope=scope):
                    j = Journey()
                    for sku, fields in overrides.items():
                        Product.objects.filter(sku=sku).update(**fields)
                    feasible, _rejected = oracle.enumerate(self.ORIGINAL, raw, scope=scope, overrides=overrides)
                    got = self.production(j, raw, scope)
                    if feasible is None:
                        self.assertIsNone(got)
                    else:
                        self.assertEqual(got, [(r["key"], r["total"]) for r in feasible])
                    Product.objects.filter(sku="MON-1").update(net_unit_price_paise=635_593,
                                                               net_unit_cost_paise=559_321)

    def test_comparison_best_offers_equal_the_oracle(self):
        from recovery.services import comparison
        from recovery.tests.quote_oracle import Oracle

        Journey()
        oracle = Oracle(self.VERIFIED)
        report = comparison.compare()
        best = lambda raw, scope: oracle.enumerate(self.ORIGINAL, raw, scope=scope)[0][0]["total"]
        pickup = dict(fulfilment="pickup", budget_paise=5_800_000, min_ram_gb=16, permitted_removals=["MON-1"])
        self.assertEqual(report["catalogue_only"]["bounded"]["best"]["total_payable_paise"], best(pickup, "bounded"))
        self.assertEqual(report["catalogue_only"]["expanded"]["best"]["total_payable_paise"], best(pickup, "expanded"))
        delivered = dict(fulfilment="delivery", destination_pin="999001", min_ram_gb=16, remove_items=["MON-1"])
        self.assertEqual(report["delivery_only"]["delivery"]["best"]["total_payable_paise"],
                         best(delivered, "original_configuration"))
        combined = dict(fulfilment="delivery", destination_pin="999001", budget_paise=5_400_000, min_ram_gb=16,
                        owned_roles=["monitor"])
        self.assertEqual(report["combined"]["expanded"]["best"]["total_payable_paise"], best(combined, "expanded"))


class LazyBoundedSearch(TestCase):
    def test_combination_count_is_arithmetic_and_the_bound_applies_through_persistence(self):
        from django.conf import settings

        j = Journey()
        clock = [0.0]
        real_get_or_create = QuoteCandidate.objects.get_or_create

        def slow_persist(*args, **kwargs):
            clock[0] = 100.0  # the search finished in time; persisting its result did not
            return real_get_or_create(*args, **kwargs)

        with override_settings(RECOVERY=dict(settings.RECOVERY, SEARCH_MAX_SECONDS=2.0)):
            first = j.find()  # brief proposal and confirmation (search runs on the confirmation call)
        self.assertEqual(first[0], "OK")
        event = j.say("show me again")
        with mock.patch("recovery.services.quoting.time.monotonic", lambda: clock[0]), \
                mock.patch.object(QuoteCandidate.objects, "get_or_create", slow_persist):
            code, data = quoting.find_alternatives(j.deal.pk, requirements=dict(DEMO_REQ),
                                                   source_event_ref=event.reference, now=j.t)
        self.assertEqual((code, data["candidates"], data["proven_minimum"]), ("SEARCH_INCOMPLETE", [], False))
        self.assertEqual(QuoteCandidate.objects.filter(deal=j.deal).count(), 1)  # only the earlier, complete search
        self.assertTrue(EscalationCase.objects.filter(deal=j.deal, status="open").exists())


class BriefPresentation(TestCase):
    def test_3a_pending_delivery_does_not_present_a_requirement_brief(self):
        j = Journey()
        objection = j.say("Too expensive")
        pending = SimulatedTransport(delivery="pending")
        code, data = quoting.find_alternatives(j.deal.pk, requirements=dict(DEMO_REQ),
                                               source_event_ref=objection.reference, now=j.t, transport=pending)
        self.assertEqual((code, data["presented"]), ("REQUIREMENTS_UNCONFIRMED", False))
        self.assertEqual(EscalationCase.objects.get(deal=j.deal).reason, "dispatch_uncertain")
        reply = j.say("CONFIRM %s" % data["brief_ref"], now=j.t + timedelta(minutes=1))
        with self.assertRaises(ApiRefused):  # the open case stops automation; nothing was confirmed
            quoting.find_alternatives(j.deal.pk, source_event_ref=reply.reference, now=j.t + timedelta(minutes=2))
        self.assertFalse(j.deal.requirement_sets.filter(status="confirmed").exists())

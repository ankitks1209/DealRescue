"""Stage 3 quotation lifecycle: Mechanism A (pending presentation promotion &
actionable retry authority) and Mechanism B (retailer-approved discounts from
Admin through customer presentation and confirmation).

Each defect is reproduced through supported entry points against real
PostgreSQL (RED before production change; legitimate controls labelled CONTROL).
"""
from datetime import timedelta
from unittest import mock

from django.contrib.auth.models import Permission, User
from django.db import connection
from django.test import Client, TestCase, TransactionTestCase, override_settings
from django.utils import timezone

from recovery.models import (
    BusinessEvent, BusinessPolicy, CompatibilityConfiguration, Customer, Deal, DealStatus, DeliveryZone,
    EscalationCase, Inventory, LineDiscount, Order, Product, Quote, QuoteLine, Reservation, SimulatedMessage,
)
from recovery.providers.simulated import SimulatedTransport
from recovery.services import _hooks, discounts, orders, presentation, quoting, terms
from recovery.services.errors import ApiRefused
from recovery.tests.m34_support import DEMO_REQ, Journey, RUPEE, SIM, TOTAL
from recovery.tests.test_m2_concurrency import Gate, Runner, wait_for_lock_waiter
from recovery.tests.test_release_closure import confirm, prepared, refused


# =========================================================================
# Mechanism A1 — Delayed-delivery promotion
# =========================================================================
@override_settings(INTEGRATION_SIMULATOR_SECRET=SIM)
class DelayedDeliveryPromotion(TestCase):
    def test_a1_delayed_delivery_after_catalogue_price_change_does_not_promote_stale_prepared_quote(self):
        j = Journey()
        quote = prepared(j)
        pending = SimulatedTransport(delivery="pending")
        code, quote = presentation.present_quote(quote.pk, transport=pending, now=j.t)
        self.assertEqual((code, quote.status, quote.presentation_state), ("OFFER_NOT_PRESENTED", "prepared", "uncertain"))

        # Catalogue selling price changes while delivery is still pending.
        Product.objects.filter(sku="CPU-B1").update(net_unit_price_paise=1_490_000)
        msg = SimulatedMessage.objects.get(attempt_key=quote.presentation_key)
        SimulatedMessage.objects.filter(pk=msg.pk).update(delivery="delivered")

        presentation.reconcile_presentations(j.transport, now=j.t + timedelta(minutes=2))
        quote.refresh_from_db()
        self.assertEqual(quote.status, Quote.Status.PREPARED, "stale prepared quote was promoted on delayed delivery")
        self.assertEqual(quote.presentation_state, "failed")
        self.assertIsNone(quote.presented_at)
        self.assertIsNone(quote.presented_message_id)
        # Physical delivery evidence is preserved, never erased.
        msg.refresh_from_db()
        self.assertEqual(msg.delivery, "delivered")
        failed_event = BusinessEvent.objects.filter(deal=j.deal, kind="quote.presentation_failed").latest("id")
        self.assertEqual(failed_event.detail.get("message"), msg.provider_message_id)
        self.assertEqual(failed_event.detail.get("reason"), "OFFER_EXPIRED_OR_SUPERSEDED")
        self.assertEqual(EscalationCase.objects.filter(deal=j.deal, status="open").count(), 1)
        # Confirmation against the non-promoted quote must fail.
        exc = refused(lambda: confirm(j, quote, j.accept(quote)))
        self.assertEqual(exc.code, "ACCEPTANCE_UNVERIFIED")
        self.assertEqual(Order.objects.count(), 0)

    def _assert_delayed_delivery_refused(self, mutate_fn, expected_confirm_codes=("ACCEPTANCE_UNVERIFIED",)):
        j = Journey()
        quote = prepared(j)
        code, quote = presentation.present_quote(
            quote.pk, transport=SimulatedTransport(delivery="pending"), now=j.t)
        self.assertEqual((code, quote.status), ("OFFER_NOT_PRESENTED", "prepared"))
        mutate_fn(j, quote)
        msg = SimulatedMessage.objects.get(attempt_key=quote.presentation_key)
        SimulatedMessage.objects.filter(pk=msg.pk).update(delivery="delivered")

        presentation.reconcile_presentations(j.transport, now=j.t + timedelta(minutes=2))
        quote.refresh_from_db()
        self.assertNotEqual(quote.status, Quote.Status.PRESENTED)
        self.assertEqual(quote.presentation_state, "failed")
        msg.refresh_from_db()
        self.assertEqual(msg.delivery, "delivered")
        exc = refused(lambda: confirm(j, quote, j.accept(quote)))
        self.assertIn(exc.code, expected_confirm_codes)
        self.assertEqual(Order.objects.count(), 0)

    def test_a1_delayed_delivery_after_cost_margin_change_does_not_promote(self):
        self._assert_delayed_delivery_refused(
            lambda j, q: Product.objects.filter(sku="CPU-B1").update(net_unit_cost_paise=1_500_000))

    def test_a1_delayed_delivery_after_tax_rate_change_does_not_promote(self):
        self._assert_delayed_delivery_refused(
            lambda j, q: Product.objects.filter(sku="CPU-B1").update(tax_bps=2800))

    def test_a1_delayed_delivery_after_conflicting_brief_does_not_promote(self):
        self._assert_delayed_delivery_refused(
            lambda j, q: self.assertEqual(j.find(budget_paise=50_000 * RUPEE, verified=True)[0], "NO_FEASIBLE_OFFER"))

    def test_a1_delayed_delivery_after_customer_stop_does_not_promote(self):
        self._assert_delayed_delivery_refused(
            lambda j, q: j.say("STOP", now=j.t + timedelta(seconds=30)),
            expected_confirm_codes=("ACCEPTANCE_UNVERIFIED", "OPTED_OUT"))

    def test_a1_delayed_delivery_after_expiry_reads_current_clock_at_promotion(self):
        j = Journey()
        quote = prepared(j)
        code, quote = presentation.present_quote(
            quote.pk, transport=SimulatedTransport(delivery="pending"), now=j.t)
        self.assertEqual(code, "OFFER_NOT_PRESENTED")
        msg = SimulatedMessage.objects.get(attempt_key=quote.presentation_key)
        SimulatedMessage.objects.filter(pk=msg.pk).update(delivery="delivered")

        # Worker starts before expiry, but the clock passes expiry during transport.lookup().
        clock = [quote.expires_at - timedelta(seconds=5)]

        class SlowLookupTransport(SimulatedTransport):
            def lookup(self, key):
                res = super().lookup(key)
                clock[0] = quote.expires_at + timedelta(seconds=1)
                return res

        with mock.patch("django.utils.timezone.now", lambda: clock[0]):
            presentation.reconcile_presentations(SlowLookupTransport())

        quote.refresh_from_db()
        self.assertEqual(quote.status, Quote.Status.PREPARED, "expired prepared quote promoted using stale clock")
        self.assertEqual(quote.presentation_state, "failed")
        self.assertEqual(SimulatedMessage.objects.get(pk=msg.pk).delivery, "delivered")
        self.assertEqual(Order.objects.count(), 0)

    def test_control_a1_delayed_delivery_promotes_when_valid_and_preserves_price_after_presentation(self):
        j = Journey()
        quote = prepared(j)
        code, quote = presentation.present_quote(
            quote.pk, transport=SimulatedTransport(delivery="pending"), now=j.t)
        self.assertEqual((code, quote.status), ("OFFER_NOT_PRESENTED", "prepared"))
        msg = SimulatedMessage.objects.get(attempt_key=quote.presentation_key)
        SimulatedMessage.objects.filter(pk=msg.pk).update(delivery="delivered")

        presentation.reconcile_presentations(j.transport, now=j.t + timedelta(minutes=2))
        quote.refresh_from_db()
        self.assertEqual((quote.status, quote.presentation_state, quote.presented_message_id),
                         (Quote.Status.PRESENTED, "presented", msg.pk))

        # Catalogue price changes *after* verified presentation: committed price is preserved.
        Product.objects.filter(sku="CPU-B1").update(net_unit_price_paise=1_490_000)
        replay_code, replay_quote = presentation.present_quote(
            quote.pk, transport=j.transport, now=j.t + timedelta(minutes=3))
        self.assertEqual((replay_code, replay_quote.pk), ("OK", quote.pk))
        accept = j.accept(quote, now=j.t + timedelta(minutes=4))
        c_code, c_data = confirm(j, quote, accept, minutes=5)
        self.assertEqual((c_code, c_data["total_payable_paise"]), ("CONFIRMED", TOTAL["B"]))


# =========================================================================
# Mechanism A2 — Actionable retry authority
# =========================================================================
@override_settings(INTEGRATION_SIMULATOR_SECRET=SIM)
class ActionableRetryAuthority(TestCase):
    def test_a2_presented_original_retry_refuses_after_expiry_stop_decline_and_conflicting_brief(self):
        # 1. Expiry
        j = Journey(real_clock=True)
        r = j.api("present_original_offer", {})
        self.assertEqual((r.status_code, r.json()["code"], r.json()["data"]["presented"]), (200, "OK", True))
        original = Quote.objects.get(deal=j.deal, kind="original")
        sent_before = SimulatedMessage.objects.count()
        with mock.patch("django.utils.timezone.now", lambda: original.expires_at + timedelta(seconds=1)):
            r2 = j.api("present_original_offer", {})
        self.assertEqual(r2.status_code, 409, "expired original returned actionable OK on retry")
        self.assertEqual(r2.json()["code"], "OFFER_EXPIRED_OR_SUPERSEDED")
        self.assertNotIn("confirm_instruction", r2.json()["data"])
        self.assertEqual(SimulatedMessage.objects.count(), sent_before)

        # 2. Authoritative STOP (pending unprocessed STOP)
        j2 = Journey(real_clock=True)
        self.assertEqual(j2.api("present_original_offer", {}).status_code, 200)
        j2.say("STOP")
        r_stop = j2.api("present_original_offer", {})
        self.assertEqual(r_stop.status_code, 409, "STOPped original returned actionable OK on retry")
        self.assertEqual(r_stop.json()["code"], "OPTED_OUT")
        self.assertEqual(Deal.objects.get(pk=j2.deal.pk).status, DealStatus.OPTED_OUT)
        self.assertIsNotNone(Customer.objects.get(pk=j2.cid).opted_out_at)
        self.assertNotIn("confirm_instruction", r_stop.json()["data"])

        # 3. Authoritative decline (D-07: closes deal, preserves customer consent)
        j3 = Journey(real_clock=True)
        self.assertEqual(j3.api("present_original_offer", {}).status_code, 200)
        j3.say("No thanks, not interested")
        r_dec = j3.api("present_original_offer", {})
        self.assertEqual(r_dec.status_code, 409, "declined original returned actionable OK on retry")
        self.assertEqual(r_dec.json()["code"], "DEAL_DECLINED")
        self.assertEqual(Deal.objects.get(pk=j3.deal.pk).status, DealStatus.DECLINED)
        self.assertIsNone(Customer.objects.get(pk=j3.cid).opted_out_at)
        self.assertNotIn("confirm_instruction", r_dec.json()["data"])

        # 4. Conflicting confirmed requirement brief (D-09)
        j4 = Journey(real_clock=True)
        self.assertEqual(j4.api("present_original_offer", {}).status_code, 200)
        self.assertEqual(j4.find()[0], "OK")  # confirms ₹54,000 delivered brief; original is ₹65,000 pickup
        r_brief = j4.api("present_original_offer", {})
        self.assertEqual(r_brief.status_code, 409, "original conflicting with confirmed brief returned OK on retry")
        self.assertEqual(r_brief.json()["code"], "OFFER_EXPIRED_OR_SUPERSEDED")
        self.assertNotIn("confirm_instruction", r_brief.json()["data"])

    def test_a2_presented_revised_retry_refuses_after_expiry_stop_decline_brief_or_tax_change(self):
        for case in ("expiry", "stop", "decline", "new_brief", "tax_change"):
            with self.subTest(case=case):
                j = Journey(real_clock=True)
                code, data = j.find()
                self.assertEqual(code, "OK")
                cand_ref = data["candidates"][0]["candidate_ref"]
                r1 = j.api("create_revised_quote", {"candidate_ref": cand_ref})
                self.assertEqual((r1.status_code, r1.json()["code"]), (200, "OK"))
                quote = Quote.objects.get(reference=r1.json()["data"]["offer_ref"])

                now_override = None
                if case == "expiry":
                    now_override = quote.expires_at + timedelta(seconds=1)
                elif case == "stop":
                    j.say("STOP")
                elif case == "decline":
                    j.say("Not interested")
                elif case == "new_brief":
                    self.assertEqual(j.find(budget_paise=50_000 * RUPEE, verified=True)[0], "NO_FEASIBLE_OFFER")
                elif case == "tax_change":
                    Product.objects.filter(sku="CPU-B1").update(tax_bps=2800)

                if now_override is not None:
                    with mock.patch("django.utils.timezone.now", lambda: now_override):
                        r2 = j.api("create_revised_quote", {"candidate_ref": cand_ref})
                else:
                    r2 = j.api("create_revised_quote", {"candidate_ref": cand_ref})
                self.assertEqual(r2.status_code, 409, "ineligible revised retry returned 200 for %s" % case)
                self.assertNotIn("confirm_instruction", r2.json()["data"])

    def test_a2_unpresented_quote_response_does_not_issue_confirm_instruction(self):
        j = Journey(real_clock=True)
        with mock.patch("recovery.services.presentation.get_transport",
                        lambda: SimulatedTransport(delivery="pending")):
            r = j.api("present_original_offer", {})
        self.assertEqual((r.status_code, r.json()["code"], r.json()["data"]["presented"]),
                         (200, "OFFER_NOT_PRESENTED", False))
        self.assertIsNone(r.json()["data"]["confirm_instruction"])

    def test_control_a2_eligible_presented_offers_replay_idempotently_after_catalogue_price_change(self):
        # Original offer replay
        j = Journey(real_clock=True)
        r1 = j.api("present_original_offer", {})
        self.assertEqual((r1.status_code, r1.json()["code"], r1.json()["data"]["presented"]), (200, "OK", True))
        sent = SimulatedMessage.objects.count()
        Product.objects.filter(sku="CPU-A1").update(net_unit_price_paise=1_800_000)
        r2 = j.api("present_original_offer", {})
        self.assertEqual((r2.status_code, r2.json()["code"], r2.json()["data"]["presented"]), (200, "OK", True))
        self.assertEqual(r2.json()["data"]["confirm_instruction"], r1.json()["data"]["confirm_instruction"])
        self.assertEqual(SimulatedMessage.objects.count(), sent)

        # Revised offer replay
        j2 = Journey(real_clock=True)
        cand_ref = j2.find()[1]["candidates"][0]["candidate_ref"]
        r3 = j2.api("create_revised_quote", {"candidate_ref": cand_ref})
        self.assertEqual((r3.status_code, r3.json()["code"], r3.json()["data"]["presented"]), (200, "OK", True))
        sent2 = SimulatedMessage.objects.count()
        Product.objects.filter(sku="CPU-B1").update(net_unit_price_paise=1_490_000)
        r4 = j2.api("create_revised_quote", {"candidate_ref": cand_ref})
        self.assertEqual((r4.status_code, r4.json()["code"], r4.json()["data"]["presented"]), (200, "OK", True))
        self.assertEqual(r4.json()["data"]["confirm_instruction"], r3.json()["data"]["confirm_instruction"])
        self.assertEqual(SimulatedMessage.objects.count(), sent2)


class PresentationPromotionConcurrency(TransactionTestCase):
    def test_a1_concurrent_policy_change_blocks_delayed_promotion_under_postgres_locks(self):
        j = Journey()
        quote = prepared(j)
        code, quote = presentation.present_quote(
            quote.pk, transport=SimulatedTransport(delivery="pending"), now=j.t)
        self.assertEqual(code, "OFFER_NOT_PRESENTED")
        msg = SimulatedMessage.objects.get(attempt_key=quote.presentation_key)
        SimulatedMessage.objects.filter(pk=msg.pk).update(delivery="delivered")

        gate, run = Gate("staff"), Runner()

        def edit_policy():
            from django.db import transaction

            with transaction.atomic():
                p = BusinessPolicy.objects.select_for_update().get(key="default")
                gate("staff")
                p.min_gross_margin_bps = 9000  # impossible margin floor
                p.revision += 1
                p.save(update_fields=["min_gross_margin_bps", "revision"])

        run.start("staff", edit_policy)
        self.assertTrue(gate.reached.wait(10))
        run.start("reconcile", lambda: presentation.reconcile_presentations(
            j.transport, now=j.t + timedelta(minutes=2)))
        # Wait briefly for reconcile to block on BusinessPolicy FOR SHARE (once terms check runs).
        wait_for_lock_waiter(timeout=1.5)
        gate.release.set()
        run.join()
        self.assertEqual(run.errors, {})
        quote.refresh_from_db()
        self.assertEqual(quote.status, Quote.Status.PREPARED, "delayed promotion ignored concurrent policy lock/edit")
        self.assertEqual(quote.presentation_state, "failed")
        self.assertEqual(SimulatedMessage.objects.get(pk=msg.pk).delivery, "delivered")


# =========================================================================
# Mechanism B — Retailer-approved discounts (Admin -> presentation -> order)
# =========================================================================
def _discount_staff_client():
    user = User.objects.create_user(username="discount-mgr", password="TEST-ONLY-staff-pass", is_staff=True)
    perms = Permission.objects.filter(
        content_type__app_label="recovery",
        codename__in=["add_linediscount", "change_linediscount", "view_linediscount"],
    )
    user.user_permissions.add(*perms)
    client = Client()
    assert client.login(username="discount-mgr", password="TEST-ONLY-staff-pass")
    return client


@override_settings(INTEGRATION_SIMULATOR_SECRET=SIM)
class RetailerDiscountWorkflow(TestCase):
    def test_b1_admin_approval_on_presented_original_presents_replacement_and_confirms(self):
        j = Journey(real_clock=True)
        r_orig = j.api("present_original_offer", {})
        self.assertEqual((r_orig.status_code, r_orig.json()["code"]), (200, "OK"))
        original = Quote.objects.get(deal=j.deal, kind=Quote.Kind.ORIGINAL)
        self.assertEqual(original.status, Quote.Status.PRESENTED)

        client = _discount_staff_client()
        cpu = Product.objects.get(sku="CPU-A1")
        resp = client.post("/admin/recovery/linediscount/add/", {
            "source_quote": original.pk,
            "product": cpu.pk,
            "amount_net_paise": 50_000,
            "reason": "TEST-ONLY loyalty concession on original quote",
        })
        self.assertEqual(resp.status_code, 302, "Admin discount approval on presented original failed")

        original.refresh_from_db()
        self.assertEqual(original.status, Quote.Status.SUPERSEDED)
        replacement = Quote.objects.get(deal=j.deal, replaces=original)
        self.assertIsNone(replacement.candidate_id, "must not invent a synthetic candidate")
        self.assertEqual(replacement.status, Quote.Status.PRESENTED, "Admin did not present replacement")
        self.assertEqual(replacement.total_payable_paise, 65_000 * RUPEE - 59_000)
        self.assertEqual(replacement.fulfilment, "pickup")
        self.assertIsNotNone(replacement.presented_message_id)
        self.assertIn("retailer discount INR 500.00 before tax", replacement.presented_message.body)
        self.assertNotIn("cost", replacement.presented_message.body.lower())

        # Customer confirms the presented replacement via the supported Kipps endpoint.
        accept = j.say("CONFIRM %s" % replacement.reference)
        r_conf = j.api("confirm_order", {"offer_ref": replacement.reference, "customer_event_ref": accept.reference})
        self.assertEqual((r_conf.status_code, r_conf.json()["code"]), (200, "CONFIRMED"))
        order = Order.objects.get(deal=j.deal)
        self.assertEqual((order.status, order.payment_status, order.total_payable_paise),
                         ("confirmed", "pending", 65_000 * RUPEE - 59_000))
        self.assertEqual(order.lines.get(sku_snapshot="CPU-A1").discount_net_paise, 50_000)
        self.assertEqual(Inventory.objects.get(product=cpu).reserved, 1)

        # Replay of the exact confirmation is idempotent and read-only.
        r_replay = j.api("confirm_order", {"offer_ref": replacement.reference, "customer_event_ref": accept.reference})
        self.assertEqual((r_replay.status_code, r_replay.json()["code"]), (200, "ALREADY_CONFIRMED"))
        self.assertEqual(Order.objects.count(), 1)
        self.assertEqual(Inventory.objects.get(product=cpu).reserved, 1)

    def test_b2_chained_concession_on_different_line_is_refused(self):
        j = Journey(real_clock=True)
        cand_ref = j.find()[1]["candidates"][0]["candidate_ref"]
        r = j.api("create_revised_quote", {"candidate_ref": cand_ref})
        source = Quote.objects.get(reference=r.json()["data"]["offer_ref"])

        client = _discount_staff_client()
        cpu = Product.objects.get(sku="CPU-B1")
        ram = Product.objects.get(sku="RAM-16")
        resp1 = client.post("/admin/recovery/linediscount/add/", {
            "source_quote": source.pk,
            "product": cpu.pk,
            "amount_net_paise": 50_000,
            "reason": "TEST-ONLY first concession",
        })
        self.assertEqual(resp1.status_code, 302)
        replacement = Quote.objects.get(deal=j.deal, replaces=source)
        self.assertEqual(replacement.status, Quote.Status.PRESENTED)

        # Chaining a second concession onto a different line of the replacement must be refused.
        with self.assertRaises(discounts.DiscountRefused):
            discounts.approve(source_quote_id=replacement.pk, sku="RAM-16", amount_net_paise=10_000,
                              approved_by="discount-mgr", reason="TEST-ONLY second chained concession")
        resp2 = client.post("/admin/recovery/linediscount/add/", {
            "source_quote": replacement.pk,
            "product": ram.pk,
            "amount_net_paise": 10_000,
            "reason": "TEST-ONLY second chained concession via Admin",
        })
        self.assertEqual(resp2.status_code, 403)
        self.assertEqual(LineDiscount.objects.count(), 1)
        self.assertEqual(Quote.objects.get(pk=replacement.pk).status, Quote.Status.PRESENTED)

    def test_b2_admin_revocation_and_expiry_refuse_confirmation_with_no_partial_effects(self):
        # 1. Revocation via Admin action
        j = Journey(real_clock=True)
        cand_ref = j.find()[1]["candidates"][0]["candidate_ref"]
        source = Quote.objects.get(reference=j.api("create_revised_quote", {"candidate_ref": cand_ref}).json()["data"]["offer_ref"])
        client = _discount_staff_client()
        cpu = Product.objects.get(sku="CPU-B1")
        self.assertEqual(client.post("/admin/recovery/linediscount/add/", {
            "source_quote": source.pk, "product": cpu.pk, "amount_net_paise": 50_000,
            "reason": "TEST-ONLY revocable concession",
        }).status_code, 302)
        discount = LineDiscount.objects.get(deal=j.deal)
        replacement = Quote.objects.get(deal=j.deal, replaces=source)
        self.assertEqual(replacement.status, Quote.Status.PRESENTED)

        # Staff revokes through Django Admin changelist action.
        r_rev = client.post("/admin/recovery/linediscount/", {
            "action": "revoke_selected",
            "_selected_action": [str(discount.pk)],
        })
        self.assertEqual(r_rev.status_code, 302)
        self.assertEqual(LineDiscount.objects.get(pk=discount.pk).status, LineDiscount.Status.REVOKED)

        accept = j.say("CONFIRM %s" % replacement.reference)
        r_conf = j.api("confirm_order", {"offer_ref": replacement.reference, "customer_event_ref": accept.reference})
        self.assertEqual((r_conf.status_code, r_conf.json()["code"]), (409, "BUSINESS_POLICY_CHANGED"))
        self.assertEqual((Order.objects.count(), Reservation.objects.count()), (0, 0))
        self.assertEqual(Inventory.objects.get(product=cpu).reserved, 0)
        self.assertEqual(EscalationCase.objects.get(deal=j.deal).reason, "price_concession")

        # 2. Expiry of discounted replacement refuses confirmation
        j2 = Journey(real_clock=True)
        cand2 = j2.find()[1]["candidates"][0]["candidate_ref"]
        source2 = Quote.objects.get(reference=j2.api("create_revised_quote", {"candidate_ref": cand2}).json()["data"]["offer_ref"])
        self.assertEqual(client.post("/admin/recovery/linediscount/add/", {
            "source_quote": source2.pk, "product": cpu.pk, "amount_net_paise": 50_000,
            "reason": "TEST-ONLY expiring concession",
        }).status_code, 302)
        rep2 = Quote.objects.get(deal=j2.deal, replaces=source2)
        accept2 = j2.say("CONFIRM %s" % rep2.reference)
        with mock.patch("django.utils.timezone.now", lambda: rep2.expires_at + timedelta(seconds=1)):
            r_exp = j2.api("confirm_order", {"offer_ref": rep2.reference, "customer_event_ref": accept2.reference})
        self.assertEqual((r_exp.status_code, r_exp.json()["code"]), (409, "OFFER_EXPIRED_OR_SUPERSEDED"))
        self.assertEqual(Order.objects.filter(deal=j2.deal).count(), 0)
        self.assertEqual(Inventory.objects.get(product=cpu).reserved, 0)

    def test_b2_approval_refuses_invalid_commercial_terms_and_preserves_source(self):
        j = Journey()
        source = j.offer()
        Product.objects.filter(sku="CPU-B1").update(tax_bps=2800)  # mandatory tax changed
        with self.assertRaises(discounts.DiscountRefused):
            discounts.approve(source_quote_id=source.pk, sku="CPU-B1", amount_net_paise=50_000,
                              approved_by="discount-mgr", reason="TEST-ONLY on stale tax", now=j.t)
        self.assertEqual(LineDiscount.objects.count(), 0)
        self.assertEqual(Quote.objects.get(pk=source.pk).status, Quote.Status.PRESENTED)

    def test_b2_discount_binding_checks_exact_amount_and_single_use(self):
        j = Journey()
        source = j.offer()
        d, rep = discounts.approve(source_quote_id=source.pk, sku="CPU-B1", amount_net_paise=50_000,
                                   approved_by="discount-mgr", reason="TEST-ONLY binding", now=j.t)
        rep = presentation.present_quote(rep.pk, transport=j.transport, now=j.t)[1]
        # Mutate LineDiscount amount_net_paise out of sync with the quote line's discount_net_paise.
        LineDiscount.objects.filter(pk=d.pk).update(amount_net_paise=40_000)
        exc = refused(lambda: confirm(j, rep, j.accept(rep)))
        self.assertEqual(exc.code, "BUSINESS_POLICY_CHANGED")
        self.assertEqual(Order.objects.count(), 0)


@override_settings(INTEGRATION_SIMULATOR_SECRET=SIM)
class RetailerDiscountEndToEndAndConcurrency(TransactionTestCase):
    def test_b1_admin_approval_on_revised_quote_presents_outside_transaction_and_confirms(self):
        j = Journey(real_clock=True)
        cand_ref = j.find()[1]["candidates"][0]["candidate_ref"]
        r_rev = j.api("create_revised_quote", {"candidate_ref": cand_ref})
        self.assertEqual(r_rev.status_code, 200)
        source = Quote.objects.get(reference=r_rev.json()["data"]["offer_ref"])

        in_atomic_on_send = []

        class TxCheckingTransport(SimulatedTransport):
            def send_offer(self, message):
                in_atomic_on_send.append(connection.in_atomic_block)
                return super().send_offer(message)

        client = _discount_staff_client()
        cpu = Product.objects.get(sku="CPU-B1")
        with mock.patch("recovery.services.presentation.get_transport", lambda: TxCheckingTransport()):
            resp = client.post("/admin/recovery/linediscount/add/", {
                "source_quote": source.pk,
                "product": cpu.pk,
                "amount_net_paise": 50_000,
                "reason": "TEST-ONLY price match on revised offer",
            })
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(in_atomic_on_send, [False], "provider send ran inside DB transaction or did not run")

        source.refresh_from_db()
        self.assertEqual(source.status, Quote.Status.SUPERSEDED)
        replacement = Quote.objects.get(deal=j.deal, replaces=source)
        self.assertIsNone(replacement.candidate_id)
        self.assertEqual(replacement.status, Quote.Status.PRESENTED)
        self.assertEqual(replacement.total_payable_paise, TOTAL["B"] - 59_000)
        self.assertIn("retailer discount INR 500.00 before tax", replacement.presented_message.body)

        # Customer confirms via Kipps endpoint -> one payment-pending order + exact reservation.
        accept = j.say("CONFIRM %s" % replacement.reference)
        r_conf = j.api("confirm_order", {"offer_ref": replacement.reference, "customer_event_ref": accept.reference})
        self.assertEqual((r_conf.status_code, r_conf.json()["code"]), (200, "CONFIRMED"))
        order = Order.objects.get(deal=j.deal)
        self.assertEqual((order.status, order.payment_status, order.total_payable_paise),
                         ("confirmed", "pending", TOTAL["B"] - 59_000))
        self.assertEqual(order.lines.get(sku_snapshot="CPU-B1").discount_net_paise, 50_000)
        self.assertEqual(Inventory.objects.get(product=cpu).reserved, 1)

        # Old candidate cannot resurrect superseded source.
        r_old = j.api("create_revised_quote", {"candidate_ref": cand_ref})
        self.assertEqual(r_old.status_code, 409)

    def test_b2_concurrent_revocation_vs_confirmation_serializes_under_postgres_locks(self):
        j = Journey()
        source = j.offer()
        d, rep = discounts.approve(source_quote_id=source.pk, sku="CPU-B1", amount_net_paise=50_000,
                                   approved_by="discount-mgr", reason="TEST-ONLY race", now=j.t)
        rep = presentation.present_quote(rep.pk, transport=j.transport, now=j.t)[1]
        accept = j.accept(rep)

        gate, run = Gate("revoke"), Runner()

        def revoke_holding_lock():
            from django.db import transaction

            with transaction.atomic():
                # Hold LineDiscount lock while confirm waits on FOR SHARE (customer/deal unlocked so confirm reaches terms).
                disc = LineDiscount.objects.select_for_update().get(pk=d.pk)
                gate("revoke")
                disc.status = LineDiscount.Status.REVOKED
                disc.revoked_at = j.t + timedelta(minutes=1)
                disc.save(update_fields=["status", "revoked_at"])

        run.start("revoke", revoke_holding_lock)
        self.assertTrue(gate.reached.wait(10))
        run.start("confirm", lambda: confirm(j, rep, accept, minutes=10))
        wait_for_lock_waiter(timeout=5)
        gate.release.set()
        run.join()
        self.assertIsInstance(run.errors.get("confirm"), ApiRefused, run.errors)
        self.assertEqual(run.errors["confirm"].code, "BUSINESS_POLICY_CHANGED")
        self.assertEqual(Order.objects.count(), 0)
        self.assertEqual(Inventory.objects.get(product__sku="CPU-B1").reserved, 0)

"""Integrated M2 -> M3 -> M4 journeys through the real HTTP functions and
the worker, against persisted state (simulated transport and simulated
customer identity only; live identity is not qualified, M1-K).
"""
from datetime import timedelta

from django.contrib.auth.models import Permission, User
from django.test import Client, TestCase, override_settings
from django.utils import timezone

from recovery.models import (
    AttemptState, BusinessEvent, Customer, Deal, DealStatus, EscalationCase, Inventory, Order, Quote, RecoveryAttempt,
    Reservation, SimulatedMessage,
)
from recovery.services import dispatch
from recovery.tests.helpers import DAY, M2_NOW
from recovery.tests.m34_support import DEMO_REQ, Journey, RUPEE, SIM, TOTAL, stock


def held():
    return {i.product.sku: i.reserved for i in Inventory.objects.select_related("product") if i.reserved}


@override_settings(INTEGRATION_SIMULATOR_SECRET=SIM)
class RecoveryToOrder(TestCase):
    """Stalled quotation -> outreach -> objection -> requirements -> ranked
    alternatives -> presented revised quote -> exact confirmation -> order
    and reservation, payment pending, visible to the retailer."""

    def setUp(self):
        self.j = Journey(real_clock=True)  # the HTTP functions read the real clock
        self.cid = self.j.cid

    def call(self, name, payload):
        r = self.j.api(name, payload)
        return r.status_code, r.json()

    def test_full_journey_with_actual_database_state(self):
        deal = self.j.deal
        # 1-3: original quotation, eligibility and simulated outreach by the worker
        attempt = RecoveryAttempt.objects.get(deal=deal)
        self.assertEqual((attempt.state, attempt.is_simulated), (AttemptState.PROVIDER_ACCEPTED, True))
        self.assertEqual(Quote.objects.get(deal=deal, kind="original").total_payable_paise, 65_000 * RUPEE)
        self.assertEqual(SimulatedMessage.objects.filter(conversation=self.j.conv).count(), 1)
        # 4-5: the customer objects; requirements tied to that customer-authored event
        objection = self.j.say("This is too expensive. My budget is 54000 with delivery to 999001; I own a monitor "
                               "and need at least 16 GB RAM.")
        # Release closure §1a: the hint is proposed as a brief; the customer confirms it exactly; then search.
        status, body = self.call("find_alternatives", {
            "requirements": dict(DEMO_REQ), "source_event_ref": objection.reference})
        self.assertEqual((status, body["code"], body["data"]["presented"]), (200, "REQUIREMENTS_UNCONFIRMED", True))
        self.assertEqual(Quote.objects.filter(deal=deal, kind="revised").count(), 0)
        brief_ok = self.j.say("CONFIRM %s" % body["data"]["brief_ref"])
        status, body = self.call("find_alternatives", {"source_event_ref": brief_ok.reference})
        self.assertEqual((status, body["code"]), (200, "OK"))
        self.assertEqual([c["total_payable_paise"] for c in body["data"]["candidates"]], [TOTAL["B"]])
        self.assertTrue(body["simulated"])
        self.assertNotIn("cost", str(body).replace("combined_margin", "").replace("merchandise_margin", ""))
        # 6-7: ranked alternative -> persisted, presented revised quotation
        ref = body["data"]["candidates"][0]["candidate_ref"]
        status, body = self.call("create_revised_quote", {"candidate_ref": ref})
        self.assertEqual((status, body["code"], body["data"]["presented"]), (200, "OK", True))
        offer = body["data"]["offer_ref"]
        quote = Quote.objects.get(reference=offer)
        self.assertEqual((quote.status, quote.total_payable_paise, quote.presented_message.conversation_id),
                         ("presented", TOTAL["B"], self.j.conv.pk))
        self.assertIn("CONFIRM %s" % offer, quote.presented_message.body)
        self.assertEqual(Order.objects.count(), 0)
        self.assertEqual(held(), {})  # nothing is held before the customer accepts
        # 8: the customer authorizes exactly that revised quotation
        # Corrected (integrity cycle, F07): the message is stamped with the real time; a timestamp 5 minutes
        # in the future is now refused as future-dated acceptance.
        accept = self.j.say("CONFIRM %s" % offer)
        # 9-11: confirmation -> reservation -> persistent order, payment pending
        status, body = self.call("confirm_order", {"offer_ref": offer, "customer_event_ref": accept.reference})
        self.assertEqual((status, body["code"], body["data"]["payment_status"]), (200, "CONFIRMED", "pending"))
        order = Order.objects.get(deal=deal)
        self.assertEqual((order.total_payable_paise, order.status, order.payment_status, order.quote_id),
                         (TOTAL["B"], "confirmed", "pending", quote.pk))
        self.assertEqual(held(), {s: 1 for s in ("CASE-1", "CPU-B1", "MB-B1", "PSU-1", "RAM-16", "SSD-512")})
        self.assertEqual(Deal.objects.get(pk=deal.pk).status, DealStatus.CONFIRMED)
        # 12: the retailer sees the records (dashboard and Admin) from the database
        staff = User.objects.create_user("retailer", password="TEST-ONLY-staff-pass", is_staff=True)
        staff.user_permissions.set(Permission.objects.filter(codename__in=["view_deal", "view_order"]))
        client = Client()
        client.force_login(staff)
        page = client.get("/dashboard/").content.decode()
        for needle in (order.reference, offer, "Payment pending", "not revenue", "CPU-B1×1", "₹53,750.00"):
            self.assertIn(needle, page)
        self.assertContains(client.get("/admin/recovery/order/%d/change/" % order.pk), order.reference)
        # retry journey: repeating the confirmation duplicates nothing
        before = (Order.objects.count(), held(), BusinessEvent.objects.count())
        for _ in range(2):
            status, body = self.call("confirm_order", {"offer_ref": offer, "customer_event_ref": accept.reference})
            self.assertEqual((status, body["code"]), (200, "ALREADY_CONFIRMED"))
        self.assertEqual((Order.objects.count(), held(), BusinessEvent.objects.count()), before)
        # get_deal_context now reports the order, never a new action path
        status, body = self.call("get_deal_context", {})
        self.assertEqual(body["data"]["order"]["order_ref"], order.reference)
        self.assertEqual(body["data"]["supported_actions"], ["close_recovery"])

    def test_api_boundary_rejects_unauthenticated_malformed_and_foreign_calls(self):
        r = self.j.api("find_alternatives", {"requirements": dict(DEMO_REQ), "source_event_ref": "x"}, secret="wrong" * 8)
        self.assertEqual(r.status_code, 401)
        for payload in ({"requirements": dict(DEMO_REQ)}, {"requirements": "x", "source_event_ref": "E1"},
                        {"requirements": dict(DEMO_REQ, discount_percent=50), "source_event_ref": "E1"},
                        {"requirements": dict(DEMO_REQ), "source_event_ref": "bad ref!"},
                        {"requirements": dict(DEMO_REQ), "source_event_ref": "E1", "price": 1}):
            with self.subTest(payload=payload):
                self.assertEqual(self.j.api("find_alternatives", payload).status_code, 400)
        self.assertEqual(self.j.api("create_revised_quote", {"candidate_ref": "CAND-NOPE"}).status_code, 403)
        self.assertEqual(self.j.api("confirm_order", {"offer_ref": "Q-X-v2", "customer_event_ref": "E1"}).status_code, 403)
        for name in ("create_revised_quote", "confirm_order"):  # no model-supplied amount or identity is accepted
            self.assertEqual(self.j.api(name, {"candidate_ref": "C1", "offer_ref": "Q", "customer_event_ref": "E",
                                               "customer_id": 1, "total_payable_paise": 1}).status_code, 400)

    def test_exception_journey_no_feasible_offer_leads_to_a_retailer_case(self):
        objection = self.j.say("I can only spend 40000")
        status, body = self.call("find_alternatives", {
            "requirements": dict(DEMO_REQ, budget_paise=40_000 * RUPEE), "source_event_ref": objection.reference})
        self.assertEqual(body["code"], "REQUIREMENTS_UNCONFIRMED")  # release closure §1a: the customer confirms first
        objection = self.j.say("CONFIRM %s" % body["data"]["brief_ref"])
        status, body = self.call("find_alternatives", {"source_event_ref": objection.reference})
        self.assertEqual((status, body["code"]), (200, "NO_FEASIBLE_OFFER"))  # a controlled outcome, no fabricated offer
        self.assertEqual(body["data"]["candidates"], [])
        self.assertTrue(body["data"]["rejected"])
        self.assertEqual(Quote.objects.filter(kind="revised").count(), 0)
        status, body = self.call("escalate_deal", {"reason": "unsupported_requirement",
                                                   "summary": "no configuration within 40,000"})
        self.assertEqual((status, body["code"]), (200, "ESCALATED"))
        case = EscalationCase.objects.get(deal=self.j.deal)
        self.assertEqual((case.status, case.reason), ("open", "unsupported_requirement"))
        self.assertEqual(Deal.objects.get(pk=self.j.deal.pk).status, DealStatus.ESCALATED)
        status, body = self.call("find_alternatives", {"requirements": dict(DEMO_REQ),
                                                       "source_event_ref": objection.reference})
        self.assertEqual((status, body["code"]), (409, "ESCALATED"))  # automation stays blocked

    def test_exception_journey_stock_gone_at_confirmation_is_a_controlled_escalation(self):
        quote = self.j.offer()
        accept = self.j.accept(quote)
        stock("CPU-B1", on_hand=0)  # sold elsewhere after the offer (integrity cycle: lower on_hand, holds are orders')
        status, body = self.call("confirm_order", {"offer_ref": quote.reference,
                                                   "customer_event_ref": accept.reference})
        self.assertEqual((status, body["code"], body["data"]["skus"]), (409, "STOCK_CHANGED", ["CPU-B1"]))
        self.assertEqual((Order.objects.count(), Reservation.objects.count()), (0, 0))
        # Corrected expectation (integrity cycle, I1): the lost stock is no longer simulated as a hold.
        self.assertEqual(held(), {})  # untouched: nothing partial was reserved
        self.assertEqual(Inventory.objects.get(product__sku="CPU-B1").on_hand, 0)
        self.assertEqual(EscalationCase.objects.get(deal=self.j.deal).status, "open")
        self.assertEqual(Quote.objects.get(pk=quote.pk).status, "presented")

    def test_safety_journey_stop_prevents_outreach_offers_and_orders(self):
        from recovery.providers.simulated import SimulatedTransport
        from recovery.tests.helpers import m2_deal

        # a suppressed customer gets no outreach from the worker
        stopped = m2_deal(M2_NOW - DAY)
        Customer.objects.filter(pk=stopped.customer_id).update(opted_out_at=M2_NOW - timedelta(hours=2))
        dispatch.run_cycle(transport=SimulatedTransport(), now=M2_NOW + timedelta(hours=1))
        self.assertFalse(RecoveryAttempt.objects.filter(deal=stopped).exists())
        # a STOP after presentation blocks the confirmation
        quote = self.j.offer()
        accept = self.j.accept(quote)
        self.j.say("STOP", now=self.j.t + timedelta(minutes=6))
        status, body = self.call("confirm_order", {"offer_ref": quote.reference,
                                                   "customer_event_ref": accept.reference})
        self.assertEqual((status, body["code"]), (409, "OPTED_OUT"))
        self.assertEqual((Order.objects.count(), held()), (0, {}))
        event = self.j.say("hello again", now=self.j.t + timedelta(minutes=7))
        status, body = self.call("find_alternatives", {"requirements": dict(DEMO_REQ),
                                                       "source_event_ref": event.reference})
        self.assertEqual((status, body["code"]), (409, "OPTED_OUT"))


class DemoHarnessSafety(TestCase):
    def test_demo_m4_refuses_outside_the_demo_environment_and_writes_nothing(self):
        from django.core.management import CommandError, call_command

        Journey()  # catalogue, verified test configurations and a deal exist
        before = (Deal.objects.count(), Order.objects.count(), Inventory.objects.filter(reserved__gt=0).count())
        for args in (["--run"], ["--verify-synthetic"], ["--reset-m4"], ["--status"]):
            with self.subTest(args=args), self.assertRaises(CommandError):
                call_command("demo_m4", *args)
        self.assertEqual((Deal.objects.count(), Order.objects.count(), Inventory.objects.filter(reserved__gt=0).count()),
                         before)

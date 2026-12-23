"""Stage 8C.3 behavioral tests:
- Customer price-concession request escalates cleanly (no autonomous discount),
  appears in Retailer Action Inbox with constraints & quotation context, never
  implies live native handoff in simulation.
- Unauthorized staff cannot approve discounts; margin-violating discounts are
  refused; non-price-concession escalations (complaints, retired deals) remain
  strictly refused by discounts.approve().
- Authorized staff approves a commercially valid line discount via existing
  LineDiscountAdmin -> atomically resolves the open price_concession case,
  issues and presents an immutable replacement quotation -> simulated customer
  explicitly confirms replacement -> atomic payment-pending order & inventory
  reservation + idempotent replay.
- Zero private cost leakage, zero raw PII, demo-only command isolation.
"""
from datetime import timedelta

from django.contrib.auth.models import Permission, User
from django.core.management import CommandError, call_command
from django.test import Client, TestCase, override_settings
from django.utils import timezone

from recovery import live_catalogue
from recovery.models import (
    BusinessPolicy, Deal, DealStatus, DeliveryZone, EscalationCase, EscalationReason,
    HandoffStatus, Inventory, LineDiscount, Order, Product, Quote, Reservation,
)
from recovery.providers.simulated import SimulatedTransport
from recovery.services import deals as deal_svc
from recovery.services import delivery, discounts, dispatch, escalation, presentation, quoting, stop_intent

OEM_ORIGINAL_SKUS = (
    "CPU-R5-5600GT", "MB-B550M-VDHW", "RAM-LPX-16G-3200",
    "SSD-SN580-1T", "PSU-A550BN-550W", "CASE-MATREXX40", "MON-LG-24MR400B",
)
INTEL_CORE_SKUS = (
    "CPU-I5-12400", "MB-H610M-E-D4", "RAM-LPX-16G-3200",
    "SSD-SN580-500G", "PSU-A550BN-550W", "CASE-MATREXX40",
)


class Stage8C3RetailerInterventionTests(TestCase):
    def setUp(self):
        self.viewer = User.objects.create_user("viewer8c3", password="TEST-ONLY-pass-8c3", is_staff=True)
        self.viewer.user_permissions.add(Permission.objects.get(codename="view_deal"))
        self.retailer = User.objects.create_user("retailer8c3", password="TEST-ONLY-pass-8c3b", is_staff=True)
        self.retailer.user_permissions.set(
            Permission.objects.filter(
                content_type__app_label="recovery",
                codename__in=(
                    "view_deal", "change_deal", "add_linediscount", "change_linediscount",
                    "view_linediscount", "view_escalationcase", "change_escalationcase",
                    "view_quote", "view_product", "view_order",
                ),
            )
        )

        now = timezone.now()
        live_catalogue.load_genuine_catalogue(verified_by="retailer-tech-lead")
        BusinessPolicy.objects.update_or_create(key="default", defaults={"min_gross_margin_bps": 800})
        DeliveryZone.objects.update_or_create(
            pin_code="560001",
            defaults={
                "enabled": True, "retailer_backed": True,
                "net_fee_paise": 21186, "tax_bps": 1800, "net_cost_paise": 15000,
                "lead_time_terms": "Next-day local delivery",
            },
        )
        self.customer = deal_svc.register_customer(
            "+919000008088", display_name="Discount Buyer 8C3",
            opt_in_evidence="TEST-ONLY-OPTIN-8C3", is_synthetic=True,
            now=now - timedelta(hours=30),
        )
        delivery.verify_address(
            self.customer.pk, address_text="SYNTHETIC demo address, PIN 560001", pin_code="560001",
            verified_by="retailer8c3", evidence_ref="TEST-ONLY-ADDR-8C3", now=now - timedelta(hours=29),
        )
        prods = {p.sku: p for p in Product.objects.filter(sku__in=OEM_ORIGINAL_SKUS, is_synthetic=False)}
        self.deal = deal_svc.create_deal_with_original_quote(
            self.customer, "DR-8C3-DISC", [(prods[s], 1) for s in OEM_ORIGINAL_SKUS],
            now=now - timedelta(hours=30), is_synthetic=True,
        )
        # Advance cleanly to a presented revised quote (₹45,150.00 Intel i5-12400)
        transport = SimulatedTransport()
        dispatch.run_cycle(transport=transport, now=now - timedelta(minutes=10))
        conv = self.deal.simulated_conversation
        ev1 = stop_intent.receive_inbound(conv, reference="EV-8C3-1", author="customer",
                                          text="Budget 54000, 16GB RAM, own monitor", now=now - timedelta(minutes=9))
        req = {
            "fulfilment": "delivery", "destination_pin": "560001",
            "budget_paise": 5_400_000, "budget_includes_delivery": True,
            "min_ram_gb": 16, "owned_roles": ["monitor"],
        }
        code, data = quoting.find_alternatives(self.deal.pk, requirements=req, source_event_ref=ev1.reference,
                                               now=now - timedelta(minutes=9), transport=transport)
        self.assertEqual(code, "REQUIREMENTS_UNCONFIRMED")
        ev2 = stop_intent.receive_inbound(conv, reference="EV-8C3-2", author="customer",
                                          text=f"CONFIRM {data['brief_ref']}", now=now - timedelta(minutes=8))
        code2, data2 = quoting.find_alternatives(self.deal.pk, requirements=None, source_event_ref=ev2.reference,
                                                 now=now - timedelta(minutes=8), transport=transport)
        self.assertEqual(code2, "OK")
        _c, self.v2 = quoting.create_revised_quote(
            self.deal.pk, candidate_ref=data2["candidates"][0]["candidate_ref"], now=now - timedelta(minutes=7),
        )
        p_code, self.v2 = presentation.present_quote(self.v2.pk, now=now - timedelta(minutes=7), transport=transport)
        self.assertEqual(p_code, "OK")
        self.assertEqual(self.v2.total_payable_paise, 4_515_000)
        self.sim_url = f"/dashboard/demo-simulator/{self.deal.reference}/"

    def _client(self, user):
        c = Client()
        c.force_login(user)
        return c

    @override_settings(DEALRESCUE_ENV="demo")
    def test_price_concession_escalation_inbox_admin_discount_replacement_and_order_journey(self):
        ret_c = self._client(self.retailer)
        view_c = self._client(self.viewer)

        # 1. Customer requests further price concession via Simulated Customer Console
        r_esc = ret_c.post(self.sim_url, {
            "action": "request_discount",
            "discount_message": "Can you offer ₹1,000 extra discount on the Intel CPU so I can confirm today?",
            "requested_budget_rupees": "44000",
        }, follow=True)
        self.assertEqual(r_esc.status_code, 200)
        self.deal.refresh_from_db()
        self.assertEqual(self.deal.status, DealStatus.ESCALATED)
        case = EscalationCase.objects.get(deal=self.deal)
        self.assertEqual(case.reason, EscalationReason.PRICE_CONCESSION)
        self.assertEqual(case.status, EscalationCase.Status.OPEN)
        self.assertEqual(case.handoff_status, HandoffStatus.SIMULATED)
        self.assertTrue(case.handoff_simulated)
        # No autonomous discount created
        self.assertEqual(LineDiscount.objects.filter(deal=self.deal).count(), 0)

        # 2. Case appears in Retailer Action Inbox with permission-gated discount link & zero cost/PII
        inbox_ret = ret_c.get("/dashboard/inbox/?tab=open").content.decode()
        self.assertIn(case.reference, inbox_ret)
        self.assertIn(self.v2.reference, inbox_ret)
        self.assertIn("Simulated only (not verified)", inbox_ret)
        self.assertIn(f"/admin/recovery/linediscount/add/?source_quote={self.v2.pk}", inbox_ret)
        self.assertNotIn("cost", inbox_ret.lower())
        self.assertNotIn(self.customer.phone_e164, inbox_ret)

        inbox_view = view_c.get("/dashboard/inbox/?tab=open").content.decode()
        self.assertNotIn("/admin/recovery/linediscount/add/", inbox_view)

        # 3. Unauthorized staff cannot approve discounts
        cpu = Product.objects.get(sku="CPU-I5-12400")
        self.assertEqual(view_c.post("/admin/recovery/linediscount/add/", {
            "source_quote": self.v2.pk, "product": cpu.pk,
            "amount_net_paise": 100_000, "reason": "Unauthorized attempt",
        }).status_code, 403)

        # 4. Margin-violating discount (₹3,000 net off -> fails 8% margin floor) refused by Admin
        r_bad = ret_c.post("/admin/recovery/linediscount/add/", {
            "source_quote": self.v2.pk, "product": cpu.pk,
            "amount_net_paise": 300_000, "reason": "Excessive concession violating margin",
        })
        self.assertEqual(r_bad.status_code, 403)
        self.assertEqual(LineDiscount.objects.filter(deal=self.deal).count(), 0)
        self.deal.refresh_from_db()
        self.assertEqual(self.deal.status, DealStatus.ESCALATED)

        # 5. Commercially valid discount (₹1,000 net off CPU-I5-12400 -> ₹1,180 incl. GST -> ₹43,970.00)
        r_ok = ret_c.post("/admin/recovery/linediscount/add/", {
            "source_quote": self.v2.pk, "product": cpu.pk,
            "amount_net_paise": 100_000, "reason": "Retailer approved ₹1,000 net loyalty concession",
        })
        self.assertEqual(r_ok.status_code, 302)

        case.refresh_from_db()
        self.deal.refresh_from_db()
        self.v2.refresh_from_db()
        self.assertEqual(case.status, EscalationCase.Status.RESOLVED)
        self.assertEqual(self.deal.status, DealStatus.RECOVERY_ACTIVE)
        self.assertEqual(self.v2.status, Quote.Status.SUPERSEDED)

        v3 = Quote.objects.get(deal=self.deal, replaces=self.v2)
        self.assertEqual(v3.status, Quote.Status.PRESENTED)
        self.assertEqual(v3.total_payable_paise, 4_397_000)  # ₹43,970.00 exact
        self.assertIn("retailer discount INR 1,000.00 before tax", v3.presented_message.body)

        # 6. Simulated customer explicitly confirms exact replacement quotation -> Order & Reservation
        r_conf = ret_c.post(self.sim_url, {
            "action": "confirm_order",
            "confirm_text": f"CONFIRM {v3.reference}",
        }, follow=True)
        self.assertEqual(r_conf.status_code, 200)
        order = Order.objects.get(deal=self.deal)
        self.assertEqual(order.total_payable_paise, 4_397_000)
        self.assertEqual(order.status, Order.Status.CONFIRMED)
        self.assertEqual(order.payment_status, Order.Payment.PENDING)
        self.assertEqual(order.reservation.status, Reservation.Status.ACTIVE)
        for sku in INTEL_CORE_SKUS:
            self.assertEqual(Inventory.objects.get(product__sku=sku).reserved, 1, sku)
        self.assertEqual(Inventory.objects.get(product__sku="MON-LG-24MR400B").reserved, 0)

        # 7. Idempotent replay -> ALREADY_CONFIRMED, zero duplicates
        r_rep = ret_c.post(self.sim_url, {"action": "replay_confirm"}, follow=True)
        self.assertIn("ALREADY_CONFIRMED", r_rep.content.decode())
        self.assertEqual(Order.objects.filter(deal=self.deal).count(), 1)
        self.assertEqual(Inventory.objects.get(product__sku="CPU-I5-12400").reserved, 1)

    def test_non_price_concession_escalations_remain_strictly_refused_by_discounts_approve(self):
        escalation.escalate(
            self.deal.pk, reason=EscalationReason.COMPLAINT, summary="Customer complaint",
            source="agent_function", transport=SimulatedTransport(), is_simulated=True,
        )
        with self.assertRaises(discounts.DiscountRefused):
            discounts.approve(
                source_quote_id=self.v2.pk, sku="CPU-I5-12400", amount_net_paise=100_000,
                approved_by="retailer8c3", reason="Must be refused on complaint escalation",
            )
        self.assertEqual(LineDiscount.objects.filter(deal=self.deal).count(), 0)

    def test_prepare_discount_demo_refuses_outside_demo_env(self):
        with self.assertRaises(CommandError):
            call_command("prepare_discount_demo")

    def test_retired_resolved_escalation_and_post_escalation_stop_remain_refused(self):
        # 1. Retired / resolved escalation (like DEAL-LIVE-001) with zero open price_concession case -> refused
        case, _ = escalation.escalate(
            self.deal.pk, reason=EscalationReason.OTHER, summary="Retired defective demo fixture",
            source="staff", transport=SimulatedTransport(), is_simulated=True, request_handoff=False,
        )
        escalation.resolve_case(case.pk, actor="retailer8c3")
        with self.assertRaises(discounts.DiscountRefused):
            discounts.approve(
                source_quote_id=self.v2.pk, sku="CPU-I5-12400", amount_net_paise=100_000,
                approved_by="retailer8c3", reason="Must be refused on resolved non-concession escalation",
            )

        # 2. Price-concession escalation followed by customer STOP -> strictly refused
        self.deal.status = DealStatus.RECOVERY_ACTIVE
        self.deal.save(update_fields=["status"])
        escalation.escalate(
            self.deal.pk, reason=EscalationReason.PRICE_CONCESSION, summary="Need extra discount",
            source="agent_function", transport=SimulatedTransport(), is_simulated=True,
        )
        stop_intent.receive_inbound(
            self.deal.simulated_conversation, reference="EV-8C3-STOP", author="customer", text="STOP",
        )
        with self.assertRaises(discounts.DiscountRefused):
            discounts.approve(
                source_quote_id=self.v2.pk, sku="CPU-I5-12400", amount_net_paise=100_000,
                approved_by="retailer8c3", reason="Must be refused after customer STOP",
            )
        self.assertEqual(LineDiscount.objects.filter(deal=self.deal).count(), 0)

    @override_settings(DEALRESCUE_ENV="demo")
    def test_provenance_labels_appear_on_workspace_and_simulator_without_hiding_candidates(self):
        ret_c = self._client(self.retailer)
        sim_html = ret_c.get(self.sim_url).content.decode()
        self.assertIn("OEM Verified", sim_html)
        self.assertIn("Step 4B", sim_html)
        self.assertNotIn("cost", sim_html.lower())

        ws_html = ret_c.get(f"/dashboard/deals/{self.deal.reference}/").content.decode()
        self.assertIn("OEM Verified", ws_html)
        self.assertIn(f"/admin/recovery/linediscount/add/?source_quote={self.v2.pk}", ws_html)
        self.assertNotIn("cost", ws_html.lower())

    @override_settings(DEALRESCUE_ENV="demo")
    def test_prepare_discount_demo_preserves_stalled_demo_deal_untouched(self):
        from io import StringIO

        out1 = StringIO()
        call_command("prepare_stalled_demo", stdout=out1)
        stalled = Deal.objects.get(reference="DR-OEM-STALLED")
        self.assertEqual(stalled.status, DealStatus.ISSUED)

        out2 = StringIO()
        call_command("prepare_discount_demo", stdout=out2)
        disc = Deal.objects.get(reference="DR-OEM-DISCOUNT")
        self.assertEqual(disc.status, DealStatus.RECOVERY_ACTIVE)
        v2 = disc.quotes.filter(kind=Quote.Kind.REVISED).order_by("-version").first()
        self.assertIsNotNone(v2)
        self.assertEqual(v2.status, Quote.Status.PRESENTED)
        self.assertEqual(v2.total_payable_paise, 4_515_000)

        # DR-OEM-STALLED must remain completely untouched (ISSUED, 0 attempts, 0 orders)
        stalled.refresh_from_db()
        self.assertEqual(stalled.status, DealStatus.ISSUED)
        self.assertEqual(stalled.attempts.count(), 0)
        self.assertFalse(Order.objects.filter(deal=stalled).exists())

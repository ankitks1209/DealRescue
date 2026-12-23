"""Stage 8C.2 behavioral tests:
- Demo-only Simulated Customer Console (/dashboard/demo-simulator/<reference>/):
  * Strict DEALRESCUE_ENV == 'demo' gate (404 outside demo and when LIVE_MODE_ENABLED=True).
  * 404 on public Kipps URLConf (config.urls_kipps_public).
  * Staff auth (302 anon, 403 non-staff, 403 POST without change_deal, CSRF enforced).
  * Persistent SIMULATED CUSTOMER labeling, zero 'cost' substring, zero raw phone.
- Complete repeatable commercial recovery journey on genuine OEM ₹65,000 stalled quote:
  stalled -> outreach -> propose brief -> reject vague brief confirmation ->
  explicit CONFIRM <brief_ref> -> ranked optimization (#1 Intel ₹45,150.00,
  #2 AMD ₹50,049.98; 8 GB & >₹54k rejected) -> create/present revised quote ->
  reject vague acceptance -> explicit CONFIRM <offer_ref> -> atomic order &
  inventory reservation (payment pending, not revenue) -> idempotent replay.
"""
from datetime import timedelta

from django.contrib.auth.models import Permission, User
from django.test import Client, TestCase, override_settings
from django.utils import timezone

from recovery import live_catalogue
from recovery.models import (
    BusinessPolicy, Deal, DealStatus, DeliveryZone, Inventory, Order, Product,
    Quote, QuoteCandidate, QuoteRequirements, Reservation,
)
from recovery.services import deals as deal_svc
from recovery.services import delivery

OEM_ORIGINAL_SKUS = (
    "CPU-R5-5600GT", "MB-B550M-VDHW", "RAM-LPX-16G-3200",
    "SSD-SN580-1T", "PSU-A550BN-550W", "CASE-MATREXX40", "MON-LG-24MR400B",
)
INTEL_CORE_SKUS = (
    "CPU-I5-12400", "MB-H610M-E-D4", "RAM-LPX-16G-3200",
    "SSD-SN580-500G", "PSU-A550BN-550W", "CASE-MATREXX40",
)


class Stage8C2DemoJourneyTests(TestCase):
    def setUp(self):
        self.viewer = User.objects.create_user("viewer8c2", password="TEST-ONLY-pass-8c2", is_staff=True)
        self.viewer.user_permissions.add(Permission.objects.get(codename="view_deal"))
        self.operator = User.objects.create_user("op8c2", password="TEST-ONLY-pass-8c2b", is_staff=True)
        self.operator.user_permissions.set(
            Permission.objects.filter(content_type__app_label="recovery", codename__in=("view_deal", "change_deal"))
        )
        self.plain = User.objects.create_user("plain8c2", password="TEST-ONLY-pass-8c2c")

        now = timezone.now()
        live_catalogue.load_genuine_catalogue(verified_by="retailer-tech-lead")
        BusinessPolicy.objects.update_or_create(key="default", defaults={"min_gross_margin_bps": 800})
        DeliveryZone.objects.update_or_create(
            pin_code="560001",
            defaults={
                "enabled": True, "retailer_backed": True,
                "net_fee_paise": 21186, "tax_bps": 1800, "net_cost_paise": 15000,
                "lead_time_terms": "Next business day local retailer delivery",
            },
        )
        self.customer = deal_svc.register_customer(
            "+919000008099", display_name="Demo Buyer 8C2",
            opt_in_evidence="TEST-ONLY-OPTIN-8C2", is_synthetic=True,
            now=now - timedelta(hours=30),
        )
        delivery.verify_address(
            self.customer.pk, address_text="SYNTHETIC test address 560001", pin_code="560001",
            verified_by="ops8c2", evidence_ref="TEST-ONLY-ADDR-8C2", now=now - timedelta(hours=29),
        )
        prods = {p.sku: p for p in Product.objects.filter(sku__in=OEM_ORIGINAL_SKUS, is_synthetic=False)}
        self.deal = deal_svc.create_deal_with_original_quote(
            self.customer, "DR-8C2-OEM", [(prods[s], 1) for s in OEM_ORIGINAL_SKUS],
            now=now - timedelta(hours=30), is_synthetic=True,
        )
        self.sim_url = f"/dashboard/demo-simulator/{self.deal.reference}/"

    def _client(self, user, *, enforce_csrf=False):
        c = Client(enforce_csrf_checks=enforce_csrf)
        c.force_login(user)
        return c

    def test_simulator_isolation_auth_and_csrf_guards(self):
        # Outside demo environment -> 404 even for operator
        op_c = self._client(self.operator)
        self.assertEqual(op_c.get(self.sim_url).status_code, 404)

        # In demo environment: still 404 on public Kipps URLConf
        with override_settings(DEALRESCUE_ENV="demo", ROOT_URLCONF="config.urls_kipps_public"):
            self.assertEqual(op_c.get(self.sim_url).status_code, 404)

        # In demo environment with LIVE_MODE_ENABLED=True -> 404 fail-closed
        with override_settings(DEALRESCUE_ENV="demo", LIVE_MODE_ENABLED=True):
            self.assertEqual(op_c.get(self.sim_url).status_code, 404)

        # In demo environment: anon -> 302, plain -> 403, view-only POST -> 403, missing CSRF -> 403
        with override_settings(DEALRESCUE_ENV="demo"):
            self.assertEqual(Client().get(self.sim_url).status_code, 302)
            self.assertEqual(self._client(self.plain).get(self.sim_url).status_code, 403)
            viewer_c = self._client(self.viewer)
            self.assertEqual(viewer_c.get(self.sim_url).status_code, 200)
            self.assertEqual(viewer_c.post(self.sim_url, {"action": "run_outreach"}).status_code, 403)
            csrf_c = self._client(self.operator, enforce_csrf=True)
            self.assertEqual(csrf_c.post(self.sim_url, {"action": "run_outreach"}).status_code, 403)

    @override_settings(DEALRESCUE_ENV="demo")
    def test_complete_end_to_end_oem_recovery_journey_and_idempotent_replay(self):
        op_c = self._client(self.operator)

        # 0. Starting state: stalled ₹65,000 quote, SIMULATED CUSTOMER banner, no PII/cost leak
        r0 = op_c.get(self.sim_url)
        self.assertEqual(r0.status_code, 200)
        html0 = r0.content.decode()
        self.assertIn("SIMULATED CUSTOMER", html0)
        self.assertIn("Q-DR-8C2-OEM-v1", html0)
        self.assertIn("₹65,000.00", html0)
        self.assertNotIn("cost", html0.lower())
        self.assertNotIn(self.customer.phone_e164, html0)

        # 1. Execute simulated recovery outreach through real dispatch service
        r1 = op_c.post(self.sim_url, {"action": "run_outreach"}, follow=True)
        self.assertEqual(r1.status_code, 200)
        self.deal.refresh_from_db()
        self.assertEqual(self.deal.status, DealStatus.RECOVERY_ACTIVE)

        # 2. Customer expresses ₹54,000 delivery-inclusive budget, 16 GB RAM, owns monitor
        r2 = op_c.post(self.sim_url, {
            "action": "propose_requirements",
            "customer_message": "₹65,000 is over my budget. I need delivery to 560001 under ₹54,000 with 16 GB RAM, and I already have a monitor.",
            "budget_rupees": "54000",
            "min_ram_gb": "16",
            "min_storage_gb": "",
            "fulfilment": "delivery",
            "destination_pin": "560001",
            "owned_monitor": "on",
        }, follow=True)
        self.assertEqual(r2.status_code, 200)
        brief = QuoteRequirements.objects.get(deal=self.deal)
        self.assertEqual(brief.status, "proposed")
        self.assertTrue(brief.reference.startswith("BR-"))
        self.assertEqual(QuoteCandidate.objects.filter(deal=self.deal).count(), 0)

        # 3a. Vague confirmation must NOT confirm brief or run optimization
        r3a = op_c.post(self.sim_url, {
            "action": "confirm_brief",
            "confirm_text": "yes sounds good",
        }, follow=True)
        self.assertEqual(r3a.status_code, 200)
        brief.refresh_from_db()
        self.assertEqual(brief.status, "proposed")
        self.assertEqual(QuoteCandidate.objects.filter(deal=self.deal).count(), 0)

        # 3b. Explicit CONFIRM <brief_ref> confirms brief and runs optimization
        r3b = op_c.post(self.sim_url, {
            "action": "confirm_brief",
            "confirm_text": f"CONFIRM {brief.reference}",
        }, follow=True)
        self.assertEqual(r3b.status_code, 200)
        brief.refresh_from_db()
        self.assertEqual(brief.status, "confirmed")
        cands = list(QuoteCandidate.objects.filter(deal=self.deal).order_by("rank"))
        self.assertGreaterEqual(len(cands), 2)
        self.assertEqual(cands[0].total_payable_paise, 4_515_000)  # Intel i5-12400 ₹45,150.00
        self.assertEqual(cands[1].total_payable_paise, 5_004_998)  # AMD 5500GT ₹50,049.98
        html3b = r3b.content.decode()
        self.assertIn("₹45,150.00", html3b)
        self.assertIn("₹50,049.98", html3b)
        self.assertIn("RAM below minimum", html3b)
        self.assertIn("Over budget", html3b)

        # 4. Create & present immutable revised quotation for Rank #1 (Intel i5-12400)
        r4 = op_c.post(self.sim_url, {
            "action": "create_present_offer",
            "candidate_ref": cands[0].reference,
        }, follow=True)
        self.assertEqual(r4.status_code, 200)
        rev_quote = Quote.objects.get(deal=self.deal, kind=Quote.Kind.REVISED)
        self.assertEqual(rev_quote.status, Quote.Status.PRESENTED)
        self.assertEqual(rev_quote.total_payable_paise, 4_515_000)
        self.assertEqual(Order.objects.filter(deal=self.deal).count(), 0)

        # 5a. Vague acceptance must NOT create order or hold stock
        r5a = op_c.post(self.sim_url, {
            "action": "confirm_order",
            "confirm_text": "okay please book it",
        }, follow=True)
        self.assertEqual(r5a.status_code, 200)
        self.assertEqual(Order.objects.filter(deal=self.deal).count(), 0)
        self.assertEqual(Inventory.objects.get(product__sku="CPU-I5-12400").reserved, 0)

        # 5b. Explicit CONFIRM <offer_ref> creates payment-pending order & reserves stock atomically
        r5b = op_c.post(self.sim_url, {
            "action": "confirm_order",
            "confirm_text": f"CONFIRM {rev_quote.reference}",
        }, follow=True)
        self.assertEqual(r5b.status_code, 200)
        order = Order.objects.get(deal=self.deal)
        self.assertEqual(order.total_payable_paise, 4_515_000)
        self.assertEqual(order.status, Order.Status.CONFIRMED)
        self.assertEqual(order.payment_status, Order.Payment.PENDING)
        self.assertEqual(order.reservation.status, Reservation.Status.ACTIVE)
        for sku in INTEL_CORE_SKUS:
            self.assertEqual(Inventory.objects.get(product__sku=sku).reserved, 1, sku)
        # Removed monitor must have 0 units reserved
        self.assertEqual(Inventory.objects.get(product__sku="MON-LG-24MR400B").reserved, 0)

        # 6. Idempotent confirmation replay -> ALREADY_CONFIRMED, zero duplicate orders or holds
        r6 = op_c.post(self.sim_url, {"action": "replay_confirm"}, follow=True)
        self.assertEqual(r6.status_code, 200)
        self.assertIn("ALREADY_CONFIRMED", r6.content.decode())
        self.assertEqual(Order.objects.filter(deal=self.deal).count(), 1)
        self.assertEqual(Reservation.objects.filter(order__deal=self.deal).count(), 1)
        self.assertEqual(Inventory.objects.get(product__sku="CPU-I5-12400").reserved, 1)

        # 7. Retailer Dashboard & Deal Workspace reflect persisted order, savings & privacy
        dash_html = op_c.get("/dashboard/").content.decode()
        self.assertIn(order.reference, dash_html)
        self.assertIn("₹45,150.00", dash_html)
        self.assertIn("not revenue", dash_html)
        self.assertNotIn("cost", dash_html.lower())

        deal_html = op_c.get(f"/dashboard/deals/{self.deal.reference}/").content.decode()
        self.assertIn(order.reference, deal_html)
        self.assertIn("₹19,850.00", deal_html)
        self.assertIn("CPU-I5-12400", deal_html)
        self.assertNotIn("cost", deal_html.lower())
        self.assertNotIn(self.customer.phone_e164, deal_html)

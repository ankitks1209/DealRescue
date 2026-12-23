"""Stage 8C.1 behavioral tests:
- Authoritative original quotation issuance via permission-gated DealAdmin
  delegating to recovery.services.deals.create_deal_with_original_quote.
- Compact Stalled Quotations experience on Operations Overview (/dashboard/)
  and Deal Workspace (/dashboard/deals/<ref>/) showing actual persisted data:
  quotation reference, masked customer, itemized hardware components, payable
  total, issued & expiry validity, truthful eligibility reason, explicit
  quotation-vs-order (0 stock held) distinction, and workspace navigation.
- Zero SQL writes/locks on GET, zero private cost/PII leakage, public URLConf
  404 isolation, and fail-closed demo-only command guard.
"""
from datetime import timedelta

from django.contrib.auth.models import Permission, User
from django.core.management import CommandError, call_command
from django.db import connection
from django.test import Client, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from recovery import live_catalogue
from recovery.models import (
    BusinessEvent, CompatibilityConfiguration, Customer, Deal, DealStatus, Inventory, Order,
    Product, Quote, QuoteLine,
)
from recovery.services import deals as deal_svc
from recovery.services import orders
from recovery.tests.helpers import DAY, m2_deal
from recovery.tests.m34_support import Journey

MUTATING_OR_LOCKING_SQL = ("INSERT ", "UPDATE ", "DELETE ", "FOR UPDATE", "FOR SHARE", "LOCK TABLE")


class Stage8C1StalledQuotationTests(TestCase):
    def setUp(self):
        self.viewer = User.objects.create_user("viewer8c1", password="TEST-ONLY-pass-8c1", is_staff=True)
        self.viewer.user_permissions.add(Permission.objects.get(codename="view_deal"))
        self.issuer = User.objects.create_user("issuer8c1", password="TEST-ONLY-pass-8c1b", is_staff=True)
        self.issuer.user_permissions.set(
            Permission.objects.filter(
                content_type__app_label="recovery",
                codename__in=("view_deal", "add_deal", "view_customer", "view_product", "view_compatibilityconfiguration"),
            )
        )
        self.admin = User.objects.create_superuser("ops8c1", "ops8c1@example.invalid", "TEST-ONLY-pass-8c1a")

    def _client(self, user):
        c = Client()
        c.force_login(user)
        return c

    def test_admin_issue_original_quotation_requires_add_deal_and_uses_authoritative_service(self):
        live_catalogue.load_genuine_catalogue(verified_by="retailer-tech-lead")
        now = timezone.now()
        customer = deal_svc.register_customer(
            "+919876548101", display_name="Demo Buyer", opt_in_evidence="TEST-ONLY-OPTIN-8C1",
            is_synthetic=True, now=now,
        )
        cfg = CompatibilityConfiguration.objects.get(
            evidence_reference="OEM-AM4-B550M-5600GT-16G-1T-20261223"
        )
        monitor = Product.objects.get(sku="MON-LG-24MR400B")

        # View-only staff cannot access /admin/recovery/deal/add/ and does not see Issue Quotation link
        viewer_c = self._client(self.viewer)
        self.assertEqual(viewer_c.get("/admin/recovery/deal/add/").status_code, 403)
        self.assertNotIn("/admin/recovery/deal/add/", viewer_c.get("/dashboard/").content.decode())
        self.assertNotIn("/admin/recovery/deal/add/", viewer_c.get("/dashboard/pipeline/").content.decode())

        # Staff with add_deal sees Issue Quotation link and can issue via DealAdmin -> deals service
        issuer_c = self._client(self.issuer)
        self.assertIn("/admin/recovery/deal/add/", issuer_c.get("/dashboard/").content.decode())
        self.assertEqual(issuer_c.get("/admin/recovery/deal/add/").status_code, 200)
        resp = issuer_c.post("/admin/recovery/deal/add/", {
            "customer": customer.pk,
            "reference": "DR-8C1-ISSUED",
            "configuration": cfg.pk,
            "extra_products": [monitor.pk],
            "is_synthetic": "on",
        })
        self.assertEqual(resp.status_code, 302)

        deal = Deal.objects.get(reference="DR-8C1-ISSUED")
        self.assertEqual(deal.status, DealStatus.ISSUED)
        quote = Quote.objects.get(deal=deal, kind=Quote.Kind.ORIGINAL)
        self.assertEqual(quote.reference, "Q-DR-8C1-ISSUED-v1")
        self.assertEqual(quote.total_payable_paise, 6_500_000)
        self.assertEqual(QuoteLine.objects.filter(quote=quote).count(), 7)
        self.assertEqual(Order.objects.filter(deal=deal).count(), 0)
        self.assertEqual(Inventory.objects.filter(product__sku="CPU-R5-5600GT").first().reserved, 0)
        self.assertTrue(BusinessEvent.objects.filter(deal=deal, kind="deal.issued").exists())

    def test_stalled_quotation_experience_shows_itemized_config_eligibility_and_order_distinction(self):
        # Run synthetic Journey BEFORE loading OEM catalogue so Journey's synthetic config wins cleanly
        j = Journey(phone="+919876548104", real_clock=True)
        q_rev = j.offer()
        ev = j.accept(q_rev)
        orders.confirm_order(j.deal.pk, offer_ref=q_rev.reference, customer_event_ref=ev.reference)

        live_catalogue.load_genuine_catalogue(verified_by="retailer-tech-lead")
        now = timezone.now()
        customer = deal_svc.register_customer(
            "+919876548102", display_name="Stalled Buyer", opt_in_evidence="TEST-ONLY-OPTIN-8C1B",
            is_synthetic=True, now=now - timedelta(hours=30),
        )
        skus = (
            "CPU-R5-5600GT", "MB-B550M-VDHW", "RAM-LPX-16G-3200",
            "SSD-SN580-1T", "PSU-A550BN-550W", "CASE-MATREXX40", "MON-LG-24MR400B",
        )
        prods = {p.sku: p for p in Product.objects.filter(sku__in=skus)}
        stalled = deal_svc.create_deal_with_original_quote(
            customer, "DR-8C1-STALLED", [(prods[s], 1) for s in skus],
            now=now - timedelta(hours=30), is_synthetic=True,
        )
        # Blocked stalled deal (no consent)
        blocked = m2_deal(now - DAY, consent=False, reference="DR-8C1-NOCONSENT", phone="+919876548103")

        client = self._client(self.viewer)
        with CaptureQueriesContext(connection) as qctx_dash:
            r_dash = client.get("/dashboard/")
        self.assertEqual(r_dash.status_code, 200)
        for q in qctx_dash.captured_queries:
            sql = " ".join(q["sql"].upper().split())
            for bad in MUTATING_OR_LOCKING_SQL:
                self.assertNotIn(bad, sql)

        dash_html = r_dash.content.decode()
        # Dedicated Stalled Quotations panel present and includes stalled deals only
        self.assertIn('id="stalled-quotations"', dash_html)
        stalled_section = dash_html.split('id="stalled-quotations"', 1)[1].split("</section>", 1)[0]
        self.assertIn("Q-DR-8C1-STALLED-v1", stalled_section)
        self.assertIn("₹65,000.00", stalled_section)
        self.assertIn("CPU-R5-5600GT", stalled_section)
        self.assertIn("MON-LG-24MR400B", stalled_section)
        self.assertIn("Not an order", stalled_section)
        self.assertIn("0 stock reserved", stalled_section)
        self.assertIn("DR-8C1-NOCONSENT", stalled_section)
        self.assertIn("No consent", stalled_section)
        self.assertNotIn(j.deal.reference, stalled_section)

        # Privacy & public URLConf isolation
        self.assertNotIn("cost", dash_html.lower())
        self.assertNotIn("+919876548102", dash_html)
        self.assertIn(customer.masked_phone, stalled_section)

        # Deal Workspace also clearly distinguishes issued quotation from order status
        with CaptureQueriesContext(connection) as qctx_deal:
            r_deal = client.get(f"/dashboard/deals/{stalled.reference}/")
        self.assertEqual(r_deal.status_code, 200)
        for q in qctx_deal.captured_queries:
            sql = " ".join(q["sql"].upper().split())
            for bad in MUTATING_OR_LOCKING_SQL:
                self.assertNotIn(bad, sql)
        deal_html = r_deal.content.decode()
        self.assertIn("Quotation issued · not an order", deal_html)
        self.assertIn("0 stock reserved", deal_html)
        self.assertNotIn("cost", deal_html.lower())
        self.assertNotIn("+919876548102", deal_html)

        with override_settings(ROOT_URLCONF="config.urls_kipps_public"):
            admin_c = self._client(self.admin)
            for blocked_path in ("/dashboard/", "/admin/recovery/deal/add/", f"/dashboard/deals/{stalled.reference}/"):
                self.assertEqual(admin_c.get(blocked_path).status_code, 404)

    def test_prepare_stalled_demo_command_refuses_outside_demo_env(self):
        before = Deal.objects.count()
        with self.assertRaises(CommandError):
            call_command("prepare_stalled_demo")
        self.assertEqual(Deal.objects.count(), before)

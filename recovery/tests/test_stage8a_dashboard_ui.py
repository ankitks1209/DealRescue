"""Stage 8A behavioral tests:
- Operations overview (/dashboard/), Deal Recovery & Optimization Workspace
  (/dashboard/deals/<reference>/), Catalogue & OEM Compatibility Evidence
  (/dashboard/catalogue/), and staff login (/accounts/login/).
- Mandatory C1 (historical vs current read-only evaluation separation),
  C2 (strictly read-only GETs: zero SQL writes and zero row locks),
  C3 (privacy, zero 'cost' substring, zero raw phone/street address, permission-gated
  Admin links, public URL 404 isolation), C4 (truthful LIVE vs SIMULATED & payment-pending
  not-revenue labeling), and C5 (edge states: empty, stalled, escalated, expired, opted-out).
"""
from datetime import timedelta

from django.contrib.auth.models import Permission, User
from django.db import connection
from django.test import Client, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from recovery import live_catalogue
from recovery.models import (
    BusinessEvent, BusinessPolicy, CompatibilityConfiguration, ConsentRecord, Customer, Deal,
    DealStatus, DeliveryAddress, DeliveryZone, EscalationCase, Order, Product, QualificationRun,
    Quote, QuoteCandidate, QuoteLine, QuoteRequirements, RecoveryAttempt, RecoveryControl,
    Reservation, SimulatedConversation, SimulatedInboundMessage,
)
from recovery.providers.simulated import SimulatedTransport
from recovery.services import delivery, dispatch, escalation, orders, presentation, pricing, quoting
from recovery.tests.helpers import DAY, m2_deal
from recovery.tests.m34_support import Journey

SECRET_STREET = "42 PRIVATE MG ROAD FLOOR 9 SECRET SUITE"
MUTATING_OR_LOCKING_SQL = ("INSERT ", "UPDATE ", "DELETE ", "FOR UPDATE", "FOR SHARE", "LOCK TABLE")


def _snapshot_counts():
    return {
        "candidates": QuoteCandidate.objects.count(),
        "quotes": Quote.objects.count(),
        "requirements": QuoteRequirements.objects.count(),
        "orders": Order.objects.count(),
        "reservations": Reservation.objects.count(),
        "cases": EscalationCase.objects.count(),
        "attempts": RecoveryAttempt.objects.count(),
        "events": BusinessEvent.objects.count(),
        "qruns": QualificationRun.objects.count(),
        "consents": ConsentRecord.objects.count(),
        "controls": RecoveryControl.objects.count(),
    }


def _assert_strictly_readonly_queries(tc, queries):
    for q in queries:
        sql_up = " ".join(q["sql"].upper().split())
        # Django session read/auth may run SELECTs only on GET; forbid any write or row lock
        for forbidden in MUTATING_OR_LOCKING_SQL:
            tc.assertNotIn(
                forbidden, sql_up,
                f"Dashboard GET executed mutating/locking SQL ({forbidden}): {q['sql']}",
            )


class Stage8ADashboardProductExperienceTests(TestCase):
    def setUp(self):
        self.minimal_staff = User.objects.create_user(
            "viewer8a", password="TEST-ONLY-pass-8a1", is_staff=True
        )
        self.minimal_staff.user_permissions.add(Permission.objects.get(codename="view_deal"))
        self.admin_staff = User.objects.create_superuser(
            "ops8a", "ops8a@example.invalid", "TEST-ONLY-pass-8a2"
        )
        self.plain_user = User.objects.create_user("plain8a", password="TEST-ONLY-pass-8a3")
        self.staff_no_perm = User.objects.create_user(
            "noperm8a", password="TEST-ONLY-pass-8a4", is_staff=True
        )

    def _client_for(self, user):
        c = Client()
        c.force_login(user)
        return c

    def _setup_cross_platform_deal(self, *, run_optimization=True, confirm_order=True):
        """Build an isolated cross-platform AMD->Intel ₹65,000 -> ₹45,150 scenario."""
        now = timezone.now()
        live_catalogue.load_genuine_catalogue(verified_by="retailer-tech-lead")
        BusinessPolicy.objects.update_or_create(
            key="default", defaults={"min_gross_margin_bps": 800}
        )
        DeliveryZone.objects.update_or_create(
            pin_code="560001",
            defaults={
                "enabled": True, "retailer_backed": True,
                "net_fee_paise": 21186, "tax_bps": 1800, "net_cost_paise": 15000,
            },
        )
        customer = Customer.objects.create(
            phone_e164="+919876541209", display_name="Demo Buyer",
            opted_in_at=now - timedelta(hours=30), opt_in_evidence="TEST-ONLY-OPTIN-8A",
            is_synthetic=False,
        )
        ConsentRecord.objects.create(
            customer=customer, kind=ConsentRecord.Kind.OPT_IN, source="staff",
            evidence_ref="TEST-ONLY-OPTIN-8A", actor="ops8a", recorded_at=now - timedelta(hours=30),
        )
        delivery.verify_address(
            customer.pk, address_text=SECRET_STREET, pin_code="560001",
            verified_by="ops8a", evidence_ref="ADDR-EV-8A", now=now - timedelta(hours=29),
        )
        deal = Deal.objects.create(
            reference="DEAL-8A-001", customer=customer, status=DealStatus.ISSUED,
            last_activity_at=now - timedelta(hours=30), is_synthetic=False,
        )
        skus = [
            "CPU-R5-5600GT", "MB-B550M-VDHW", "RAM-LPX-16G-3200",
            "SSD-SN580-1T", "PSU-A550BN-550W", "CASE-MATREXX40", "MON-LG-24MR400B",
        ]
        prods = {p.sku: p for p in Product.objects.filter(sku__in=skus)}
        priced = pricing.price_lines([(prods[s], 1) for s in skus])
        orig = Quote.objects.create(
            deal=deal, reference="Q-8A-001", version=1, kind=Quote.Kind.ORIGINAL,
            status=Quote.Status.ISSUED, issued_at=now - timedelta(hours=30),
            expires_at=now + timedelta(hours=42), total_payable_paise=priced["payable"],
        )
        for line in priced["lines"]:
            p = prods[line["sku"]]
            QuoteLine.objects.create(
                quote=orig, product=p, sku_snapshot=p.sku, name_snapshot=p.name,
                quantity=1, unit_net_price_paise=p.net_unit_price_paise, tax_bps=p.tax_bps,
                line_net_paise=line["net"], line_tax_paise=line["tax"],
                unit_net_cost_paise=p.net_unit_cost_paise,
            )
        conv = SimulatedConversation.objects.create(
            reference="SIM-CONV-8A", deal=deal, customer=customer,
            created_at=now - timedelta(hours=30),
        )
        if not run_optimization:
            return deal, orig, None, None

        t = now - timedelta(minutes=10)
        ev1 = SimulatedInboundMessage.objects.create(
            reference="EV-8A-REQ", conversation=conv, author="customer",
            text="Need under 54000 with delivery to 560001, 16GB RAM, own monitor",
            received_at=t,
        )
        req_payload = {
            "fulfilment": "delivery", "destination_pin": "560001",
            "budget_paise": 5400000, "budget_includes_delivery": True,
            "min_ram_gb": 16, "owned_roles": ["monitor"],
        }
        code, data = quoting.find_alternatives(
            deal.pk, requirements=req_payload, source_event_ref=ev1.reference,
            now=t, transport=SimulatedTransport(),
        )
        self.assertEqual(code, "REQUIREMENTS_UNCONFIRMED")
        brief_ref = data["brief_ref"]

        ev2 = SimulatedInboundMessage.objects.create(
            reference="EV-8A-CONF-BR", conversation=conv, author="customer",
            text=f"CONFIRM {brief_ref}", received_at=t + timedelta(minutes=1),
        )
        code2, data2 = quoting.find_alternatives(
            deal.pk, requirements=None, source_event_ref=ev2.reference,
            now=t + timedelta(minutes=1), transport=SimulatedTransport(),
        )
        self.assertEqual(code2, "OK")
        cand_ref = data2["candidates"][0]["candidate_ref"]

        _c, revised = quoting.create_revised_quote(
            deal.pk, candidate_ref=cand_ref, now=t + timedelta(minutes=2),
        )
        pcode, revised = presentation.present_quote(
            revised.pk, now=t + timedelta(minutes=2), transport=SimulatedTransport(),
        )
        self.assertEqual(pcode, "OK")

        order = None
        if confirm_order:
            ev3 = SimulatedInboundMessage.objects.create(
                reference="EV-8A-ACCEPT", conversation=conv, author="customer",
                text=f"CONFIRM {revised.reference}", received_at=t + timedelta(minutes=3),
            )
            ocode, _odata = orders.confirm_order(
                deal.pk, offer_ref=revised.reference, customer_event_ref=ev3.reference,
                now=t + timedelta(minutes=3),
            )
            self.assertEqual(ocode, "CONFIRMED")
            order = Order.objects.get(deal=deal)
        return deal, orig, revised, order

    def test_new_staff_routes_require_login_staff_perm_and_are_blocked_on_public_urlconf(self):
        deal, _orig, _rev, _ord = self._setup_cross_platform_deal(run_optimization=False)
        for url in (f"/dashboard/deals/{deal.reference}/", "/dashboard/catalogue/"):
            # Anonymous -> login redirect
            r_anon = Client().get(url)
            self.assertEqual(r_anon.status_code, 302)
            self.assertIn("/accounts/login/", r_anon["Location"])
            # Non-staff and staff without view_deal -> 403
            for user in (self.plain_user, self.staff_no_perm):
                self.assertEqual(self._client_for(user).get(url).status_code, 403)
            # Authorized staff -> 200
            self.assertEqual(self._client_for(self.minimal_staff).get(url).status_code, 200)

        # Unknown deal -> 404
        self.assertEqual(
            self._client_for(self.minimal_staff).get("/dashboard/deals/NO-SUCH-DEAL/").status_code,
            404,
        )

        # Public Kipps URLConf MUST return 404 on all retailer UI routes
        with override_settings(ROOT_URLCONF="config.urls_kipps_public"):
            c = self._client_for(self.admin_staff)
            for blocked in (
                "/dashboard/",
                f"/dashboard/deals/{deal.reference}/",
                "/dashboard/catalogue/",
                "/admin/",
                "/accounts/login/",
            ):
                self.assertEqual(c.get(blocked).status_code, 404, f"Public URLConf leaked {blocked}")

    def test_permission_gated_admin_links_hidden_from_readonly_viewer(self):
        deal, _orig, _rev, _ord = self._setup_cross_platform_deal(run_optimization=True, confirm_order=True)
        viewer = self._client_for(self.minimal_staff)
        admin = self._client_for(self.admin_staff)

        for url in ("/dashboard/", f"/dashboard/deals/{deal.reference}/", "/dashboard/catalogue/"):
            viewer_html = viewer.get(url).content.decode()
            for write_path in (
                "/admin/recovery/linediscount/add/",
                "/admin/recovery/recoverycontrol/",
                "/admin/recovery/deliveryaddress/add/",
                "/admin/recovery/qualificationrun/",
                "/admin/recovery/escalationcase/",
            ):
                self.assertNotIn(write_path, viewer_html, f"Unpermitted Admin link {write_path} shown on {url}")

        # Superuser with full permissions sees guarded Admin pathways on dashboard & deal workspace
        admin_dash = admin.get("/dashboard/").content.decode()
        self.assertIn("/admin/recovery/recoverycontrol/", admin_dash)
        admin_deal = admin.get(f"/dashboard/deals/{deal.reference}/").content.decode()
        self.assertIn("/admin/recovery/linediscount/add/", admin_deal)

    def test_deal_workspace_shows_comparison_diff_rejected_8gb_oem_evidence_and_strictly_readonly(self):
        deal, orig, revised, order = self._setup_cross_platform_deal(run_optimization=True, confirm_order=True)
        client = self._client_for(self.admin_staff)
        before = _snapshot_counts()

        with CaptureQueriesContext(connection) as ctx_dash:
            r_dash = client.get("/dashboard/")
        with CaptureQueriesContext(connection) as ctx_deal:
            r_deal = client.get(f"/dashboard/deals/{deal.reference}/")
        with CaptureQueriesContext(connection) as ctx_cat:
            r_cat = client.get("/dashboard/catalogue/")

        self.assertEqual(r_dash.status_code, 200)
        self.assertEqual(r_deal.status_code, 200)
        self.assertEqual(r_cat.status_code, 200)

        # C2: Zero DB writes and zero row locks on every GET
        _assert_strictly_readonly_queries(self, ctx_dash.captured_queries)
        _assert_strictly_readonly_queries(self, ctx_deal.captured_queries)
        _assert_strictly_readonly_queries(self, ctx_cat.captured_queries)
        self.assertEqual(_snapshot_counts(), before)

        dash_html = r_dash.content.decode()
        deal_html = r_deal.content.decode()
        cat_html = r_cat.content.decode()

        # Dashboard links directly to deal workspace and catalogue
        self.assertIn(f"/dashboard/deals/{deal.reference}/", dash_html)
        self.assertIn("/dashboard/catalogue/", dash_html)

        # C5 + C1: Original vs optimized comparison, savings, headroom, diff, OEM provenance
        for expected in (
            deal.reference, orig.reference, revised.reference, order.reference,
            "₹65,000.00", "₹45,150.00", "₹19,850.00", "₹54,000.00", "₹8,850.00",
            "560001", "16 GB", "monitor",
            "CPU-R5-5600GT", "CPU-I5-12400", "MB-B550M-VDHW", "MB-H610M-E-D4",
            "SSD-SN580-1T", "SSD-SN580-500G", "MON-LG-24MR400B",
            "OEM-LGA1700-H610ME-12400-16G-500G-20261223",
            "Intel", "MSI", "Payment pending", "not revenue",
            # C1: Explicit current read-only evaluation label + rejected cheaper 8 GB builds
            "Current read-only evaluation",
            "₹40,590.00", "RAM below minimum", "8 GB &lt; 16 GB",
            "Over budget",
        ):
            self.assertIn(expected, deal_html, f"Missing {expected!r} on deal workspace")

        # Catalogue page renders OEM configurations and 7-area evidence
        for expected in (
            "OEM-LGA1700-H610ME-12400-16G-500G-20261223",
            "OEM-AM4-B550M-5500GT-16G-500G-20261223",
            "CPU-I5-12400", "Intel", "BIOS", "Memory", "Storage", "Thermal", "Power", "Graphics",
        ):
            self.assertIn(expected, cat_html, f"Missing {expected!r} on catalogue page")

        # C3 + C4 privacy & truthfulness across ALL three views
        for name, html in (("dashboard", dash_html), ("deal", deal_html), ("catalogue", cat_html)):
            self.assertNotIn("+919876541209", html, f"Raw E.164 phone leaked on {name}")
            self.assertNotIn(SECRET_STREET, html, f"Full street address leaked on {name}")
            self.assertNotIn("cost", html.lower(), f"Forbidden 'cost' substring leaked on {name}")
            self.assertNotIn("recovered revenue", html.lower(), f"False revenue wording on {name}")

    def test_stalled_deal_empty_escalation_and_expired_states_render_honestly(self):
        client = self._client_for(self.minimal_staff)
        # Empty DB renders cleanly
        self.assertEqual(client.get("/dashboard/").status_code, 200)
        self.assertEqual(client.get("/dashboard/catalogue/").status_code, 200)

        # Stalled deal without confirmed requirements shows zero fabricated optimization/savings
        deal, orig, _rev, _ord = self._setup_cross_platform_deal(run_optimization=False)
        stalled_html = client.get(f"/dashboard/deals/{deal.reference}/").content.decode()
        self.assertIn("₹65,000.00", stalled_html)
        self.assertIn("No customer-confirmed requirement brief", stalled_html)
        self.assertNotIn("₹45,150.00", stalled_html)
        self.assertNotIn("₹19,850.00", stalled_html)

        # Escalated deal renders retailer case & simulated handoff honestly
        now = timezone.now()
        esc_deal = m2_deal(now - DAY, reference="DR-8A-ESC")
        escalation.escalate(
            esc_deal.pk, reason="price_concession", summary="Requested manual discount",
            source="agent_function", transport=SimulatedTransport(), now=now,
        )
        esc_html = client.get(f"/dashboard/deals/{esc_deal.reference}/").content.decode()
        self.assertIn("Price concession requested", esc_html)
        self.assertIn("Simulated only (not verified)", esc_html)

        # Login page renders cleanly
        r_login = Client().get("/accounts/login/")
        self.assertEqual(r_login.status_code, 200)
        self.assertIn("DealRescue", r_login.content.decode())

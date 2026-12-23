"""Stage 8B.1 behavioral tests:
- Reusable minimalist application shell (persistent sidebar, responsive drawer toggle,
  translucent sticky utility header, skip-to-content link, accessible <dialog> foundation,
  Django messages region, refined login screen).
- Strict Stage 8B.1 boundaries: no fake search inputs, no dead links to unimplemented
  Stage 8B.2-8B.5 routes, zero low-contrast inline colors (#86efac / #fca5a5),
  zero DB writes/locks on GET, privacy & public URLConf isolation preserved.
"""
from django.contrib.auth.models import Permission, User
from django.db import connection
from django.test import Client, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from recovery.tests.helpers import DAY, m2_deal

MUTATING_OR_LOCKING_SQL = ("INSERT ", "UPDATE ", "DELETE ", "FOR UPDATE", "FOR SHARE", "LOCK TABLE")


class Stage8B1ShellAndAccessibilityTests(TestCase):
    def setUp(self):
        self.viewer = User.objects.create_user("viewer8b1", password="TEST-ONLY-pass-8b1", is_staff=True)
        self.viewer.user_permissions.add(Permission.objects.get(codename="view_deal"))
        self.admin = User.objects.create_superuser("ops8b1", "ops8b1@example.invalid", "TEST-ONLY-pass-8b2")

    def _client(self, user):
        c = Client()
        c.force_login(user)
        return c

    def test_application_shell_landmarks_drawer_skip_link_dialog_and_no_fake_controls(self):
        deal = m2_deal(timezone.now() - DAY, reference="DR-8B1-SHELL")
        client = self._client(self.viewer)

        for url in ("/dashboard/", f"/dashboard/deals/{deal.reference}/", "/dashboard/catalogue/"):
            with CaptureQueriesContext(connection) as qctx:
                resp = client.get(url)
            self.assertEqual(resp.status_code, 200)
            for q in qctx.captured_queries:
                sql = " ".join(q["sql"].upper().split())
                for bad in MUTATING_OR_LOCKING_SQL:
                    self.assertNotIn(bad, sql, f"{url} ran forbidden SQL ({bad}): {q['sql']}")

            html = resp.content.decode()
            # Skip-to-content & landmarks
            self.assertIn('href="#main-content"', html)
            self.assertIn('id="main-content"', html)
            self.assertIn('id="app-sidebar"', html)
            self.assertIn('aria-controls="app-sidebar"', html)
            self.assertIn('id="dr-confirm-dialog"', html)
            # Zero low-contrast inline colors caught by Impeccable baseline detector
            self.assertNotIn("#86efac", html.lower())
            self.assertNotIn("#fca5a5", html.lower())
            # Zero fake search inputs on non-search views or dead unimplemented Stage 8B.3+ nav links
            self.assertNotIn('type="search"', html)
            for future_route in (
                "/dashboard/orders/", "/dashboard/inventory/", "/dashboard/search/",
                "/dashboard/activity/", "/dashboard/settings/",
            ):
                self.assertNotIn(future_route, html, f"Unimplemented future route {future_route} leaked in {url}")
            # Privacy & baseline safety
            self.assertNotIn("cost", html.lower())
            self.assertNotIn(deal.customer.phone_e164, html)

    def test_sidebar_admin_group_is_permission_gated_and_login_screen_renders_cleanly(self):
        deal = m2_deal(timezone.now() - DAY, reference="DR-8B1-PERM")
        viewer_html = self._client(self.viewer).get("/dashboard/").content.decode()
        admin_html = self._client(self.admin).get("/dashboard/").content.decode()

        self.assertNotIn("/admin/recovery/recoverycontrol/", viewer_html)
        self.assertNotIn("/admin/recovery/qualificationrun/", viewer_html)
        self.assertIn("/admin/recovery/recoverycontrol/", admin_html)
        self.assertIn("/admin/recovery/qualificationrun/", admin_html)

        # Refined login screen accessible & has skip/landmark and form labels
        r_login = Client().get("/accounts/login/")
        self.assertEqual(r_login.status_code, 200)
        login_html = r_login.content.decode()
        self.assertIn("DealRescue", login_html)
        self.assertIn('for="id_username"', login_html)
        self.assertIn('for="id_password"', login_html)
        self.assertNotIn("cost", login_html.lower())

        # Public URLConf still returns 404 for all staff routes
        with override_settings(ROOT_URLCONF="config.urls_kipps_public"):
            c = self._client(self.admin)
            for blocked in ("/dashboard/", f"/dashboard/deals/{deal.reference}/", "/dashboard/catalogue/", "/accounts/login/"):
                self.assertEqual(c.get(blocked).status_code, 404)

    def test_stage8b1a_sculpted_glass_accessibility_disclosure_and_consolidated_chrome(self):
        """Stage 8B.1A behavioral checks:
        - Consolidated transport-mode banner appears consistently across all 3 authenticated
          screens (including Catalogue) while preserving individual record provenance.
        - Keyboard-scrollable .table-wrap regions expose tabindex="0" and role="region".
        - Hardware compatibility <details> accordions include explicit chevron affordances
          and avoid 3-level nested card boxing or inline style="..." leaks.
        - Motion & selective glass fallbacks (@supports, prefers-reduced-transparency,
          prefers-reduced-motion) and off-screen drawer inert management are present.
        """
        deal = m2_deal(timezone.now() - DAY, reference="DR-8B1A-UX")
        client = self._client(self.viewer)

        for url in ("/dashboard/", f"/dashboard/deals/{deal.reference}/", "/dashboard/catalogue/"):
            resp = client.get(url)
            self.assertEqual(resp.status_code, 200)
            html = resp.content.decode()
            # Unified transport-mode strip present on all 3 screens (including Catalogue)
            self.assertIn('data-transport-strip', html, f"Missing unified transport strip on {url}")
            # Selective glass & motion fallbacks + motion tokens
            self.assertIn("@supports not ((backdrop-filter:", html)
            self.assertIn("prefers-reduced-transparency: reduce", html)
            self.assertIn("prefers-reduced-motion: reduce", html)
            self.assertIn("--dur-overlay:", html)
            # Zero inline style attributes in templates
            self.assertNotIn('style="', html, f"Inline style attribute leaked in {url}")
            # Zero forbidden cost substring
            self.assertNotIn("cost", html.lower())

        dash_html = client.get("/dashboard/").content.decode()
        # Keyboard-scrollable table regions
        self.assertIn('class="table-wrap" tabindex="0" role="region"', dash_html)
        # Clickable KPI jump links on Overview
        self.assertIn('class="metric"', dash_html)
        self.assertIn('href="#pipeline"', dash_html)
        self.assertIn('href="#cases"', dash_html)
        # Internal milestone codes removed from retailer headings
        self.assertNotIn("Revised offers (M3)", dash_html)
        self.assertNotIn("Orders and stock reservations (M4)", dash_html)

        deal_html = client.get(f"/dashboard/deals/{deal.reference}/").content.decode()
        # Deep-page local navigation & connected stepper rail
        self.assertIn('href="#requirements"', deal_html)
        self.assertIn('href="#comparison"', deal_html)
        self.assertIn('class="stepper-rail"', deal_html)

        cat_html = client.get("/dashboard/catalogue/").content.decode()
        # Explicit rotating chevron SVG affordance on <details> accordions & deep-page anchors
        self.assertIn('class="evidence-chevron"', cat_html)
        self.assertIn('href="#verified-builds"', cat_html)
        self.assertIn('href="#stock-ledger"', cat_html)

"""M2: the retailer dashboard shows persisted data, labels simulation, and is
staff-only."""
from django.contrib.auth.models import Permission, User
from django.test import Client, TestCase
from django.utils import timezone

from recovery.models import Customer
from recovery.providers.simulated import SimulatedTransport
from recovery.services import dispatch, escalation
from recovery.tests.helpers import DAY, SECOND, m2_deal

M2_NOW = timezone.now()  # the dashboard evaluates eligibility at the real current time

URL = "/dashboard/"


class Dashboard(TestCase):
    def setUp(self):
        self.staff = User.objects.create_user("retailer", password="TEST-ONLY-pass-1", is_staff=True)
        self.staff.user_permissions.add(Permission.objects.get(codename="view_deal"))
        User.objects.create_user("plain", password="TEST-ONLY-pass-2")
        User.objects.create_user("staffnoperm", password="TEST-ONLY-pass-3", is_staff=True)

    def page(self, client=None, now=None):
        client = client or self.client
        if not client.session.get("_auth_user_id"):
            self.assertTrue(client.login(username="retailer", password="TEST-ONLY-pass-1"))
        r = client.get(URL)
        self.assertEqual(r.status_code, 200)
        return r.content.decode()

    def test_requires_login(self):
        r = self.client.get(URL)
        self.assertEqual(r.status_code, 302)
        self.assertIn("/accounts/login/", r["Location"])

    def test_non_staff_and_staff_without_permission_forbidden(self):
        for user, pw in (("plain", "TEST-ONLY-pass-2"), ("staffnoperm", "TEST-ONLY-pass-3")):
            c = Client()
            self.assertTrue(c.login(username=user, password=pw))
            with self.subTest(user=user):
                self.assertEqual(c.get(URL).status_code, 403)

    def test_shows_persisted_recovery_state_with_simulation_labels(self):
        sent = m2_deal(M2_NOW - DAY, reference="DR-DASH-SENT")
        waiting = m2_deal(M2_NOW - SECOND, reference="DR-DASH-WAIT")
        no_consent = m2_deal(M2_NOW - DAY, consent=False, reference="DR-DASH-NOCONSENT")
        dispatch.run_cycle(transport=SimulatedTransport(), now=M2_NOW)
        escalated = m2_deal(M2_NOW - DAY, reference="DR-DASH-ESC")
        escalation.escalate(escalated.pk, reason="price_concession", summary="TEST-ONLY wants lower price",
                            source="agent_function", transport=SimulatedTransport(), now=M2_NOW)
        html = self.page()
        for ref in ("DR-DASH-SENT", "DR-DASH-WAIT", "DR-DASH-NOCONSENT", "DR-DASH-ESC"):
            self.assertIn(ref, html)
        self.assertIn("SIMULATED", html)
        self.assertIn("Accepted by provider", html)
        self.assertIn("Simulated only (not verified)", html)
        self.assertIn("No consent", html)
        self.assertIn("Price concession requested", html)
        self.assertIn("recovery.authorized", html)
        # Personal and private data stay out of the page.
        self.assertNotIn(sent.customer.phone_e164, html)
        self.assertIn(sent.customer.masked_phone, html)
        self.assertNotIn("cost", html.lower())

    def test_counts_come_from_the_database_not_constants(self):
        m2_deal(M2_NOW - 2 * DAY)
        first = self.page()
        m2_deal(M2_NOW - 2 * DAY)
        m2_deal(M2_NOW - 2 * DAY)
        second = self.page()
        self.assertIn('data-metric="due">1<', first)
        self.assertIn('data-metric="due">3<', second)

    def test_state_survives_reload_in_a_new_session(self):
        deal = m2_deal(M2_NOW - DAY, reference="DR-DASH-PERSIST")
        dispatch.run_cycle(transport=SimulatedTransport(), now=M2_NOW)
        Customer.objects.filter(pk=deal.customer_id).update(display_name="TEST-ONLY renamed")
        fresh = Client()
        html = self.page(client=fresh)
        self.assertIn("DR-DASH-PERSIST", html)
        self.assertIn("Accepted by provider", html)

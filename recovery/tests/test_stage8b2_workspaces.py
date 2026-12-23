"""Stage 8B.2 behavioral tests:
- Compact Operations Overview (/dashboard/) with payment-pending metrics restricted
  to active confirmed orders and blocked deals separated from closed deals.
- Searchable, filterable, sortable Recovery Pipeline (/dashboard/pipeline/) with
  Synthetic / Non-synthetic origin labels and honest empty/no-results states.
- Retailer Action Inbox (/dashboard/inbox/) separating Open Interventions, Resolved
  Interventions, and strictly specific Administrative Fixture Records (never using
  a broad source='staff' fallback that could hide genuine staff interventions).
- Flagship Deal Workspace (/dashboard/deals/<reference>/) with next-action clarity,
  humanized brief provenance, progressive disclosure, and strict separation between
  persisted historical decisions and current read-only catalogue evaluations.
- Zero DB writes/locks on GET, privacy & permission boundaries, and public URL 404s.
"""
from datetime import timedelta

from django.contrib.auth.models import Permission, User
from django.db import connection
from django.test import Client, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from recovery.models import (
    Deal, DealStatus, EscalationReason, Order, Quote,
)
from recovery.services import escalation, orders, release
from recovery.tests.helpers import DAY, m2_deal
from recovery.tests.m34_support import Journey

MUTATING_OR_LOCKING_SQL = ("INSERT ", "UPDATE ", "DELETE ", "FOR UPDATE", "FOR SHARE", "LOCK TABLE")


def _assert_readonly(tc, queries, url):
    for q in queries:
        sql = " ".join(q["sql"].upper().split())
        for bad in MUTATING_OR_LOCKING_SQL:
            tc.assertNotIn(bad, sql, f"{url} executed forbidden SQL ({bad}): {q['sql']}")


class Stage8B2WorkspacesTests(TestCase):
    def setUp(self):
        self.viewer = User.objects.create_user("viewer8b2", password="TEST-ONLY-pass-8b2", is_staff=True)
        self.viewer.user_permissions.add(Permission.objects.get(codename="view_deal"))
        self.admin = User.objects.create_superuser("ops8b2", "ops8b2@example.invalid", "TEST-ONLY-pass-8b2a")
        self.plain = User.objects.create_user("plain8b2", password="TEST-ONLY-pass-8b2b")

    def _client(self, user):
        c = Client()
        c.force_login(user)
        return c

    def test_auth_public_isolation_and_readonly_sql_on_new_workspaces(self):
        deal = m2_deal(timezone.now() - DAY, reference="DR-8B2-AUTH")
        # Unauthenticated redirects to login
        for url in ("/dashboard/pipeline/", "/dashboard/inbox/"):
            resp = Client().get(url)
            self.assertEqual(resp.status_code, 302)
            self.assertIn("/accounts/login/", resp["Location"])
        # Plain authenticated user refused
        plain_c = self._client(self.plain)
        for url in ("/dashboard/pipeline/", "/dashboard/inbox/"):
            self.assertEqual(plain_c.get(url).status_code, 403)
        # Public Kipps URLConf returns 404
        with override_settings(ROOT_URLCONF="config.urls_kipps_public"):
            admin_c = self._client(self.admin)
            for url in ("/dashboard/pipeline/", "/dashboard/inbox/"):
                self.assertEqual(admin_c.get(url).status_code, 404)
        # Viewer gets 200 with zero writes/locks, zero 'cost', zero raw phone
        viewer_c = self._client(self.viewer)
        for url in (
            "/dashboard/",
            "/dashboard/pipeline/",
            "/dashboard/pipeline/?q=DR-8B2&stage=due&origin=all&sort=priority",
            "/dashboard/inbox/",
            "/dashboard/inbox/?tab=all&origin=all",
            f"/dashboard/deals/{deal.reference}/",
        ):
            with CaptureQueriesContext(connection) as qctx:
                resp = viewer_c.get(url)
            self.assertEqual(resp.status_code, 200)
            _assert_readonly(self, qctx.captured_queries, url)
            html = resp.content.decode()
            self.assertNotIn("cost", html.lower())
            self.assertNotIn(deal.customer.phone_e164, html)

    def test_overview_payment_pending_excludes_released_orders_and_separates_blocked_from_closed(self):
        now = timezone.now()
        # Confirmed order (active payment pending)
        j1 = Journey(phone="+919876541298", real_clock=True)
        q1 = j1.offer()
        ev1 = j1.accept(q1)
        _code, o1_data = orders.confirm_order(j1.deal.pk, offer_ref=q1.reference, customer_event_ref=ev1.reference)
        order1 = Order.objects.get(reference=o1_data["order_ref"])

        # Second order that is released by staff -> must NOT count toward active payment-pending KPI
        j2 = Journey(phone="+919876541299", real_clock=True)
        q2 = j2.offer()
        ev2 = j2.accept(q2)
        _code, o2_data = orders.confirm_order(j2.deal.pk, offer_ref=q2.reference, customer_event_ref=ev2.reference)
        order2 = Order.objects.get(reference=o2_data["order_ref"])
        release.release_reservation(order2.pk, actor="ops8b2", reason="Customer cancelled offline", now=now)

        # Blocked deal (ISSUED, no consent) vs Closed deal (DECLINED)
        blocked_deal = m2_deal(now - DAY, consent=False, reference="DR-8B2-BLOCKED", phone="+919876541201")
        closed_deal = m2_deal(now - DAY, reference="DR-8B2-CLOSED", phone="+919876541202")
        Deal.objects.filter(pk=closed_deal.pk).update(status=DealStatus.DECLINED, closed_at=now)

        resp = self._client(self.viewer).get("/dashboard/")
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode()

        # Payment-pending metric includes ONLY active confirmed order1, excluding released order2
        self.assertIn('data-metric="pending_orders">1<', html)
        self.assertIn(f"{order1.total_payable_paise / 100:,.2f}", html)
        self.assertNotIn(f"{(order1.total_payable_paise + order2.total_payable_paise) / 100:,.2f}", html)
        self.assertIn("not revenue", html)
        # Blocked stage is distinct from Closed stage
        self.assertIn('data-stage="blocked"', html)
        self.assertIn('data-stage="closed"', html)

        # Pipeline stage filters separate blocked vs closed accurately
        pipe_blocked = self._client(self.viewer).get("/dashboard/pipeline/?stage=blocked").content.decode()
        self.assertIn(blocked_deal.reference, pipe_blocked)
        self.assertNotIn(closed_deal.reference, pipe_blocked)

        pipe_closed = self._client(self.viewer).get("/dashboard/pipeline/?stage=closed").content.decode()
        self.assertIn(closed_deal.reference, pipe_closed)
        self.assertNotIn(blocked_deal.reference, pipe_closed)

    def test_pipeline_search_filters_origin_labels_sort_and_no_results(self):
        now = timezone.now()
        due_syn = m2_deal(now - DAY, reference="DR-PIPE-SYN", phone="+919876541211")
        due_nsyn = m2_deal(now - DAY, reference="DR-PIPE-NSYN", phone="+919876541212")
        Deal.objects.filter(pk=due_nsyn.pk).update(is_synthetic=False)
        waiting = m2_deal(now - timedelta(hours=1), reference="DR-PIPE-WAIT", phone="+919876541213")
        quote_nsyn = Quote.objects.get(deal=due_nsyn, kind=Quote.Kind.ORIGINAL)

        client = self._client(self.viewer)
        # Default view shows all + uses Synthetic / Non-synthetic labels (never "Production / Real")
        html = client.get("/dashboard/pipeline/").content.decode()
        self.assertIn('type="search"', html)
        self.assertIn("Non-synthetic", html)
        self.assertIn("Synthetic", html)
        self.assertNotIn("Production / Real", html)
        self.assertIn(due_syn.reference, html)
        self.assertIn(due_nsyn.reference, html)
        self.assertIn(waiting.reference, html)

        # Search by quotation reference
        q_html = client.get(f"/dashboard/pipeline/?q={quote_nsyn.reference}").content.decode()
        self.assertIn(due_nsyn.reference, q_html)
        self.assertNotIn(due_syn.reference, q_html)

        # Search by raw phone number must NOT match or leak PII
        phone_html = client.get(f"/dashboard/pipeline/?q={due_nsyn.customer.phone_e164}").content.decode()
        self.assertNotIn(due_nsyn.reference, phone_html)
        self.assertIn("Reset filters", phone_html)

        # Origin filter: non_synthetic vs synthetic
        nsyn_html = client.get("/dashboard/pipeline/?origin=non_synthetic").content.decode()
        self.assertIn(due_nsyn.reference, nsyn_html)
        self.assertNotIn(due_syn.reference, nsyn_html)

        syn_html = client.get("/dashboard/pipeline/?origin=synthetic").content.decode()
        self.assertIn(due_syn.reference, syn_html)
        self.assertNotIn(due_nsyn.reference, syn_html)

        # Stage filter: waiting
        wait_html = client.get("/dashboard/pipeline/?stage=waiting").content.decode()
        self.assertIn(waiting.reference, wait_html)
        self.assertNotIn(due_syn.reference, wait_html)

    def test_inbox_strictly_separates_fixture_retirement_without_hiding_staff_interventions(self):
        now = timezone.now()
        # 1. Open customer intervention
        d_open = m2_deal(now - DAY, reference="DR-INB-OPEN", phone="+919876541221")
        open_case, _ = escalation.escalate(
            d_open.pk, reason=EscalationReason.PRICE_CONCESSION,
            summary="Customer asked for Rs 3,000 extra discount", source="agent_function",
            is_simulated=True, now=now,
        )
        # 2. Genuine staff-originated resolved intervention with reason="other" -> MUST STAY in Resolved, NEVER hidden in Admin Fixture tab!
        d_staff = m2_deal(now - DAY, reference="DR-INB-STAFF", phone="+919876541222")
        staff_case, _ = escalation.escalate(
            d_staff.pk, reason=EscalationReason.OTHER,
            summary="Staff intervened after customer called store about delivery window",
            source="staff", request_handoff=False, is_simulated=False, now=now,
        )
        escalation.resolve_case(staff_case.pk, actor="ops8b2", now=now)

        # 3. Specific administrative fixture retirement record (exact prepare_live_deal pattern)
        d_fix = m2_deal(now - DAY, reference="DR-INB-FIX", phone="+919876541223")
        Deal.objects.filter(pk=d_fix.pk).update(is_synthetic=False)
        fix_case, _ = escalation.escalate(
            d_fix.pk, reason=EscalationReason.OTHER,
            summary="Retired defective un-dispatched Stage 7.6 fixture (DR-INB-FIX: QuoteLine SKU/price zip mismatch); historical quote preserved unchanged and replaced by DR-LIVE-002.",
            source="staff", request_handoff=False, is_simulated=False, now=now,
        )
        escalation.resolve_case(fix_case.pk, actor="ops8b2", now=now)

        client = self._client(self.viewer)
        # Open tab: shows only open_case
        open_html = client.get("/dashboard/inbox/?tab=open").content.decode()
        self.assertIn(open_case.reference, open_html)
        self.assertNotIn(staff_case.reference, open_html)
        self.assertNotIn(fix_case.reference, open_html)
        # Permission-gated admin edit button hidden for view-only staff
        self.assertNotIn(f"/admin/recovery/escalationcase/{open_case.pk}/change/", open_html)

        # Admin user sees direct Admin object link
        admin_open_html = self._client(self.admin).get("/dashboard/inbox/?tab=open").content.decode()
        self.assertIn(f"/admin/recovery/escalationcase/{open_case.pk}/change/", admin_open_html)

        # Resolved tab: shows genuine staff_case, excludes administrative fixture retirement fix_case
        res_html = client.get("/dashboard/inbox/?tab=resolved").content.decode()
        self.assertIn(staff_case.reference, res_html)
        self.assertNotIn(fix_case.reference, res_html)
        self.assertNotIn(open_case.reference, res_html)

        # Administrative fixture records tab: shows ONLY fix_case, never staff_case or open_case
        adm_html = client.get("/dashboard/inbox/?tab=admin").content.decode()
        self.assertIn(fix_case.reference, adm_html)
        self.assertNotIn(staff_case.reference, adm_html)
        self.assertNotIn(open_case.reference, adm_html)

    def test_deal_workspace_humanizes_brief_source_and_shows_next_action(self):
        j = Journey(phone="+919876541231", real_clock=True)
        j.offer()
        html = self._client(self.viewer).get(f"/dashboard/deals/{j.deal.reference}/").content.decode()
        # Next operational action callout present
        self.assertIn('data-next-action', html)
        # Humanized brief source (not raw "Source: agent_hint")
        self.assertNotIn('Source: <span class="mono">agent_hint</span>', html)
        self.assertIn("WhatsApp agent proposal", html)
        # Breadcrumb links through Recovery Pipeline
        self.assertIn("/dashboard/pipeline/", html)

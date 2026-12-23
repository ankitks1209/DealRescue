"""M2: Django Admin exposes recovery state read-only; retailer actions go
through the guarded services (no direct edits of deal/attempt/case state)."""
from django.contrib.auth.models import Permission, User
from django.db import transaction
from django.test import TestCase

from recovery.models import (BusinessEvent, ConsentRecord, Customer, Deal, DealStatus, EscalationCase,
                             RecoveryAttempt)
from recovery.providers.simulated import SimulatedTransport
from recovery.services import dispatch, escalation
from recovery.tests.helpers import DAY, M2_NOW, m2_deal


class AdminPaths(TestCase):
    def setUp(self):
        User.objects.create_superuser("admin", password="TEST-ONLY-admin-pass")
        self.assertTrue(self.client.login(username="admin", password="TEST-ONLY-admin-pass"))
        self.deal = m2_deal(M2_NOW - DAY)
        dispatch.run_cycle(transport=SimulatedTransport(), now=M2_NOW)

    def test_changelists_render(self):
        for model in ("customer", "deal", "recoveryattempt", "escalationcase", "businessevent", "product"):
            with self.subTest(model=model):
                self.assertEqual(self.client.get("/admin/recovery/%s/" % model).status_code, 200)

    def test_attempts_and_events_are_read_only(self):
        attempt = RecoveryAttempt.objects.get(deal=self.deal)
        r = self.client.post("/admin/recovery/recoveryattempt/%d/change/" % attempt.pk, {"state": "authorized"})
        self.assertIn(r.status_code, (403, 200))
        attempt.refresh_from_db()
        self.assertEqual(attempt.state, "provider_accepted")
        self.assertEqual(self.client.get("/admin/recovery/recoveryattempt/add/").status_code, 403)
        self.assertEqual(self.client.get("/admin/recovery/businessevent/add/").status_code, 403)

    def test_deal_status_cannot_be_edited_directly(self):
        r = self.client.post("/admin/recovery/deal/%d/change/" % self.deal.pk,
                             {"status": "issued", "reference": self.deal.reference})
        self.deal.refresh_from_db()
        self.assertEqual(self.deal.status, DealStatus.RECOVERY_ACTIVE)
        self.assertIn(r.status_code, (200, 302, 403))

    def test_opt_out_action_uses_service(self):
        # Corrected request (contract consistency closure, 2026-12-20): the
        # action now requires the decision identity the customer list
        # renders (a POST without one is refused); it is taken from the page.
        import re

        page = self.client.get("/admin/recovery/customer/").content.decode()
        decision_id = re.search(r'name="decision_id" value="([0-9a-f]{32})"', page).group(1)
        r = self.client.post("/admin/recovery/customer/", {
            "action": "record_staff_opt_out", "_selected_action": [self.deal.customer_id],
            "decision_id": decision_id})
        self.assertEqual(r.status_code, 302)
        self.assertIsNotNone(Customer.objects.get(pk=self.deal.customer_id).opted_out_at)
        self.assertEqual(Deal.objects.get(pk=self.deal.pk).status, DealStatus.OPTED_OUT)

    def test_resolve_case_action(self):
        case, _ = escalation.escalate(self.deal.pk, reason="complaint", source="staff",
                                      transport=SimulatedTransport(), now=M2_NOW)
        r = self.client.post("/admin/recovery/escalationcase/", {
            "action": "mark_resolved", "_selected_action": [case.pk]})
        self.assertEqual(r.status_code, 302)
        case.refresh_from_db()
        self.assertEqual(case.status, "resolved")
        self.assertIsNotNone(case.resolved_at)
        self.assertEqual(EscalationCase.objects.filter(deal=self.deal, status="open").count(), 0)


class ActionPermissions(TestCase):
    """M2-F1: the three retailer actions need the model's change permission."""

    ACTIONS = (("customer", "record_staff_opt_out"), ("deal", "record_retailer_contact"),
               ("escalationcase", "mark_resolved"))

    def setUp(self):
        self.deal = m2_deal(M2_NOW - DAY)
        dispatch.run_cycle(transport=SimulatedTransport(), now=M2_NOW)
        self.case, _ = escalation.escalate(self.deal.pk, reason="complaint", source="staff",
                                           transport=SimulatedTransport(), now=M2_NOW)
        self.deal.refresh_from_db()
        self.activity = self.deal.last_activity_at

    def staff(self, name, codenames):
        user = User.objects.create_user(name, password="TEST-ONLY-staff-pass", is_staff=True)
        user.user_permissions.set(Permission.objects.filter(content_type__app_label="recovery", codename__in=codenames))
        self.assertTrue(self.client.login(username=name, password="TEST-ONLY-staff-pass"))

    def post(self, model, action):
        ids = {"customer": self.deal.customer_id, "deal": self.deal.pk, "escalationcase": self.case.pk}[model]
        data = {"action": action, "_selected_action": [ids]}
        if model == "customer":
            # Corrected request (contract consistency closure, 2026-12-20): the
            # opt-out action requires a decision identity. Use the one the
            # page renders; a user without the action gets no form, so send a
            # well-formed identity and the permission check alone refuses.
            import re
            import uuid

            found = re.search(r'name="decision_id" value="([0-9a-f]{32})"',
                              self.client.get("/admin/recovery/customer/").content.decode())
            data["decision_id"] = found.group(1) if found else uuid.uuid4().hex
        return self.client.post("/admin/recovery/%s/" % model, data)

    # Each action has its own protected state; checks never depend on another
    # action's outcome (final-acceptance P2-A: the earlier combined check let
    # the first unauthorized mutation fail every later assertion).
    def opt_out_untouched(self):
        self.assertIsNone(Customer.objects.get(pk=self.deal.customer_id).opted_out_at)
        self.assertFalse(ConsentRecord.objects.filter(customer_id=self.deal.customer_id, kind="opt_out").exists())
        self.assertEqual(Deal.objects.get(pk=self.deal.pk).status, DealStatus.ESCALATED)

    def contact_untouched(self):
        self.assertEqual(Deal.objects.get(pk=self.deal.pk).last_activity_at, self.activity)
        self.assertFalse(BusinessEvent.objects.filter(deal=self.deal, kind="deal.activity").exists())

    def case_untouched(self):
        case = EscalationCase.objects.get(pk=self.case.pk)
        self.assertEqual((case.status, case.resolved_at), ("open", None))
        self.assertFalse(BusinessEvent.objects.filter(deal=self.deal, kind="escalation.resolved").exists())

    def assert_untouched(self):
        self.opt_out_untouched()
        self.contact_untouched()
        self.case_untouched()

    PROTECTED = {"record_staff_opt_out": "opt_out_untouched", "record_retailer_contact": "contact_untouched",
                 "mark_resolved": "case_untouched"}

    def test_view_only_staff_cannot_run_actions(self):
        self.staff("viewer", ["view_customer", "view_deal", "view_escalationcase"])
        for model, action in self.ACTIONS:
            with self.subTest(action=action):
                # Savepoint per action: each one starts from the same state.
                sid = transaction.savepoint()
                try:
                    self.post(model, action)
                    getattr(self, self.PROTECTED[action])()
                finally:
                    transaction.savepoint_rollback(sid)

    def test_view_only_staff_cannot_record_opt_out(self):
        self.staff("viewer", ["view_customer", "view_deal", "view_escalationcase"])
        self.post("customer", "record_staff_opt_out")
        self.assert_untouched()

    def test_view_only_staff_cannot_record_retailer_contact(self):
        self.staff("viewer", ["view_customer", "view_deal", "view_escalationcase"])
        self.post("deal", "record_retailer_contact")
        self.assert_untouched()

    def test_view_only_staff_cannot_resolve_case(self):
        self.staff("viewer", ["view_customer", "view_deal", "view_escalationcase"])
        self.post("escalationcase", "mark_resolved")
        self.assert_untouched()

    def test_staff_with_change_permission_still_succeeds(self):
        self.staff("changer", ["view_customer", "change_customer", "view_deal", "change_deal",
                               "view_escalationcase", "change_escalationcase"])
        for model, action in self.ACTIONS:
            self.assertEqual(self.post(model, action).status_code, 302, action)
        self.assertIsNotNone(Customer.objects.get(pk=self.deal.customer_id).opted_out_at)
        self.assertGreater(Deal.objects.get(pk=self.deal.pk).last_activity_at, self.activity)
        self.assertEqual(EscalationCase.objects.get(pk=self.case.pk).status, "resolved")


class DemoHarnessSafety(TestCase):
    def test_demo_command_refuses_outside_demo_and_writes_nothing(self):
        from django.core.management import CommandError, call_command

        m2_deal(M2_NOW - DAY)
        before = (Deal.objects.count(), Customer.objects.count())
        for args in (["--reset"], ["--setup"], ["--status"]):
            with self.subTest(args=args), self.assertRaises(CommandError):
                call_command("demo_m2", *args)
        self.assertEqual((Deal.objects.count(), Customer.objects.count()), before)

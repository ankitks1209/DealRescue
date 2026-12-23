"""M2 final consent lifecycle closure (EGM findings A-D).

A  legacy STOP evidence is resolved durably by verified renewal and is
   reconciled even when the customer has no eligible dispatch candidate;
B  renewal evidence has a stable identity: exact retries are read-only,
   conflicting reuse and stale evidence are refused, duplicates have one
   effect, and old renewal evidence never clears a newer STOP;
C  the Admin display-name edit cannot overwrite consent state;
D  simulator messages get collision-resistant references, so concurrent
   messages cannot lose a STOP.

``renew`` adapts to the renewal service's signature: before the correction
it accepted only an evidence reference, so the RED run calls it that way.
"""
import inspect
import io
import json
import threading
from contextlib import ExitStack
from unittest import mock

from django.conf import settings
from django.contrib.auth.models import Permission, User
from django.core.management import CommandError, call_command
from django.db import transaction
from django.test import Client, TestCase, TransactionTestCase, override_settings

from recovery.admin import CustomerAdmin
from recovery.models import (
    BusinessEvent, ConsentRecord, Customer, Deal, DealStatus, RecoveryAttempt, SimulatedConversation,
    SimulatedInboundMessage,
)
from recovery.providers.simulated import SimulatedTransport
from recovery.services import _hooks, dispatch, stop_intent
from recovery.tests.helpers import DAY, M2_NOW, m2_deal
from recovery.tests.test_m2_concurrency import Gate, Runner, wait_for_lock_waiter

SIM = "TEST-ONLY-simulator-secret-0123456789"


class RenewalRefusedInTest(Exception):
    pass


def latest_consent_id(customer_id):
    record = ConsentRecord.objects.filter(customer_id=customer_id).order_by("-id").first()
    return record.pk if record else 0


def renew(customer_id, key, *, evidence_ref=None, expected=None, now=None):
    """One staff renewal backed by evidence ``key`` (seen while the latest
    consent record was ``expected``)."""
    evidence_ref = evidence_ref or "TEST-ONLY renewal form %s" % key
    now = now or M2_NOW + DAY
    params = inspect.signature(dispatch.record_consent_renewal).parameters
    kwargs = dict(source="staff", evidence_ref=evidence_ref, actor="staff-a", now=now)
    if "evidence_key" in params:
        kwargs.update(evidence_key=key,
                      expected_consent_record_id=latest_consent_id(customer_id) if expected is None else expected)
    try:
        return dispatch.record_consent_renewal(customer_id, **kwargs)
    except getattr(dispatch, "RenewalRefused", RenewalRefusedInTest) as exc:
        raise RenewalRefusedInTest(str(exc))


class Base:
    def setUp(self):
        self.deal = m2_deal(M2_NOW - DAY)
        dispatch.run_cycle(transport=SimulatedTransport(), now=M2_NOW)
        self.conv = SimulatedConversation.objects.get(deal=self.deal)
        self.cid = self.deal.customer_id

    def customer(self):
        return Customer.objects.get(pk=self.cid)

    def consent_counts(self):
        return (ConsentRecord.objects.filter(customer_id=self.cid, kind="opt_in").count(),
                ConsentRecord.objects.filter(customer_id=self.cid, kind="opt_out").count(),
                BusinessEvent.objects.filter(customer_id=self.cid, kind="consent.opt_in").count(),
                BusinessEvent.objects.filter(customer_id=self.cid, kind="consent.opt_out").count())

    def legacy_stop(self, ref, text="STOP"):
        # A row from before intake recorded consent_basis (NULL).
        return SimulatedInboundMessage.objects.create(reference=ref, conversation=self.conv, author="customer",
                                                      text=text, received_at=M2_NOW)

    def api(self, kind, ref):
        return Client().post("/api/v1/kipps/close_recovery", data=json.dumps({"kind": kind, "customer_event_ref": ref}),
                             content_type="application/json", HTTP_AUTHORIZATION="Bearer %s" % SIM,
                             HTTP_X_DEALRESCUE_SIMULATED_CONVERSATION=self.conv.reference)


@override_settings(INTEGRATION_SIMULATOR_SECRET=SIM)
class LegacyStopResolution(Base, TestCase):
    def test_legacy_stop_without_opt_out_history_is_superseded_by_renewal(self):  # scenario 1
        legacy = self.legacy_stop("LC-LEG-1")
        renew(self.cid, "R-1")
        self.assertEqual(self.api("opt_out", legacy.reference).status_code, 409)
        dispatch.run_cycle(transport=SimulatedTransport(), now=M2_NOW + 2 * DAY)
        self.assertIsNone(self.customer().opted_out_at, "older STOP evidence overrode the newer renewal")
        legacy.refresh_from_db()
        self.assertEqual(legacy.consumed_action, "superseded")
        self.assertIsNotNone(legacy.resolved_by_consent)

    def test_uncertain_legacy_stop_is_resolved_by_renewal_after_review(self):  # scenario 2
        dispatch.record_opt_out(self.cid, source="staff", evidence_ref="TEST-ONLY", now=M2_NOW)
        renew(self.cid, "R-1")
        legacy = self.legacy_stop("LC-LEG-2")
        other = m2_deal(M2_NOW + DAY, phone=self.customer().phone_e164)
        self.assertEqual(dispatch.eligibility(other, M2_NOW + 3 * DAY)[1], "stop_pending_review")
        renew(self.cid, "R-2")  # retailer reviewed the held STOP and recorded fresh renewal evidence
        legacy.refresh_from_db()
        self.assertEqual(legacy.consumed_action, "review_resolved")
        self.assertEqual(dispatch.eligibility(Deal.objects.get(pk=other.pk), M2_NOW + 3 * DAY)[1], "eligible")
        dispatch.run_cycle(transport=SimulatedTransport(), now=M2_NOW + 3 * DAY)
        self.assertIsNone(self.customer().opted_out_at)
        self.assertTrue(RecoveryAttempt.objects.filter(deal=other).exists())
        self.assertEqual(BusinessEvent.objects.filter(kind="consent.stop_resolved",
                                                      detail__disposition="review_resolved").count(), 1)

    def test_pending_legacy_stop_without_an_eligible_dispatch_candidate(self):  # scenario 8
        # The only deal is already in recovery: no claim candidate exists.
        self.assertEqual(Deal.objects.get(pk=self.deal.pk).status, DealStatus.RECOVERY_ACTIVE)
        self.legacy_stop("LC-LEG-3")
        dispatch.run_cycle(transport=SimulatedTransport(), now=M2_NOW + DAY)
        self.assertIsNotNone(self.customer().opted_out_at, "legacy STOP waited for an eligible candidate")
        self.assertEqual(Deal.objects.get(pk=self.deal.pk).status, DealStatus.OPTED_OUT)


class RenewalAuthority(Base, TestCase):
    def setUp(self):
        super().setUp()
        dispatch.record_opt_out(self.cid, source="staff", evidence_ref="TEST-ONLY", now=M2_NOW)

    def test_replayed_renewal_cannot_clear_a_newer_stop(self):  # scenario 3
        r1_expected = latest_consent_id(self.cid)
        renew(self.cid, "R-1", expected=r1_expected)
        self.assertIsNone(self.customer().opted_out_at)
        stop_intent.receive_inbound(self.conv, reference="LC-S1", author="customer", text="STOP",
                                    now=M2_NOW + 2 * DAY)
        self.assertIsNotNone(self.customer().opted_out_at)
        before = self.consent_counts()
        try:
            renew(self.cid, "R-1", expected=r1_expected)  # exact retry of R1, as originally submitted
        except RenewalRefusedInTest:
            pass
        self.assertIsNotNone(self.customer().opted_out_at, "historical renewal evidence cleared a newer STOP")
        self.assertEqual(self.consent_counts(), before)

    def test_exact_retry_is_read_only(self):
        expected_first = latest_consent_id(self.cid)  # the opt-out record R-1 is obtained under
        renew(self.cid, "R-1", expected=expected_first)
        before = self.consent_counts()
        renew(self.cid, "R-1", expected=expected_first)
        self.assertEqual(self.consent_counts(), before)

    def test_conflicting_reuse_and_stale_evidence_are_refused(self):
        renew(self.cid, "R-1")
        stale = latest_consent_id(self.cid)  # R-1's own record: older than the opt-out below
        dispatch.record_opt_out(self.cid, source="staff", evidence_ref="TEST-ONLY again", now=M2_NOW + 2 * DAY)
        before = self.consent_counts()
        for name, call in {
            "same key, other evidence": lambda: renew(self.cid, "R-1", evidence_ref="TEST-ONLY a different form"),
            "fresh key, stale state": lambda: renew(self.cid, "R-2", expected=stale),
            "no key": lambda: dispatch.record_consent_renewal(self.cid, source="staff", evidence_ref="TEST-ONLY",
                                                             now=M2_NOW + 3 * DAY),
        }.items():
            with self.subTest(case=name):
                with self.assertRaises((RenewalRefusedInTest, TypeError, ValueError)), transaction.atomic():
                    call()
                self.assertIsNotNone(self.customer().opted_out_at)
                self.assertEqual(self.consent_counts(), before)
        renew(self.cid, "R-2")  # fresh evidence for the current state: accepted
        self.assertIsNone(self.customer().opted_out_at)


class RenewalConcurrency(Base, TransactionTestCase):
    def setUp(self):
        super().setUp()
        dispatch.record_opt_out(self.cid, source="staff", evidence_ref="TEST-ONLY", now=M2_NOW)

    def test_concurrent_duplicate_renewal_has_one_effect(self):  # scenario 4
        expected = latest_consent_id(self.cid)
        before = self.consent_counts()
        gate, run = Gate("one"), Runner()
        with _hooks.installed(**{"renewal.customer_locked": gate}):
            run.start("one", lambda: renew(self.cid, "R-DUP", expected=expected))
            self.assertTrue(gate.reached.wait(10))
            run.start("two", lambda: renew(self.cid, "R-DUP", expected=expected))
            wait_for_lock_waiter()
            gate.release.set()
            run.join()
        self.assertNotEqual(run.pids["one"], run.pids["two"])
        self.assertEqual(run.errors, {}, run.errors)
        self.assertIsNone(self.customer().opted_out_at)
        after = self.consent_counts()
        self.assertEqual(after[0] - before[0], 1, "duplicate renewal evidence produced two consent records")
        self.assertEqual(after[2] - before[2], 1, "duplicate renewal evidence produced two audit events")


@override_settings(INTEGRATION_SIMULATOR_SECRET=SIM)
class AdminDisplayNameRaces(Base, TransactionTestCase):
    """The Admin change form loads the customer, then saves. A consent change
    committed in between must survive."""

    def setUp(self):
        super().setUp()
        user = User.objects.create_user("lc-staff", password="TEST-ONLY-staff-pass", is_staff=True)
        user.user_permissions.set(Permission.objects.filter(
            content_type__app_label="recovery", codename__in=["view_customer", "change_customer"]))

    def edit_while(self, during):
        gate = Gate("admin")
        real = CustomerAdmin.save_model
        errors = {}

        def held_save_model(admin_self, request, obj, form, change):
            gate("admin.loaded")  # obj was read before the concurrent change
            return real(admin_self, request, obj, form, change)

        def admin_edit():
            try:
                client = Client()
                assert client.login(username="lc-staff", password="TEST-ONLY-staff-pass")
                r = client.post("/admin/recovery/customer/%d/change/" % self.cid,
                                {"display_name": "Renamed by staff", "_save": "Save"})
                errors["status"] = r.status_code
            except BaseException as exc:  # noqa: BLE001
                errors["admin"] = exc
            finally:
                from django.db import connections
                connections.close_all()

        with mock.patch.object(CustomerAdmin, "save_model", held_save_model):
            t = threading.Thread(target=admin_edit, name="admin")
            t.start()
            self.assertTrue(gate.reached.wait(10), "admin edit never reached save_model")
            run = Runner()
            run.start("concurrent", during)
            run.join()
            self.assertEqual(run.errors, {}, run.errors)
            gate.release.set()
            t.join(30)
        self.assertNotIn("admin", errors, errors)
        self.assertEqual(errors.get("status"), 302, errors)
        self.assertEqual(self.customer().display_name, "Renamed by staff")

    def test_admin_edit_racing_stop_intake(self):  # scenario 5
        self.edit_while(lambda: stop_intent.receive_inbound(self.conv, reference="LC-ADM-S", author="customer",
                                                            text="STOP", now=M2_NOW + DAY))
        self.assertIsNotNone(self.customer().opted_out_at, "the Admin edit overwrote a genuine STOP")
        self.assertEqual(Deal.objects.get(pk=self.deal.pk).status, DealStatus.OPTED_OUT)

    def test_admin_edit_racing_consent_renewal(self):  # scenario 6
        dispatch.record_opt_out(self.cid, source="staff", evidence_ref="TEST-ONLY", now=M2_NOW)
        self.edit_while(lambda: renew(self.cid, "R-ADM"))
        self.assertIsNone(self.customer().opted_out_at, "the Admin edit overwrote a verified renewal")

    def test_admin_edit_committed_before_stop(self):
        client = Client()
        self.assertTrue(client.login(username="lc-staff", password="TEST-ONLY-staff-pass"))
        r = client.post("/admin/recovery/customer/%d/change/" % self.cid, {"display_name": "First", "_save": "Save"})
        self.assertEqual(r.status_code, 302)
        stop_intent.receive_inbound(self.conv, reference="LC-ADM-S2", author="customer", text="STOP",
                                    now=M2_NOW + DAY)
        self.assertEqual((self.customer().display_name, self.customer().opted_out_at is not None), ("First", True))


class SimulatorReferences(Base, TransactionTestCase):
    def say(self, text, out):
        with ExitStack() as stack:
            stack.enter_context(mock.patch.object(settings, "DEALRESCUE_ENV", "demo"))
            stack.enter_context(mock.patch(
                "recovery.management.commands.demo_m2.db_guard.check_connection", return_value={"purpose": "demo"}))
            call_command("demo_m2", customer_says=(self.deal.reference, text), stdout=out)

    def test_concurrent_distinct_messages_cannot_lose_a_stop(self):  # scenario 7
        outs = {"first": io.StringIO(), "stop": io.StringIO()}
        gate, run = Gate("first"), Runner()
        with ExitStack() as stack:
            stack.enter_context(mock.patch.object(settings, "DEALRESCUE_ENV", "demo"))
            stack.enter_context(mock.patch(
                "recovery.management.commands.demo_m2.db_guard.check_connection", return_value={"purpose": "demo"}))
            stack.enter_context(_hooks.installed(**{"intake.customer_locked": gate}))
            run.start("first", lambda: call_command("demo_m2", customer_says=(self.deal.reference, "Is the price fixed"),
                                                    stdout=outs["first"]))
            self.assertTrue(gate.reached.wait(10))
            run.start("stop", lambda: call_command("demo_m2", customer_says=(self.deal.reference, "STOP"),
                                                   stdout=outs["stop"]))
            wait_for_lock_waiter()
            gate.release.set()
            run.join()
        self.assertNotEqual(run.pids["first"], run.pids["stop"])
        self.assertEqual(run.errors, {}, {k: repr(v) for k, v in run.errors.items()})
        refs = [json.loads(o.getvalue().strip().splitlines()[-1])["simulated_inbound"] for o in outs.values()]
        self.assertEqual(len(set(refs)), 2)
        self.assertEqual(SimulatedInboundMessage.objects.filter(conversation=self.conv).count(), 2)
        self.assertIsNotNone(self.customer().opted_out_at, "a concurrent message caused the STOP to be lost")

    def test_explicit_message_id_keeps_replay_detection(self):
        out = io.StringIO()
        with ExitStack() as stack:
            stack.enter_context(mock.patch.object(settings, "DEALRESCUE_ENV", "demo"))
            stack.enter_context(mock.patch(
                "recovery.management.commands.demo_m2.db_guard.check_connection", return_value={"purpose": "demo"}))
            for _ in range(2):
                call_command("demo_m2", customer_says=(self.deal.reference, "STOP"), message_id="LC-MSG-1", stdout=out)
            with self.assertRaises(CommandError):
                call_command("demo_m2", customer_says=(self.deal.reference, "hello"), message_id="LC-MSG-1",
                             stdout=out)
        self.assertEqual(SimulatedInboundMessage.objects.filter(reference="LC-MSG-1").count(), 1)
        self.assertEqual(ConsentRecord.objects.filter(customer_id=self.cid, kind="opt_out").count(), 1)


@override_settings(INTEGRATION_SIMULATOR_SECRET=SIM)
class CompleteLifecycle(TransactionTestCase):
    """registration -> consent -> intake -> STOP -> suppression -> dispatch
    prevention -> verified renewal -> historical replay -> new genuine STOP."""

    def test_end_to_end(self):
        from recovery.services.deals import register_customer

        customer = register_customer("+919811100001", display_name="TEST-ONLY lifecycle",
                                     opt_in_evidence="TEST-ONLY consent", now=M2_NOW - 2 * DAY)
        deal = m2_deal(M2_NOW - DAY, phone=customer.phone_e164)
        dispatch.run_cycle(transport=SimulatedTransport(), now=M2_NOW)
        conv = SimulatedConversation.objects.get(deal=deal)
        stop1 = stop_intent.receive_inbound(conv, reference="LC-E2E-S1", author="customer", text="Stop", now=M2_NOW)
        self.assertIsNotNone(Customer.objects.get(pk=customer.pk).opted_out_at)
        later = m2_deal(M2_NOW, phone=customer.phone_e164)
        dispatch.run_cycle(transport=SimulatedTransport(), now=M2_NOW + 2 * DAY)
        self.assertFalse(RecoveryAttempt.objects.filter(deal=later).exists(), "outreach after STOP")
        expected = latest_consent_id(customer.pk)
        renew(customer.pk, "R-E2E-1", expected=expected, now=M2_NOW + 2 * DAY)
        self.assertIsNone(Customer.objects.get(pk=customer.pk).opted_out_at)
        # Historical replays: the consumed STOP and the used renewal change nothing.
        before = (ConsentRecord.objects.filter(customer=customer).count(),
                  BusinessEvent.objects.filter(customer=customer).count())
        self.api = Base.api.__get__(self)
        self.conv = conv
        self.assertEqual(self.api("opt_out", stop1.reference).status_code, 200)
        renew(customer.pk, "R-E2E-1", expected=expected, now=M2_NOW + 2 * DAY)
        self.assertIsNone(Customer.objects.get(pk=customer.pk).opted_out_at)
        self.assertEqual((ConsentRecord.objects.filter(customer=customer).count(),
                          BusinessEvent.objects.filter(customer=customer).count()), before)
        dispatch.run_cycle(transport=SimulatedTransport(), now=M2_NOW + 2 * DAY + DAY // 2)
        self.assertTrue(RecoveryAttempt.objects.filter(deal=later).exists(), "renewed customer not reachable")
        stop_intent.receive_inbound(conv, reference="LC-E2E-S2", author="customer", text="Unsubscribe",
                                    now=M2_NOW + 3 * DAY)
        self.assertIsNotNone(Customer.objects.get(pk=customer.pk).opted_out_at)
        self.assertEqual(ConsentRecord.objects.filter(customer=customer, kind="opt_out").count(), 2)


class Migration0019Reverse(Base, TransactionTestCase):
    """Disposable database only: reversing 0019 is refused while resolved STOP
    rows or keyed renewals exist, and works once they are gone."""

    def test_reverse_refused_while_dispositions_or_renewal_identities_exist(self):
        from django.db import connection

        from recovery.db_guard import DISPOSABLE_TEST_DB_NAME
        from recovery.tests.test_migration_reversal import columns, leaf, migrate_to

        self.assertEqual(connection.settings_dict["NAME"], DISPOSABLE_TEST_DB_NAME)
        head = leaf()[1]
        self.legacy_stop("LC-MIG-1")
        renew(self.cid, "R-MIG-1")
        self.assertEqual(SimulatedInboundMessage.objects.get(reference="LC-MIG-1").consumed_action, "superseded")
        try:
            with self.assertRaisesRegex(RuntimeError, "0019 reverse: 1 resolved STOP row"):
                migrate_to("0018_inbound_consent_basis")
            self.assertIn("evidence_key", columns("recovery_consentrecord"))
            SimulatedInboundMessage.objects.filter(reference="LC-MIG-1").delete()
            ConsentRecord.objects.exclude(evidence_key="").delete()
            migrate_to("0018_inbound_consent_basis")
            self.assertNotIn("evidence_key", columns("recovery_consentrecord"))
            self.assertNotIn("resolved_by_consent", columns("recovery_simulatedinboundmessage"))
        finally:
            migrate_to(head)
        self.assertIn("evidence_key", columns("recovery_consentrecord"))

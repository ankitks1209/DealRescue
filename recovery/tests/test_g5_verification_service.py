"""M1-G5: guarded verification and revocation services.

Two staff members act on the same verified configuration (revision 1) from
the same view: one revokes it, the other upgrades it to revision 2. Whichever
locks the row first wins; the other sees a changed row after the lock wait
and is refused with VerificationConflict. Independent connections, both
commit orders, real lock waits.
"""

from django.contrib.auth import get_user_model
from django.test import TransactionTestCase

from recovery.models import BusinessEvent, CompatibilityConfiguration, ConfigStatus
from recovery.services import _hooks
from recovery.services.verification import VerificationConflict, revoke_configuration, verify_configuration
from recovery.tests.helpers import complete_coverage, make_core_config, mark_verified_for_test
from recovery.tests.test_f2_component_insertion import wait_blocked_or_done
from recovery.tests.test_m2_concurrency import Gate, Runner

CORE = {"cpu": "G5S-CPU", "motherboard": "G5S-MB", "ram": "G5S-RAM", "storage": "G5S-SSD", "psu": "G5S-PSU",
        "case": "G5S-CASE"}


class Base(TransactionTestCase):
    def setUp(self):
        self.cfg = mark_verified_for_test(make_core_config(CORE))

    def row(self):
        return CompatibilityConfiguration.objects.get(pk=self.cfg.pk)

    def upgrade(self, expected=1, revision=2, status=ConfigStatus.VERIFIED):
        return verify_configuration(
            self.cfg.pk, expected_previous_revision=expected, expected_previous_status=status,
            evidence_reference="TEST-ONLY sheet rev %d" % revision, evidence_revision=revision,
            verified_by="test-suite", coverage=complete_coverage(),
            verified_component_fingerprint=self.cfg.current_component_fingerprint())

    def revoke(self, expected=1):
        return revoke_configuration(self.cfg.pk, expected_revision=expected, actor="test-suite", reason="TEST-ONLY")


class Preconditions(Base):
    def test_revoke_then_reverify_at_a_higher_revision_records_events(self):
        self.revoke()
        self.assertEqual((self.row().status, self.row().evidence_revision), (ConfigStatus.UNVERIFIED, 1))
        self.upgrade(expected=1, revision=2, status=ConfigStatus.UNVERIFIED)
        self.assertEqual((self.row().status, self.row().evidence_revision), (ConfigStatus.VERIFIED, 2))
        kinds = list(BusinessEvent.objects.order_by("pk").values_list("kind", flat=True))
        self.assertEqual(kinds[-2:], ["compatibility.revoked", "compatibility.verified"])

    def test_stale_preconditions_are_refused_without_writing(self):
        self.upgrade(expected=1, revision=2)
        events = BusinessEvent.objects.count()
        for name, fn in {
            "stale revoke": lambda: self.revoke(expected=1),
            "stale upgrade": lambda: self.upgrade(expected=1, revision=3),
            "same revision": lambda: self.upgrade(expected=2, revision=2),
            "lower revision": lambda: self.upgrade(expected=2, revision=1),
            "wrong expected status": lambda: self.upgrade(expected=2, revision=3, status=ConfigStatus.UNVERIFIED),
        }.items():
            with self.subTest(case=name), self.assertRaises(VerificationConflict):
                fn()
        row = self.row()
        self.assertEqual((row.status, row.evidence_revision, row.evidence_reference),
                         (ConfigStatus.VERIFIED, 2, "TEST-ONLY sheet rev 2"))
        self.assertEqual(BusinessEvent.objects.count(), events)

    def test_revoking_an_unverified_row_is_a_conflict(self):
        self.revoke()
        with self.assertRaises(VerificationConflict):
            self.revoke()


class RevokeVersusUpgrade(Base):
    def race(self, first, first_fn, second, second_fn):
        gate, run = Gate(first), Runner()
        with _hooks.installed(**{"verification.locked": gate}):
            run.start(first, first_fn)
            self.assertTrue(gate.reached.wait(10), "%s never locked the row" % first)
            t2 = run.start(second, second_fn)
            blocked = wait_blocked_or_done(t2)
            gate.release.set()
            run.join()
        self.assertNotEqual(run.pids[first], run.pids[second], "connections were not independent")
        self.assertTrue(blocked, "%s did not wait for the row lock" % second)
        return run

    def test_revocation_first_refuses_the_upgrade(self):
        run = self.race("revoker", self.revoke, "upgrader", self.upgrade)
        self.assertNotIn("revoker", run.errors, repr(run.errors.get("revoker")))
        self.assertIsInstance(run.errors.get("upgrader"), VerificationConflict, repr(run.errors.get("upgrader")))
        self.assertEqual((self.row().status, self.row().evidence_revision), (ConfigStatus.UNVERIFIED, 1))

    def test_upgrade_first_refuses_the_revocation(self):
        run = self.race("upgrader", self.upgrade, "revoker", self.revoke)
        self.assertNotIn("upgrader", run.errors, repr(run.errors.get("upgrader")))
        self.assertIsInstance(run.errors.get("revoker"), VerificationConflict, repr(run.errors.get("revoker")))
        self.assertEqual((self.row().status, self.row().evidence_revision), (ConfigStatus.VERIFIED, 2))


class AdminRevokeAction(Base):
    def test_admin_action_revokes_through_the_service(self):
        user = get_user_model().objects.create_superuser("g5s-admin", "g5s@example.invalid", "TEST-ONLY-pass-g5s")
        self.client.force_login(user)
        response = self.client.post("/admin/recovery/compatibilityconfiguration/", {
            "action": "revoke_selected_configurations", "_selected_action": [str(self.cfg.pk)]})
        self.assertEqual(response.status_code, 302)
        self.assertEqual((self.row().status, self.row().evidence_revision), (ConfigStatus.UNVERIFIED, 1))
        event = BusinessEvent.objects.filter(kind="compatibility.revoked").latest("pk")
        self.assertEqual(event.detail["actor"], "g5s-admin")

    def test_admin_add_form_cannot_create_a_verified_configuration(self):
        user = get_user_model().objects.create_superuser("g5s-add", "g5a@example.invalid", "TEST-ONLY-pass-g5a")
        self.client.force_login(user)
        before = CompatibilityConfiguration.objects.count()
        self.client.post("/admin/recovery/compatibilityconfiguration/add/", {
            "canonical_key": "G5S-NEW:1", "label": "new", "family": "", "status": "verified", "notes": "",
            "items-TOTAL_FORMS": "0", "items-INITIAL_FORMS": "0", "items-MIN_NUM_FORMS": "0",
            "items-MAX_NUM_FORMS": "1000", "_save": "Save"})
        self.assertFalse(CompatibilityConfiguration.objects.filter(status=ConfigStatus.VERIFIED,
                                                                   canonical_key="G5S-NEW:1").exists())
        self.assertLessEqual(CompatibilityConfiguration.objects.count(), before + 1)

"""M1-G5: evidence_revision is monotonic and a stale writer cannot restore
or overwrite verification.

Database invariants (any client): the revision never decreases or becomes
NULL once set; re-verification and any change of evidence or binding needs a
higher revision; revocation and revision changes require READ COMMITTED.
Staff paths: the generic Admin change form cannot write verification
columns; verification and revocation go through guarded services.
"""
import time

import psycopg
from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import IntegrityError, connection, transaction
from django.test import TransactionTestCase
from django.utils import timezone

from recovery.models import CompatibilityConfiguration, ConfigStatus
from recovery.services import _hooks
from recovery.tests.helpers import make_core_config, mark_verified_for_test
from recovery.tests.test_f2_component_insertion import wait_blocked_or_done
from recovery.tests.test_m2_concurrency import Gate, Runner

CORE = {"cpu": "G5-CPU", "motherboard": "G5-MB", "ram": "G5-RAM", "storage": "G5-SSD", "psu": "G5-PSU",
        "case": "G5-CASE"}


def configs():
    return CompatibilityConfiguration.objects


class Base(TransactionTestCase):
    def setUp(self):
        self.cfg = mark_verified_for_test(make_core_config(CORE))
        self.assertEqual(self.cfg.evidence_revision, 1)

    def refused(self, fn, message=None):
        with self.assertRaises(IntegrityError) as ctx:
            with transaction.atomic():
                fn()
        if message:
            self.assertIn(message, str(ctx.exception))

    def revoke_raw(self):
        configs().filter(pk=self.cfg.pk).update(status=ConfigStatus.UNVERIFIED)


class RevisionInvariants(Base):
    def test_revision_cannot_decrease(self):
        configs().filter(pk=self.cfg.pk).update(evidence_revision=3, evidence_reference="TEST-ONLY rev 3")
        self.refused(lambda: configs().filter(pk=self.cfg.pk).update(evidence_revision=2), "cannot decrease")
        self.revoke_raw()
        self.refused(lambda: configs().filter(pk=self.cfg.pk).update(evidence_revision=1), "cannot decrease")
        self.refused(lambda: configs().filter(pk=self.cfg.pk).update(evidence_revision=None), "cannot decrease")

    def test_reverification_after_revocation_needs_a_higher_revision(self):
        self.revoke_raw()
        stale = configs().get(pk=self.cfg.pk)
        stale.status = ConfigStatus.VERIFIED  # same revision 1, same evidence
        self.refused(stale.save, "requires incrementing evidence_revision")
        self.assertEqual(configs().get(pk=self.cfg.pk).status, ConfigStatus.UNVERIFIED)
        fresh = mark_verified_for_test(configs().get(pk=self.cfg.pk), evidence_revision=2)
        self.assertEqual((fresh.status, fresh.evidence_revision), (ConfigStatus.VERIFIED, 2))

    def test_evidence_change_on_a_verified_row_needs_a_higher_revision(self):
        changes = {"evidence_reference": "TEST-ONLY other sheet", "verified_by": "someone else",
                   "verified_at": timezone.now()}
        for column, value in changes.items():
            with self.subTest(column=column):
                self.refused(lambda: configs().filter(pk=self.cfg.pk).update(**{column: value}),
                             "requires incrementing evidence_revision")
        configs().filter(pk=self.cfg.pk).update(evidence_reference="TEST-ONLY other sheet", evidence_revision=2)

    def test_label_family_notes_edits_keep_the_revision(self):
        configs().filter(pk=self.cfg.pk).update(label="renamed", family="Z", notes="note")
        self.assertEqual(configs().get(pk=self.cfg.pk).evidence_revision, 1)

    def test_revocation_and_revision_changes_require_read_committed(self):
        db = settings.DATABASES["default"]
        creds = settings.DEALRESCUE_RUNTIME_DB
        for stmt in ("UPDATE recovery_compatibilityconfiguration SET status = 'unverified' WHERE id = %s",
                     "UPDATE recovery_compatibilityconfiguration SET evidence_revision = 5, "
                     "evidence_reference = 'TEST-ONLY rev 5' WHERE id = %s"):
            with self.subTest(stmt=stmt[:60]):
                with psycopg.connect(host=db["HOST"], port=db["PORT"], user=creds["USER"],
                                     password=creds["PASSWORD"], dbname=connection.settings_dict["NAME"]) as conn:
                    conn.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
                    with self.assertRaises(psycopg.errors.InvalidTransactionState):
                        with conn.transaction(force_rollback=True):
                            conn.execute(stmt, [self.cfg.pk])


class StaleWriterRaces(Base):
    """Two independent connections; the legitimate change commits first, the
    stale writer (prepared from the old verified row) then fails."""

    def race(self, first_fn, second_fn):
        gate, run = Gate("first"), Runner()
        with _hooks.installed(**{"g5.hold": gate}):
            run.start("first", first_fn)
            self.assertTrue(gate.reached.wait(10))
            t2 = run.start("stale", second_fn)
            blocked = wait_blocked_or_done(t2)
            gate.release.set()
            run.join()
        self.assertNotEqual(run.pids["first"], run.pids["stale"])
        return run, blocked

    def held(self, **update):
        def body():
            with transaction.atomic():
                configs().filter(pk=self.cfg.pk).update(**update)
                _hooks.checkpoint("g5.hold")
        return body

    def stale_save(self):
        stale = configs().get(pk=self.cfg.pk)  # verified, revision 1

        def body():
            with transaction.atomic():
                stale.save()  # every column as the stale form saw it
        return body

    def test_concurrent_revocation_then_stale_reverification(self):
        run, blocked = self.race(self.held(status=ConfigStatus.UNVERIFIED), self.stale_save())
        self.assertTrue(blocked)
        self.assertNotIn("first", run.errors)
        self.assertIsInstance(run.errors.get("stale"), IntegrityError, repr(run.errors.get("stale")))
        self.assertEqual(configs().get(pk=self.cfg.pk).status, ConfigStatus.UNVERIFIED)

    def test_concurrent_revision_upgrade_then_stale_downgrade(self):
        run, blocked = self.race(self.held(evidence_revision=2, evidence_reference="TEST-ONLY rev 2"),
                                 self.stale_save())
        self.assertTrue(blocked)
        self.assertNotIn("first", run.errors)
        self.assertIsInstance(run.errors.get("stale"), IntegrityError, repr(run.errors.get("stale")))
        row = configs().get(pk=self.cfg.pk)
        self.assertEqual((row.status, row.evidence_revision, row.evidence_reference),
                         (ConfigStatus.VERIFIED, 2, "TEST-ONLY rev 2"))


class AdminCannotRewriteVerification(Base):
    def test_generic_change_form_cannot_set_verified_on_a_revoked_row(self):
        self.revoke_raw()
        cfg = configs().get(pk=self.cfg.pk)
        user = get_user_model().objects.create_superuser("g5-admin", "g5@example.invalid", "TEST-ONLY-pass-g5")
        self.client.force_login(user)
        items = list(cfg.items.order_by("pk"))
        data = {
            "canonical_key": cfg.canonical_key, "label": cfg.label, "family": cfg.family, "status": "verified",
            "evidence_reference": cfg.evidence_reference, "evidence_revision": "2", "verified_by": cfg.verified_by,
            "verified_at_0": cfg.verified_at.strftime("%Y-%m-%d"), "verified_at_1": cfg.verified_at.strftime("%H:%M:%S"),
            "coverage": __import__("json").dumps(cfg.coverage), "verified_component_key": cfg.verified_component_key,
            "verified_component_fingerprint": cfg.verified_component_fingerprint, "notes": cfg.notes,
            "items-TOTAL_FORMS": str(len(items)), "items-INITIAL_FORMS": str(len(items)),
            "items-MIN_NUM_FORMS": "0", "items-MAX_NUM_FORMS": "1000", "_save": "Save",
        }
        for n, item in enumerate(items):
            data.update({"items-%d-id" % n: str(item.pk), "items-%d-configuration" % n: str(cfg.pk),
                         "items-%d-product" % n: str(item.product_id), "items-%d-quantity" % n: str(item.quantity)})
        response = self.client.post("/admin/recovery/compatibilityconfiguration/%d/change/" % cfg.pk, data)
        self.assertIn(response.status_code, (200, 302))
        row = configs().get(pk=cfg.pk)
        self.assertEqual((row.status, row.evidence_revision), (ConfigStatus.UNVERIFIED, 1),
                         "the generic Admin form re-verified a revoked configuration")

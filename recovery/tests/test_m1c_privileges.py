"""M1-L closure: the application runtime role cannot bypass integrity
protections.

Runs only in the disposable test database. A second, independent connection
uses the *runtime* credentials (DB_USER/DB_PASSWORD). Every bypass attempt
runs inside a transaction that is rolled back, so even a successful attempt
(the RED state) changes nothing.
"""
import os
import subprocess
import sys

import psycopg
from django.conf import settings
from django.db import connection
from django.test import TransactionTestCase

from recovery.db_guard import DISPOSABLE_TEST_DB_NAME

PROTECTED_TABLES = [
    "recovery_product", "recovery_compatibilityconfiguration", "recovery_configurationitem", "recovery_inventory",
    "recovery_customer", "recovery_deal", "recovery_quote", "recovery_quoteline", "recovery_recoveryattempt",
    "recovery_escalationcase", "recovery_businessevent", "recovery_consentrecord",
]
DENIED = (psycopg.errors.InsufficientPrivilege, psycopg.errors.InvalidParameterValue)


def runtime_credentials():
    runtime = getattr(settings, "DEALRESCUE_RUNTIME_DB", None)
    if runtime:
        return runtime["USER"], runtime["PASSWORD"]
    db = settings.DATABASES["default"]
    return db["USER"], db["PASSWORD"]


def runtime_connect():
    user, password = runtime_credentials()
    db = settings.DATABASES["default"]
    return psycopg.connect(host=db["HOST"], port=db["PORT"], user=user, password=password,
                           dbname=connection.settings_dict["NAME"])


class RuntimePrivileges(TransactionTestCase):
    def setUp(self):
        self.assertEqual(connection.settings_dict["NAME"], DISPOSABLE_TEST_DB_NAME)

    def attempt(self, sql):
        """Run sql as the runtime role in a rolled-back transaction; return the
        exception or None if it was allowed."""
        with runtime_connect() as conn:
            try:
                with conn.transaction(force_rollback=True):
                    conn.execute(sql)
            except psycopg.Error as exc:
                return exc
        return None

    def test_runtime_role_is_not_the_schema_owner(self):
        user, _ = runtime_credentials()
        self.assertEqual(user, "dealrescue_test")
        with runtime_connect() as conn:
            owners = conn.execute(
                "SELECT DISTINCT pg_get_userbyid(relowner) FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
                "WHERE n.nspname='public' AND relkind IN ('r','S','p')").fetchall()
            self.assertNotIn((user,), owners)
            db_owner = conn.execute("SELECT pg_get_userbyid(datdba) FROM pg_database WHERE datname=current_database()"
                                    ).fetchone()[0]
            self.assertNotEqual(db_owner, user)
            member = conn.execute("SELECT pg_has_role(%s, %s, 'MEMBER')", [user, db_owner]).fetchone()[0]
            self.assertFalse(member, "runtime role can SET ROLE to the owner")

    def test_truncate_denied_on_every_protected_table(self):
        for table in PROTECTED_TABLES:
            with self.subTest(table=table):
                self.assertIsInstance(self.attempt("TRUNCATE %s CASCADE" % table), DENIED)

    def test_trigger_bypass_denied(self):
        for sql in (
            "ALTER TABLE recovery_product DISABLE TRIGGER ALL",
            "ALTER TABLE recovery_configurationitem DISABLE TRIGGER dealrescue_item_freeze",
            "DROP TRIGGER dealrescue_config_verification ON recovery_compatibilityconfiguration",
            "CREATE OR REPLACE FUNCTION dealrescue_item_freeze_guard() RETURNS trigger LANGUAGE plpgsql "
            "AS $$ BEGIN RETURN NEW; END $$",
            "SET session_replication_role = replica",
            "ALTER TABLE recovery_product OWNER TO CURRENT_USER",
            "CREATE TABLE public.dealrescue_runtime_probe (id int)",
        ):
            with self.subTest(sql=sql[:60]):
                self.assertIsInstance(self.attempt(sql), DENIED)

    def test_runtime_cannot_regain_authority(self):
        with runtime_connect() as conn:
            owner = conn.execute("SELECT pg_get_userbyid(relowner) FROM pg_class WHERE relname='recovery_product'"
                                 ).fetchone()[0]
        for sql in ("SET ROLE %s" % owner, "GRANT %s TO CURRENT_USER" % owner,
                    "CREATE SCHEMA dealrescue_runtime_probe"):
            with self.subTest(sql=sql):
                self.assertIsInstance(self.attempt(sql), DENIED)

    def test_self_grant_does_not_add_truncate(self):
        # Without grant option PostgreSQL only warns ("no privileges were
        # granted"), so check the effective privilege inside the same transaction.
        with runtime_connect() as conn:
            with conn.transaction(force_rollback=True):
                try:
                    conn.execute("GRANT TRUNCATE ON recovery_product TO CURRENT_USER")
                except psycopg.Error:
                    pass
            with conn.transaction(force_rollback=True):
                try:
                    conn.execute("GRANT TRUNCATE ON recovery_product TO CURRENT_USER")
                    granted = conn.execute(
                        "SELECT has_table_privilege(current_user, 'recovery_product', 'TRUNCATE')").fetchone()[0]
                except psycopg.Error:
                    granted = False
        self.assertFalse(granted)

    def test_runtime_has_exactly_dml_on_application_tables(self):
        user, _ = runtime_credentials()
        with runtime_connect() as conn:
            rows = conn.execute(
                "SELECT c.relname, has_table_privilege(%s, c.oid, 'SELECT'), has_table_privilege(%s, c.oid, 'INSERT'),"
                " has_table_privilege(%s, c.oid, 'UPDATE'), has_table_privilege(%s, c.oid, 'DELETE'),"
                " has_table_privilege(%s, c.oid, 'TRUNCATE'), has_table_privilege(%s, c.oid, 'TRIGGER'),"
                " has_table_privilege(%s, c.oid, 'REFERENCES')"
                " FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname='public' AND relkind='r'",
                [user] * 7).fetchall()
        self.assertGreaterEqual(len(rows), 30)
        for name, sel, ins, upd, dele, trunc, trig, refs in rows:
            with self.subTest(table=name):
                if name == "django_migrations":  # maintenance metadata: read-only for runtime
                    self.assertEqual((sel, ins, upd, dele), (True, False, False, False))
                else:
                    self.assertEqual((sel, ins, upd, dele), (True, True, True, True))
                self.assertEqual((trunc, trig, refs), (False, False, False))


class RuntimeFunctionality(TransactionTestCase):
    """The real application paths still work as the runtime role (separate
    process, runtime credentials, same disposable database)."""

    # The parent passes the validated disposable target explicitly
    # (DB_NAME); the child refuses any other target before Django connects,
    # then verifies its runtime role and exact database on the connection it
    # will write with, before its first write.
    SMOKE = r"""
import django, os, sys
EXPECTED_DB = 'dealrescue_test_run'
given = os.environ.get('DB_NAME')
if given != EXPECTED_DB:
    print('SMOKE_REFUSED before connecting: target %r is not %r' % (given, EXPECTED_DB))
    sys.exit(3)
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings')
django.setup()
from django.conf import settings
from django.db import connection
from recovery import db_guard
if connection.settings_dict['NAME'] != EXPECTED_DB or settings.DEALRESCUE_DB_ROLE != 'runtime':
    print('SMOKE_REFUSED before connecting: settings target %r role %r'
          % (connection.settings_dict['NAME'], settings.DEALRESCUE_DB_ROLE))
    sys.exit(3)
identity = db_guard.check_connection(connection)
with connection.cursor() as cur:
    cur.execute('SELECT session_user, current_user, current_database()')
    session_user, current_user, database = cur.fetchone()
if (session_user, current_user, database, identity['database']) != (
        settings.DEALRESCUE_RUNTIME_ROLE, settings.DEALRESCUE_RUNTIME_ROLE, EXPECTED_DB, EXPECTED_DB):
    print('SMOKE_REFUSED after connecting, before any write: %r' % ((session_user, current_user, database),))
    sys.exit(4)
from recovery import seeding
from recovery.models import CompatibilityConfiguration, Deal, EscalationCase, RecoveryAttempt
from recovery.providers.simulated import SimulatedTransport
from recovery.services import dispatch, escalation
from recovery.tests.helpers import DAY, M2_NOW, m2_deal, mark_verified_for_test
import json
with connection.cursor() as cur:
    cur.execute('SELECT session_user, current_user, current_database()')
    session_user, current_user, database = cur.fetchone()
seeding.load_all()
cfg = mark_verified_for_test(CompatibilityConfiguration.objects.get(
    canonical_key='CASE-1:1|CPU-A1:1|MB-A1:1|PSU-1:1|RAM-16:1|SSD-512:1'))
seeding.load_all()
a = m2_deal(M2_NOW - DAY); b = m2_deal(M2_NOW - DAY)
cycle = dispatch.run_cycle(transport=SimulatedTransport(), now=M2_NOW)
case, created = escalation.escalate(b.pk, reason='complaint', source='staff', transport=SimulatedTransport(), now=M2_NOW)
dispatch.record_opt_out(a.customer_id, source='staff', evidence_ref='TEST-ONLY', now=M2_NOW)
try:
    seeding.reset_and_reload(force_discard_evidence=True)
    reset = 'ran'
except seeding.SeedError:
    reset = 'refused'
print('SMOKE ' + json.dumps({'session_user': session_user, 'current_user': current_user, 'database': database,
    'cycle': cycle, 'reset': reset, 'config': cfg.pk, 'deal_a': a.pk, 'deal_b': b.pk, 'case': case.pk,
    'case_created': created}))
"""

    def run_smoke(self, **extra):
        env = {"PATH": "/usr/bin:/bin:/opt/homebrew/bin", "HOME": os.environ.get("HOME", ""),
               "DEALRESCUE_ENV": "test", "DEALRESCUE_DB_ROLE": "runtime", "DB_NAME": DISPOSABLE_TEST_DB_NAME}
        env.update(extra)
        return subprocess.run([sys.executable, "-c", self.SMOKE], cwd=settings.BASE_DIR, env=env,
                              capture_output=True, text=True, timeout=120)

    def test_wrong_target_is_refused_before_any_write(self):
        from recovery.models import BusinessEvent, Deal, Product

        before = (Product.objects.count(), Deal.objects.count(), BusinessEvent.objects.count())
        for wrong in ("dealrescue_test", "dealrescue_dev", ""):
            with self.subTest(db_name=wrong):
                p = self.run_smoke(DB_NAME=wrong)
                out = p.stdout + p.stderr
                self.assertNotEqual(p.returncode, 0, out[-1500:])
                self.assertEqual(p.returncode, 3, out[-1500:])
                self.assertIn("SMOKE_REFUSED before connecting", out)
                self.assertNotIn("SMOKE {", out)
                self.assertNotIn("Traceback", out)
        # Nothing was written to the disposable database either.
        self.assertEqual((Product.objects.count(), Deal.objects.count(), BusinessEvent.objects.count()), before)

    def test_application_paths_work_as_runtime_role(self):
        from recovery.models import (AttemptState, CompatibilityConfiguration, ConsentRecord, Customer, Deal,
                                     DealStatus, EscalationCase, Quote, RecoveryAttempt, SimulatedMessage)

        p = self.run_smoke()
        out = p.stdout + p.stderr
        self.assertEqual(p.returncode, 0, out[-3000:])
        lines = [line for line in p.stdout.splitlines() if line.startswith("SMOKE ")]
        self.assertEqual(len(lines), 1, out[-2000:])
        report = __import__("json").loads(lines[0][len("SMOKE "):])

        # Exact authenticated identity (not a substring of the owner role name).
        self.assertEqual(report["session_user"], settings.DEALRESCUE_RUNTIME_ROLE)
        self.assertEqual(report["current_user"], settings.DEALRESCUE_RUNTIME_ROLE)
        self.assertNotEqual(report["current_user"], settings.DEALRESCUE_OWNER_ROLE)
        self.assertEqual(report["database"], DISPOSABLE_TEST_DB_NAME)

        # Persisted business outcomes, read independently by this process.
        a = Deal.objects.get(pk=report["deal_a"])
        b = Deal.objects.get(pk=report["deal_b"])
        self.assertEqual(report["cycle"]["sent"], 2)
        for deal in (a, b):
            attempt = RecoveryAttempt.objects.get(deal=deal)
            self.assertEqual(attempt.state, AttemptState.PROVIDER_ACCEPTED)
            self.assertTrue(attempt.is_simulated)
            self.assertEqual(SimulatedMessage.objects.filter(attempt_key=attempt.attempt_key).count(), 1)
            self.assertEqual(Quote.objects.get(deal=deal).lines.count(), 7)
        case = EscalationCase.objects.get(pk=report["case"])
        self.assertTrue(report["case_created"])
        self.assertEqual((case.deal_id, case.customer_id, case.status), (b.pk, b.customer_id, "open"))
        self.assertEqual(b.status, DealStatus.ESCALATED)
        self.assertEqual(a.status, DealStatus.OPTED_OUT)
        self.assertIsNotNone(Customer.objects.get(pk=a.customer_id).opted_out_at)
        self.assertTrue(ConsentRecord.objects.filter(customer_id=a.customer_id, kind="opt_out").exists())
        self.assertIsNone(Customer.objects.get(pk=b.customer_id).opted_out_at)
        # The refused forced reset preserved the verification evidence.
        self.assertEqual(report["reset"], "refused")
        cfg = CompatibilityConfiguration.objects.get(pk=report["config"])
        self.assertEqual(cfg.status, "verified")
        self.assertEqual(cfg.verification_problems(), [])

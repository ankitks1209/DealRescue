"""Targeted finding 3: permanent databases stay isolated.

* The missing-purpose exception applies only to the fixed disposable database.
* The cluster maintenance database ``postgres`` is admitted only for callers
  that explicitly need it (the test runner, maintenance), never for runtime.
* The purpose marker is read from the durable catalog (pg_db_role_setting),
  and a client/session override of it is refused.
* Configured test database names that collide with permanent databases, and
  libpq environment variables that can redirect or alter a session, are
  refused at settings load, for every manage.py entrypoint including
  db_maintenance.
"""
import os
import subprocess
import sys
from unittest import mock

import psycopg
from django.conf import settings
from django.db import connection
from django.test import SimpleTestCase, TransactionTestCase

from recovery import db_guard, maintenance
from recovery.db_guard import DISPOSABLE_TEST_DB_NAME

EXPECTED = {
    "env": "test", "pg_major": 18, "data_dir": "/data/dr", "cluster_id": "c-1", "port": 5433,
    "db_name": "dealrescue_test", "test_db_name": DISPOSABLE_TEST_DB_NAME, "role": "dealrescue_test",
}
IDENTITY = {
    "database": "dealrescue_test", "role": "dealrescue_test", "server_addr": "127.0.0.1", "version_num": 180007,
    "data_dir": "/data/dr", "port": 5433, "cluster_id": "c-1", "purpose": "test", "session_purpose": "test",
    "marker_overrides": 0,
}


def problems(expected=None, **identity):
    with mock.patch("os.path.realpath", side_effect=lambda p: p):
        return db_guard.evaluate_identity(dict(IDENTITY, **identity), dict(EXPECTED, **(expected or {})))


class IdentityRules(SimpleTestCase):
    def test_reference_identity_passes(self):
        self.assertEqual(problems(), [])

    def test_missing_purpose_exception_only_for_fixed_disposable_name(self):
        scratch = {"test_db_name": "dealrescue_scratch"}
        self.assertTrue(problems(scratch, database="dealrescue_scratch", purpose=None, session_purpose=None))
        self.assertEqual(problems(database=DISPOSABLE_TEST_DB_NAME, purpose=None, session_purpose=None), [])

    def test_postgres_requires_explicit_maintenance_mode(self):
        self.assertTrue(problems(database="postgres", purpose=None, session_purpose=None))
        self.assertEqual(problems({"allow_maintenance_db": True}, database="postgres", purpose=None,
                                  session_purpose=None), [])

    def test_postgres_with_a_purpose_marker_is_rejected(self):
        self.assertTrue(problems({"allow_maintenance_db": True}, database="postgres", purpose="test",
                                 session_purpose="test"))

    def test_session_override_of_the_purpose_marker_is_rejected(self):
        self.assertTrue(problems(session_purpose="demo"))
        self.assertTrue(problems(database=DISPOSABLE_TEST_DB_NAME, purpose=None, session_purpose="test"))

    def test_role_or_cluster_wide_marker_settings_are_rejected(self):
        self.assertTrue(problems(marker_overrides=1))

    def test_identity_without_session_checks_fails_closed(self):
        identity = dict(IDENTITY)
        del identity["session_purpose"], identity["marker_overrides"]
        with mock.patch("os.path.realpath", side_effect=lambda p: p):
            self.assertTrue(db_guard.evaluate_identity(identity, EXPECTED))

    def test_test_runner_admits_the_maintenance_database(self):
        # This process is the test runner, which needs "postgres" to create
        # the disposable database; runtime processes are checked below.
        self.assertIs(settings.DEALRESCUE_EXPECTED.get("allow_maintenance_db"), True)

    def test_settings_protected_names_match_db_guard(self):
        self.assertEqual(set(settings.PERMANENT_DB_NAMES), set(db_guard.ALWAYS_PROTECTED))


class DurablePurposeLive(TransactionTestCase):
    """A client-supplied ``-c dealrescue.purpose=...`` cannot change the
    identity db_guard reports (read on a real connection to the disposable
    database; read-only)."""

    def spoofed(self, value):
        db = settings.DATABASES["default"]
        return psycopg.connect(host=db["HOST"], port=db["PORT"], user=db["USER"], password=db["PASSWORD"],
                               dbname=connection.settings_dict["NAME"], options="-c dealrescue.purpose=%s" % value)

    def test_spoofed_purpose_is_not_reported_as_durable_and_is_refused(self):
        self.assertEqual(connection.settings_dict["NAME"], DISPOSABLE_TEST_DB_NAME)
        with self.spoofed("demo") as conn:
            identity = db_guard.fetch_identity(conn)
        # The runner-created disposable database has no durable marker.
        self.assertIsNone(identity["purpose"])
        self.assertEqual(identity.get("session_purpose"), "demo")
        self.assertTrue(any("overrid" in p for p in db_guard.evaluate_identity(identity, settings.DEALRESCUE_EXPECTED)))

    def test_unspoofed_connection_reports_durable_purpose(self):
        identity = db_guard.fetch_identity(connection)
        self.assertEqual(identity["purpose"], identity["session_purpose"])
        self.assertEqual(identity["marker_overrides"], 0)


def run(args, **extra):
    env = {"PATH": "/usr/bin:/bin:/opt/homebrew/bin", "HOME": os.environ.get("HOME", ""),
           "USER": os.environ.get("USER", ""), "DEALRESCUE_ENV": "test", "DB_NAME": DISPOSABLE_TEST_DB_NAME}
    env.update(extra)
    p = subprocess.run([sys.executable, *args], cwd=settings.BASE_DIR, env=env, capture_output=True, text=True,
                       timeout=60)
    return p.returncode, p.stdout + p.stderr


SETUP = ["-c", "import django,os;os.environ.setdefault('DJANGO_SETTINGS_MODULE','config.settings');django.setup();"
               "from django.conf import settings;print('allow', settings.DEALRESCUE_EXPECTED.get('allow_maintenance_db'))"]


class SettingsRefusals(SimpleTestCase):
    def test_runtime_process_does_not_admit_the_maintenance_database(self):
        code, out = run(SETUP)
        self.assertEqual(code, 0, out[-1500:])
        self.assertIn("allow False", out)

    def test_test_db_name_colliding_with_a_permanent_database_is_refused(self):
        for name in ("dealrescue_dev", "dealrescue_test", "dealrescue_demo", "postgres", "template1"):
            with self.subTest(test_db_name=name):
                code, out = run(SETUP, TEST_DB_NAME=name)
                self.assertNotEqual(code, 0, out[-800:])
                self.assertIn("TEST_DB_NAME", out)

    def test_libpq_environment_is_refused(self):
        for var, value in (("PGOPTIONS", "-c dealrescue.purpose=test"), ("PGHOSTADDR", "127.0.0.1"),
                           ("PGSERVICE", "x"), ("PGDATABASE", "dealrescue_dev"), ("PGUSER", "postgres")):
            with self.subTest(var=var):
                code, out = run(SETUP, **{var: value})
                self.assertNotEqual(code, 0, out[-800:])
                self.assertIn("libpq", out)

    def test_maintenance_command_refuses_spoofing_options(self):
        # In the unprotected state the spoofed marker made the runner-created
        # disposable database (no durable marker) pass maintenance identity.
        code, out = run(["manage.py", "db_maintenance", "identity", DISPOSABLE_TEST_DB_NAME],
                        PGOPTIONS="-c dealrescue.purpose=test")
        self.assertNotEqual(code, 0, out[-800:])
        self.assertNotIn('"verdict": "PASS"', out)


class MaintenanceChildEnvironment(SimpleTestCase):
    def test_child_tools_get_a_minimal_environment(self):
        with mock.patch.dict(os.environ, {"DJANGO_SECRET_KEY": "x", "DB_PASSWORD": "y", "PGOPTIONS": "-c a=b"}):
            env = maintenance.child_env()
        self.assertEqual(sorted(env), ["HOME", "LANG", "PATH"])

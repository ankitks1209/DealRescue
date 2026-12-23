"""C2-R1: disposable-database protection independent of the test runner.

Unsafe names are only ever passed to the guard. In-process tests mock the
maintenance cursor at class level and run in a fresh thread, so they exercise
a connection object that GuardedTestRunner never touched (Django connections
are thread-local). Subprocess tests use only the harmless, non-protected,
non-designated probe name ``dealrescue_c2_probe``; cleanup may drop only that
exact name.
"""
import os
import subprocess
import sys
import threading
from unittest import mock

import psycopg
from django.conf import settings
from django.db import connection, connections
from django.db.backends.postgresql.creation import DatabaseCreation as PostgresCreation
from django.test import SimpleTestCase

from recovery.db_guard import DatabaseTargetError

PROBE = "dealrescue_c2_probe"
UNSAFE = ["dealrescue_test", "dealrescue_dev", "dealrescue_demo", "postgres", "template1",
          "test_dealrescue_test", "dealrescue_test_run_1", ""]
PG_WRAPPER = "django.db.backends.postgresql.base.DatabaseWrapper._nodb_cursor"


def in_fresh_thread(fn):
    """Run fn(conn) on a brand-new thread-local connection object."""
    out = {}

    def target():
        conn = connections["default"]
        try:
            out["result"] = fn(conn)
        except BaseException as exc:  # noqa: BLE001 - captured for assertion
            out["error"] = exc
        finally:
            connections.close_all()

    t = threading.Thread(target=target)
    t.start()
    t.join(30)
    return out


def maintenance():
    params = settings.DATABASES["default"]
    return psycopg.connect(host=params["HOST"], port=params["PORT"], user=params["USER"],
                           password=params["PASSWORD"], dbname="postgres", autocommit=True)


def probe_exists():
    with maintenance() as c:
        return c.execute("SELECT 1 FROM pg_database WHERE datname = %s", [PROBE]).fetchone() is not None


def drop_probe_only():
    """Cleanup for the RED phase, where the bypass really creates the probe."""
    assert PROBE == "dealrescue_c2_probe"
    with maintenance() as c:
        c.execute('DROP DATABASE IF EXISTS "dealrescue_c2_probe" WITH (FORCE)')


def run_manage(args, timeout=60):
    env = dict(os.environ, DEALRESCUE_ENV="test", TEST_DB_NAME=PROBE)
    try:
        p = subprocess.run([sys.executable, *args], cwd=settings.BASE_DIR, env=env,
                           capture_output=True, text=True, timeout=timeout)
        return p.returncode, p.stdout + p.stderr
    except subprocess.TimeoutExpired as exc:
        return "timeout", (exc.stdout or b"").decode() + (exc.stderr or b"").decode()


class GuardedBackendIsInstalled(SimpleTestCase):
    def test_default_runner_is_guarded_runner(self):
        self.assertEqual(settings.TEST_RUNNER, "recovery.runner.GuardedTestRunner")

    def test_engine_uses_guarded_creation_on_every_thread(self):
        self.assertEqual(type(connection.creation).__module__, "recovery.db_backend.base")
        out = in_fresh_thread(lambda c: type(c.creation).__module__)
        self.assertEqual(out.get("result"), "recovery.db_backend.base")


class MaintenanceOperationsOnFreshConnection(SimpleTestCase):
    """No runner involved: a fresh thread's connection must still refuse."""

    def test_destroy_refuses_unsafe_names(self):
        for name in UNSAFE:
            with self.subTest(name=name), mock.patch(PG_WRAPPER) as cursor:
                out = in_fresh_thread(lambda c, n=name: c.creation._destroy_test_db(n, 0))
                self.assertIsInstance(out.get("error"), DatabaseTargetError)
                cursor.assert_not_called()

    def test_create_refuses_unsafe_names(self):
        for name in UNSAFE:
            with self.subTest(name=name), mock.patch(PG_WRAPPER) as cursor, mock.patch.dict(
                    connection.settings_dict["TEST"], {"NAME": name}):
                out = in_fresh_thread(lambda c: c.creation._create_test_db(0, True, False))
                self.assertIsInstance(out.get("error"), DatabaseTargetError)
                cursor.assert_not_called()

    def test_clone_refused(self):
        with mock.patch(PG_WRAPPER) as cursor:
            out = in_fresh_thread(lambda c: c.creation._clone_test_db("1", 0, False))
            self.assertIsInstance(out.get("error"), DatabaseTargetError)
            cursor.assert_not_called()

    def test_refused_outside_test_environment_even_for_designated_name(self):
        with mock.patch(PG_WRAPPER) as cursor, mock.patch.object(settings, "DEALRESCUE_ENV", "dev"):
            out = in_fresh_thread(lambda c: c.creation._destroy_test_db("dealrescue_test_run", 0))
            self.assertIsInstance(out.get("error"), DatabaseTargetError)
            cursor.assert_not_called()

    def test_designated_name_reaches_postgres_creation(self):
        with mock.patch.object(PostgresCreation, "_create_test_db", return_value="ok") as create, \
                mock.patch.object(PostgresCreation, "_destroy_test_db") as destroy:
            out = in_fresh_thread(lambda c: (c.creation._create_test_db(0, True, False),
                                             c.creation._destroy_test_db("dealrescue_test_run", 0)))
            self.assertNotIn("error", out)
            create.assert_called_once()
            destroy.assert_called_once_with("dealrescue_test_run", 0)


class CommandPathsInSubprocess(SimpleTestCase):
    """End-to-end: alternative runner and testserver with a non-designated
    (harmless) name must be refused before the probe database is created."""

    def setUp(self):
        drop_probe_only()
        self.addCleanup(drop_probe_only)

    def assertRefused(self, code, output, marker):
        self.assertNotEqual(code, 0, output[-2000:])
        self.assertNotEqual(code, "timeout", "command was not refused and kept running")
        self.assertIn(marker, output)
        self.assertFalse(probe_exists())

    def test_alternative_test_runner_refused(self):
        code, out = run_manage(["manage.py", "test", "recovery.tests.test_environment.DbGuardLiveConnectionTests",
                                "--testrunner", "django.test.runner.DiscoverRunner", "--noinput", "-v", "0"])
        self.assertRefused(code, out, "Refusing test database operation")

    def test_testserver_command_refused(self):
        code, out = run_manage(["manage.py", "testserver", "--noinput", "--addrport", "127.0.0.1:18765"],
                               timeout=25)
        self.assertRefused(code, out, "testserver is disabled")

    def test_core_testserver_implementation_refused_by_backend(self):
        script = ("import django,os;os.environ.setdefault('DJANGO_SETTINGS_MODULE','config.settings');"
                  "django.setup();from django.core.management.commands.testserver import Command;"
                  "Command().run_from_argv(['manage.py','testserver','--noinput','--addrport','127.0.0.1:18765'])")
        code, out = run_manage(["-c", script], timeout=25)
        self.assertRefused(code, out, "Refusing test database operation")

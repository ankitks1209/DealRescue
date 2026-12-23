"""M1-G2: the restoring session has no superuser authority to regain.

Primary control: the restore runs on a session authenticated directly as
dealrescue_test_owner (NOSUPERUSER), so RESET ROLE or SET SESSION
AUTHORIZATION, however spelled, can only return to that same role.
Defense in depth: the script parser rejects role/session switching written
across lines or comments and any DO block.
"""
import psycopg
from django.conf import settings
from django.db import connection
from django.test import SimpleTestCase, TransactionTestCase

from recovery import maintenance
from recovery.db_guard import DISPOSABLE_TEST_DB_NAME

ALLOWED = {"dealrescue_test", "dealrescue_test_owner"}
BYPASSES = {
    "multi-line RESET ROLE": "RESET\nROLE;",
    "comment inside RESET ROLE": "RESET/*x*/ROLE;",
    "line comment inside RESET ROLE": "RESET -- x\nROLE;",
    "dynamic DO block": "DO $$ BEGIN EXECUTE 'RES' || 'ET ROLE'; END $$;",
    "lower-case do block": "do\n$body$ begin perform 1; end $body$;",
    "multi-line SET ROLE": "SET\nROLE postgres;",
    "multi-line SET SESSION AUTHORIZATION": "SET\nSESSION AUTHORIZATION DEFAULT;",
    "multi-line set_config role": "SELECT pg_catalog.set_config(\n'role', 'postgres', false);",
    "RESET ALL": "RESET ALL;",
}


class ParserRejectsSplitRoleSwitching(SimpleTestCase):
    def test_bypass_forms_are_rejected(self):
        for name, script in BYPASSES.items():
            with self.subTest(case=name):
                self.assertTrue(maintenance.validate_restore_script(script, ALLOWED))

    def test_ordinary_dump_statements_still_pass(self):
        script = "\n".join([
            "SET statement_timeout = 0;", "SELECT pg_catalog.set_config('search_path', '', false);",
            "CREATE FUNCTION public.f() RETURNS trigger LANGUAGE plpgsql AS $$", "BEGIN",
            "    IF TG_OP = 'DELETE' THEN", "        RETURN OLD;", "    END IF;", "    RETURN NEW;", "END", "$$;",
            "ALTER FUNCTION public.f() OWNER TO dealrescue_test_owner;"])
        self.assertEqual(maintenance.validate_restore_script(script, ALLOWED), [])


def owner_connect(autocommit=False):
    """The suite runs as dealrescue_test_owner over loopback TCP: the same
    authentication the restore now uses."""
    db = settings.DATABASES["default"]
    return psycopg.connect(host=db["HOST"], port=db["PORT"], user=db["USER"], password=db["PASSWORD"],
                           dbname=connection.settings_dict["NAME"], autocommit=autocommit)


class DirectOwnerSessionCannotEscalate(TransactionTestCase):
    """Executed on PostgreSQL: whatever the parser misses cannot leave the
    owner role, and superuser-only actions are refused."""

    def setUp(self):
        self.assertEqual(connection.settings_dict["NAME"], DISPOSABLE_TEST_DB_NAME)
        self.assertEqual(settings.DATABASES["default"]["USER"], "dealrescue_test_owner")

    def who(self, conn):
        return conn.execute("SELECT session_user::text, current_user::text, rolsuper FROM pg_roles "
                            "WHERE rolname = current_user").fetchone()

    def test_role_reset_variants_keep_the_owner_identity(self):
        for name, script in BYPASSES.items():
            if "SET ROLE" in name or "set_config" in name or "AUTHORIZATION" in name:
                continue  # these target another role; covered below
            with self.subTest(case=name), owner_connect() as conn:
                with conn.transaction(force_rollback=True):
                    conn.execute(script)
                    self.assertEqual(self.who(conn), ("dealrescue_test_owner", "dealrescue_test_owner", False))

    def test_switching_to_a_superuser_is_denied(self):
        superuser = maintenance.maintenance_user()
        for stmt in ("SET ROLE %s" % maintenance.quote_ident(superuser),
                     "SET SESSION AUTHORIZATION %s" % maintenance.quote_ident(superuser),
                     "SELECT set_config('role', '%s', false)" % superuser):
            with self.subTest(stmt=stmt), owner_connect() as conn:
                with self.assertRaises(psycopg.errors.InsufficientPrivilege):
                    with conn.transaction(force_rollback=True):
                        conn.execute(stmt)

    def test_superuser_actions_are_denied(self):
        for stmt in ("CREATE ROLE dealrescue_g2_probe NOLOGIN", "COPY (SELECT 1) TO PROGRAM 'true'"):
            with self.subTest(stmt=stmt), owner_connect() as conn:
                with self.assertRaises(psycopg.errors.InsufficientPrivilege):
                    with conn.transaction(force_rollback=True):
                        conn.execute("RESET ROLE")
                        conn.execute(stmt)

    def test_alter_system_is_denied(self):
        with owner_connect(autocommit=True) as conn:
            conn.execute("RESET ROLE")
            with self.assertRaises(psycopg.errors.InsufficientPrivilege):
                conn.execute("ALTER SYSTEM SET dealrescue.g2_probe = 'x'")


class OwnerCredentialsForRestore(SimpleTestCase):
    """The restore reads the owner password in-process from .env.test.owner
    (private file); it never reaches os.environ."""

    def setUp(self):
        import tempfile
        from pathlib import Path
        from unittest import mock

        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        patcher = mock.patch.object(settings, "BASE_DIR", self.base)
        patcher.start()
        self.addCleanup(patcher.stop)

    def write(self, body, mode=0o600):
        import os

        path = self.base / ".env.test.owner"
        path.write_text(body)
        os.chmod(path, mode)

    def test_private_file_with_the_owner_role_is_used_without_touching_os_environ(self):
        import os

        self.write("DB_OWNER_USER=dealrescue_test_owner\nDB_OWNER_PASSWORD=TEST-ONLY-not-a-password\n")
        before = dict(os.environ)
        self.assertEqual(maintenance.owner_credentials(), ("dealrescue_test_owner", "TEST-ONLY-not-a-password"))
        self.assertEqual(dict(os.environ), before)

    def test_unsafe_or_wrong_credentials_refused(self):
        cases = {
            "group readable": ("DB_OWNER_USER=dealrescue_test_owner\nDB_OWNER_PASSWORD=x\n", 0o640),
            "other role": ("DB_OWNER_USER=dealrescue_dev_owner\nDB_OWNER_PASSWORD=x\n", 0o600),
            "no password": ("DB_OWNER_USER=dealrescue_test_owner\n", 0o600),
        }
        for name, (body, mode) in cases.items():
            with self.subTest(case=name):
                self.write(body, mode)
                with self.assertRaises(maintenance.MaintenanceError):
                    maintenance.owner_credentials()

    def test_missing_file_refused(self):
        with self.assertRaises(maintenance.MaintenanceError):
            maintenance.owner_credentials()

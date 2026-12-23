"""F1/F6: maintenance identity contract and restore-script validation (pure
logic; the privileged behaviour is qualified separately on the disposable
database, outside the test suite, because the suite itself runs in it)."""
from unittest import mock

from django.conf import settings
from django.test import SimpleTestCase

from recovery import maintenance

USER = "maint-user"


def good(**over):
    identity = {
        "database": "dealrescue_test", "role": USER, "server_addr": None, "version_num": 180007,
        "data_dir": settings.DEALRESCUE_EXPECTED["data_dir"], "port": settings.DEALRESCUE_EXPECTED["port"],
        "cluster_id": settings.DEALRESCUE_EXPECTED["cluster_id"], "purpose": "test",
        "session_purpose": "test", "marker_overrides": 0,
    }
    identity.update(over)
    return identity


AUTH = {"session_user": USER, "current_user": USER, "superuser": True,
        "durable_cluster_id": settings.DEALRESCUE_EXPECTED["cluster_id"]}


class MaintenanceIdentity(SimpleTestCase):
    def problems(self, identity, auth=AUTH, db="dealrescue_test"):
        with mock.patch.object(maintenance, "maintenance_user", return_value=USER):
            return maintenance.maintenance_problems(identity, auth, db)

    def test_matching_identity_passes(self):
        self.assertEqual(self.problems(good()), [])

    def test_each_mismatch_fails_closed(self):
        cases = {
            "major": good(version_num=160004),
            "cluster": good(cluster_id="other"),
            "no cluster marker": good(cluster_id=None),
            "data dir": good(data_dir="/opt/homebrew/var/postgresql@18"),
            "port": good(port=5432),
            "database": good(database="dealrescue_dev", purpose="dev"),
            "role": good(role="dealrescue_test_owner"),
            "purpose": good(purpose="demo"),
            "no purpose": good(purpose=None),
            "tcp": good(server_addr="127.0.0.1"),
        }
        for name, identity in cases.items():
            with self.subTest(case=name):
                self.assertTrue(self.problems(identity))

    def test_disposable_database_needs_explicit_purpose_marker(self):
        self.assertTrue(self.problems(good(database="dealrescue_test_run", purpose=None), db="dealrescue_test_run"))
        self.assertEqual(self.problems(good(database="dealrescue_test_run"), db="dealrescue_test_run"), [])

    def test_authority_must_be_invoking_superuser(self):
        for auth in ({**AUTH, "superuser": False}, {**AUTH, "session_user": "someone"},
                     {**AUTH, "current_user": "dealrescue_test_owner"}):
            with self.subTest(auth=auth):
                self.assertTrue(self.problems(good(), auth=auth))

    def test_postgres_maintenance_db_without_purpose_allowed_only_as_postgres(self):
        pg = good(database="postgres", purpose=None, session_purpose=None)
        self.assertEqual(self.problems(pg, db="postgres"), [])
        self.assertTrue(self.problems(pg, db="dealrescue_test"))

    def test_durable_cluster_marker_required(self):
        for durable in (None, "other", ):
            with self.subTest(durable=durable):
                self.assertTrue(self.problems(good(), auth={**AUTH, "durable_cluster_id": durable}))
        # A session override of the marker to a different value than the durable one.
        self.assertTrue(self.problems(good(cluster_id="spoofed"), auth=AUTH))

    def test_target_names_scoped_to_environment(self):
        for bad in ("dealrescue_dev", "dealrescue_demo", "postgres", "template1", "dealrescue_test_run_x"):
            with self.subTest(target=bad), self.assertRaises(maintenance.DatabaseTargetError):
                maintenance.check_target_name(bad)
        self.assertEqual(maintenance.check_target_name("dealrescue_test_run"), "dealrescue_test_run")

    def test_socket_path_is_absolute_project_path(self):
        self.assertTrue(maintenance.socket_dir().is_absolute())
        self.assertEqual(maintenance.socket_dir(), (settings.BASE_DIR / ".pgrun").resolve())


ALLOWED = {"dealrescue_test", "dealrescue_test_owner"}


class RestoreScriptValidation(SimpleTestCase):
    def test_clean_script_passes(self):
        script = "\n".join([
            "\\restrict abc123", "SET statement_timeout = 0;",
            "CREATE TABLE public.t (id int);", "ALTER TABLE public.t OWNER TO dealrescue_test_owner;",
            "COPY public.t (id) FROM stdin;", "1", "\\connect not-a-command-inside-copy-data", "\\.",
            "GRANT SELECT,INSERT ON TABLE public.t TO dealrescue_test;", "REVOKE ALL ON SCHEMA public FROM PUBLIC;",
            "ALTER DEFAULT PRIVILEGES FOR ROLE dealrescue_test_owner IN SCHEMA public GRANT SELECT ON TABLES TO "
            "dealrescue_test;", "\\unrestrict abc123"])
        self.assertEqual(maintenance.validate_restore_script(script, ALLOWED), [])

    def test_dangerous_scripts_rejected(self):
        bad = {
            "connect": "\\connect dealrescue_demo",
            "short connect": "\\c dealrescue_demo",
            "shell": "\\! rm -rf /",
            "create database": "CREATE DATABASE x;",
            "alter database": "ALTER DATABASE dealrescue_demo OWNER TO dealrescue_test;",
            "drop database": "DROP DATABASE dealrescue_dev;",
            "alter role": "ALTER ROLE dealrescue_test SUPERUSER;",
            "reassign": "REASSIGN OWNED BY dealrescue_test TO dealrescue_test_owner;",
            "alter system": "ALTER SYSTEM SET fsync = off;",
            "set role": "SET ROLE dealrescue_demo_owner;",
            "foreign owner": "ALTER TABLE public.t OWNER TO dealrescue_demo_owner;",
            "foreign grant": "GRANT SELECT ON TABLE public.t TO dealrescue_demo;",
            "membership grant": "GRANT dealrescue_test_owner TO dealrescue_test;",
            "foreign default acl": "ALTER DEFAULT PRIVILEGES FOR ROLE dealrescue_dev_owner GRANT SELECT ON TABLES TO dealrescue_test;",
            "copy program": "COPY public.t FROM PROGRAM 'id';",
            "unterminated copy": "COPY public.t (id) FROM stdin;\n1",
        }
        for name, script in bad.items():
            with self.subTest(case=name):
                self.assertTrue(maintenance.validate_restore_script(script, ALLOWED))

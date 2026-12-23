"""Targeted finding 5: restoration accepts only trusted project backups and
a script that cannot switch authority, reach other databases or widen
privileges (pure logic; the restore itself is qualified on the disposable
database by scripts/qualify_restore.sh, because the suite runs inside it)."""
import hashlib
import json
import os
import tempfile
from pathlib import Path
from unittest import mock

from django.test import SimpleTestCase

from recovery import maintenance

ALLOWED = {"dealrescue_test", "dealrescue_test_owner"}


class TrustedBackup(SimpleTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name) / "backups"
        self.dir.mkdir(mode=0o700)
        patcher = mock.patch.object(maintenance, "backup_dir", return_value=self.dir)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.tmp.cleanup)

    def write(self, name="dealrescue_test-x.dump", data=b"PGDMP-test", **manifest):
        dump = self.dir / name
        dump.write_bytes(data)
        os.chmod(dump, 0o600)
        body = {"dump": name, "sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data), "format": "custom",
                "source_db": "dealrescue_test", "env": "test", "digest": {"content_digest": "x"}}
        body.update(manifest)
        m = maintenance.manifest_path(dump)
        m.write_text(json.dumps(body))
        os.chmod(m, 0o600)
        return dump

    def test_project_backup_with_matching_manifest_is_trusted(self):
        dump = self.write()
        path, manifest = maintenance.trusted_backup(str(dump))
        self.assertEqual(path.resolve(), dump.resolve())
        self.assertEqual(manifest["source_db"], "dealrescue_test")

    def refused(self, path):
        with self.assertRaises(maintenance.MaintenanceError):
            maintenance.trusted_backup(str(path))

    def test_outside_the_backup_directory_refused(self):
        dump = self.write()
        outside = Path(self.tmp.name) / dump.name
        outside.write_bytes(dump.read_bytes())
        self.refused(outside)
        self.refused(self.dir / ".." / dump.name)

    def test_missing_or_mismatched_manifest_refused(self):
        dump = self.write()
        dump.write_bytes(b"PGDMP-tampered")
        os.chmod(dump, 0o600)
        self.refused(dump)
        other = self.write(name="dealrescue_test-y.dump")
        maintenance.manifest_path(other).unlink()
        self.refused(other)
        self.refused(self.write(name="dealrescue_test-z.dump", dump="another.dump"))

    def test_non_test_sources_refused(self):
        self.refused(self.write(name="a.dump", source_db="dealrescue_dev"))
        self.refused(self.write(name="b.dump", env="demo"))
        self.refused(self.write(name="c.dump", source_db="postgres"))

    def test_symlink_and_permissive_files_refused(self):
        dump = self.write()
        link = self.dir / "link.dump"
        link.symlink_to(dump)
        maintenance.manifest_path(dump).rename(maintenance.manifest_path(link))
        self.refused(link)
        loose = self.write(name="loose.dump")
        os.chmod(loose, 0o644)
        self.refused(loose)


class RestoreScript(SimpleTestCase):
    def test_new_forbidden_statements(self):
        bad = {
            "grant to public": "GRANT SELECT ON TABLE public.t TO PUBLIC;",
            "default acl to public": "ALTER DEFAULT PRIVILEGES FOR ROLE dealrescue_test_owner IN SCHEMA public "
                                     "GRANT SELECT ON TABLES TO PUBLIC;",
            "reset role": "RESET ROLE;",
            "set local role": "SET LOCAL ROLE dealrescue_test_owner;",
            "set_config role": "SELECT pg_catalog.set_config('role', 'postgres', false);",
            "reset session authorization": "RESET SESSION AUTHORIZATION;",
            "extension": "CREATE EXTENSION dblink;",
            "foreign server": "CREATE SERVER s FOREIGN DATA WRAPPER postgres_fdw;",
            "security definer": "CREATE FUNCTION public.f() RETURNS int LANGUAGE sql SECURITY DEFINER AS $$ SELECT 1 $$;",
            "file read": "SELECT pg_read_file('/etc/passwd');",
            "copy to stdout": "COPY public.t TO STDOUT;",
            "load": "LOAD 'x';",
            "split grant": "GRANT SELECT ON TABLE public.t\n TO dealrescue_test;",
        }
        for name, script in bad.items():
            with self.subTest(case=name):
                self.assertTrue(maintenance.validate_restore_script(script, ALLOWED))

    def test_revoke_from_public_still_allowed(self):
        self.assertEqual(maintenance.validate_restore_script("REVOKE ALL ON SCHEMA public FROM PUBLIC;", ALLOWED), [])

    def test_chunks_split_sql_and_copy_and_skip_meta(self):
        script = "\n".join(["\\restrict k1", "SET statement_timeout = 0;", "CREATE TABLE public.t (id int);",
                            "COPY public.t (id) FROM stdin;", "1", "\\connect inside-data-is-data", "\\.",
                            "ALTER TABLE public.t OWNER TO dealrescue_test_owner;", "\\unrestrict k1"])
        problems, chunks = maintenance.parse_restore_script(script, ALLOWED)
        self.assertEqual(problems, [])
        self.assertEqual(chunks, [
            ("sql", "SET statement_timeout = 0;\nCREATE TABLE public.t (id int);"),
            ("copy", "COPY public.t (id) FROM stdin", "1\n\\connect inside-data-is-data\n"),
            ("sql", "ALTER TABLE public.t OWNER TO dealrescue_test_owner;"),
        ])


class RestoreGuard(SimpleTestCase):
    """The in-transaction guard on the restoring session. Since M1-G2 that
    session is authenticated as dealrescue_test_owner (no superuser), so the
    guard also requires that identity, blocked connections and the durable
    purpose marker."""

    OWNER = ("dealrescue_test_owner", "dealrescue_test_owner", False)
    IDENTITY = {"database": "dealrescue_test_run", "purpose": "test"}

    def guard(self, inventory=(0, 0, 0, 0, 0, 0), identity=None, who=OWNER, allow_connections=False,
              identity_problems=()):
        rows = [[(allow_connections,)], [inventory]]
        with mock.patch.object(maintenance.db_guard, "fetch_identity", return_value=identity or self.IDENTITY), \
                mock.patch.object(maintenance.db_guard, "evaluate_identity", return_value=list(identity_problems)), \
                mock.patch.object(maintenance, "roles", return_value=("dealrescue_test", "dealrescue_test_owner")), \
                mock.patch.object(maintenance, "session_authority", return_value=who), \
                mock.patch.object(maintenance, "_rows", side_effect=rows):
            return maintenance._restore_owner_guard(None, "dealrescue_test_run")

    def test_empty_exclusive_verified_target_passes(self):
        self.assertEqual(self.guard(), [])

    def test_objects_sessions_or_identity_refuse(self):
        for inventory in ((1, 0, 0, 0, 0, 0), (0, 1, 0, 0, 0, 0), (0, 0, 1, 0, 0, 0), (0, 0, 0, 1, 0, 0),
                          (0, 0, 0, 0, 1, 0), (0, 0, 0, 0, 0, 1)):
            with self.subTest(inventory=inventory):
                self.assertTrue(self.guard(inventory=inventory))
        self.assertTrue(self.guard(identity_problems=["purpose marker None is not 'test'"]))

    def test_identity_authority_and_exclusivity_refuse(self):
        cases = {
            "identity problem": dict(identity_problems=["cluster identity marker missing or different"]),
            "no durable purpose": dict(identity={"database": "dealrescue_test_run", "purpose": None}),
            "other database": dict(identity={"database": "dealrescue_test", "purpose": "test"}),
            "superuser session": dict(who=("pg_superuser", "pg_superuser", True)),
            "superuser with SET ROLE": dict(who=("pg_superuser", "dealrescue_test_owner", False)),
            "connections allowed": dict(allow_connections=True),
        }
        for name, kw in cases.items():
            with self.subTest(case=name):
                self.assertTrue(self.guard(**kw))


class ConstraintDefinitionComparison(SimpleTestCase):
    ORIGINAL = ("CHECK (((status)::text = ANY ((ARRAY['verified'::character varying, "
                "'it''s'::character varying])::text[])))")
    RELOADED = ("CHECK (((status)::text = ANY (ARRAY[('verified'::character varying)::text, "
                "('it''s'::character varying)::text])))")

    def test_reloaded_choices_check_compares_equal_to_the_original(self):
        self.assertEqual(maintenance.canonical_constraintdef(self.RELOADED), self.ORIGINAL)
        self.assertEqual(maintenance.canonical_constraintdef(self.ORIGINAL), self.ORIGINAL)

    def test_a_changed_choice_still_differs(self):
        changed = self.RELOADED.replace("verified", "verifiedX")
        self.assertNotEqual(maintenance.canonical_constraintdef(changed), self.ORIGINAL)

    def test_other_definitions_untouched(self):
        for text in ("CHECK ((quantity >= 1))", "FOREIGN KEY (deal_id) REFERENCES recovery_deal(id) DEFERRABLE "
                     "INITIALLY DEFERRED", "CHECK (((x)::text = ANY (ARRAY[('a'::text)])))"):
            self.assertEqual(maintenance.canonical_constraintdef(text), text)

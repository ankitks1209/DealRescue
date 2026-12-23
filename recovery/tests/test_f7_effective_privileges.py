"""F7B: effective privileges of the runtime role, including authority it
could reach indirectly (role membership, SET ROLE, parameter privileges).

All attempts use the runtime credentials on the disposable test database and
run in rolled-back transactions.
"""
import psycopg
from django.conf import settings
from django.db import connection
from django.test import TransactionTestCase

from recovery.tests.test_m1c_privileges import runtime_connect

DENIED = (psycopg.errors.InsufficientPrivilege,)
GUARD_FUNCTIONS = [
    "dealrescue_config_verification_guard()", "dealrescue_item_freeze_guard()",
    "dealrescue_product_component_guard()", "dealrescue_config_delete_guard()",
    "dealrescue_require_read_committed()", "dealrescue_component_fingerprint(bigint)",
]
GUARDED_TABLES = ["recovery_product", "recovery_compatibilityconfiguration", "recovery_configurationitem"]


class EffectivePrivileges(TransactionTestCase):
    runtime = property(lambda self: settings.DEALRESCUE_RUNTIME_ROLE)

    def attempt(self, sql, params=None):
        with runtime_connect() as conn:
            try:
                with conn.transaction(force_rollback=True):
                    conn.execute(sql, params)
            except psycopg.Error as exc:
                return exc
        return None

    def query(self, sql, params=None):
        with connection.cursor() as cur:
            cur.execute(sql, params or [])
            return cur.fetchall()

    def test_reachable_roles_are_only_self_and_read_all_settings(self):
        rows = self.query(
            "SELECT r.rolname FROM pg_roles r WHERE r.rolname <> %s AND (pg_has_role(%s, r.oid, 'MEMBER') "
            "OR pg_has_role(%s, r.oid, 'USAGE') OR pg_has_role(%s, r.oid, 'SET')) ORDER BY 1",
            [self.runtime] * 4)
        self.assertEqual([r[0] for r in rows], ["pg_read_all_settings"])

    def test_no_reachable_role_has_elevated_attributes(self):
        rows = self.query(
            "SELECT r.rolname FROM pg_roles r WHERE (pg_has_role(%s, r.oid, 'USAGE') OR pg_has_role(%s, r.oid, 'SET')) "
            "AND (r.rolsuper OR r.rolcreaterole OR r.rolcreatedb OR r.rolreplication OR r.rolbypassrls)",
            [self.runtime] * 2)
        self.assertEqual(rows, [])

    def test_no_parameter_privileges(self):
        for param in ("session_replication_role", "default_transaction_isolation", "search_path_unused_probe"):
            with self.subTest(param=param):
                if param.endswith("_probe"):
                    continue
                rows = self.query("SELECT has_parameter_privilege(%s, %s, 'ALTER SYSTEM')", [self.runtime, param])
                self.assertFalse(rows[0][0])
        self.assertFalse(self.query("SELECT has_parameter_privilege(%s, 'session_replication_role', 'SET')",
                                    [self.runtime])[0][0])
        self.assertEqual(self.query("SELECT count(*) FROM pg_parameter_acl")[0][0], 0)

    def test_session_replication_role_denied(self):
        for value in ("replica", "local"):
            with self.subTest(value=value):
                self.assertIsInstance(self.attempt("SET session_replication_role = %s" % value), DENIED)
                self.assertIsInstance(self.attempt("SET LOCAL session_replication_role = %s" % value), DENIED)

    def test_set_role_to_any_maintenance_authority_denied(self):
        targets = [r[0] for r in self.query("SELECT rolname FROM pg_roles WHERE rolname LIKE 'dealrescue_%%_owner' "
                                            "OR rolsuper ORDER BY 1")]
        self.assertIn(settings.DEALRESCUE_OWNER_ROLE, targets)
        for role in targets:
            for sql in ('SET ROLE "%s"' % role, 'SET SESSION AUTHORIZATION "%s"' % role):
                with self.subTest(sql=sql):
                    self.assertIsInstance(self.attempt(sql), DENIED)

    def test_truncate_and_trigger_disabling_denied(self):
        for table in GUARDED_TABLES:
            trigger = {"recovery_product": "dealrescue_product_component",
                       "recovery_compatibilityconfiguration": "dealrescue_config_verification",
                       "recovery_configurationitem": "dealrescue_item_freeze"}[table]
            for sql in ("TRUNCATE %s CASCADE" % table, "ALTER TABLE %s DISABLE TRIGGER ALL" % table,
                        "ALTER TABLE %s DISABLE TRIGGER USER" % table,
                        "ALTER TABLE %s DISABLE TRIGGER %s" % (table, trigger),
                        "ALTER TABLE %s ENABLE REPLICA TRIGGER %s" % (table, trigger)):
                with self.subTest(sql=sql):
                    self.assertIsInstance(self.attempt(sql), DENIED)

    def test_every_guard_function_replacement_and_ownership_change_denied(self):
        for fn in GUARD_FUNCTIONS:
            name = fn.split("(")[0]
            with self.subTest(function=fn):
                self.assertIsInstance(self.attempt(
                    "CREATE OR REPLACE FUNCTION %s() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RETURN NEW; END $$"
                    % name if fn.endswith("()") else
                    "CREATE OR REPLACE FUNCTION %s RETURNS text LANGUAGE sql AS $$ SELECT 'x' $$" % fn), DENIED)
                self.assertIsInstance(self.attempt("ALTER FUNCTION %s OWNER TO CURRENT_USER" % fn), DENIED)
                self.assertIsInstance(self.attempt("DROP FUNCTION %s CASCADE" % fn), DENIED)

    def test_ownership_changes_denied(self):
        for sql in ["ALTER TABLE %s OWNER TO CURRENT_USER" % t for t in GUARDED_TABLES] + [
                "ALTER DATABASE %s OWNER TO CURRENT_USER" % connection.settings_dict["NAME"],
                "ALTER SCHEMA public OWNER TO CURRENT_USER",
                "REASSIGN OWNED BY %s TO CURRENT_USER" % settings.DEALRESCUE_OWNER_ROLE]:
            with self.subTest(sql=sql):
                self.assertIsInstance(self.attempt(sql), DENIED)

    def test_every_dealrescue_trigger_is_enabled_and_owner_owned(self):
        rows = self.query("SELECT tgname, tgenabled, pg_get_userbyid(c.relowner) FROM pg_trigger t JOIN pg_class c "
                          "ON c.oid = t.tgrelid WHERE tgname LIKE '%%dealrescue%%' ORDER BY 1")
        # Corrected count (integrity cycle, migration 0022): 7 M1 triggers plus the 4 inventory ownership
        # triggers (inventory_holds_dealrescue_{inventory,line,reservation}, inventory_identity_dealrescue).
        self.assertEqual(len(rows), 11)
        for name, enabled, owner in rows:
            with self.subTest(trigger=name):
                self.assertEqual((enabled, owner), ("O", settings.DEALRESCUE_OWNER_ROLE))

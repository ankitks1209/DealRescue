"""Reverse-migration qualification (M2 entry requirement).

Runs only inside the designated disposable test database
(dealrescue_test_run, created and destroyed by the guarded backend). The
recovery app is migrated back step by step to zero and then forward again,
with each intermediate trigger/function state checked. It never touches dev,
demo or the permanent dealrescue_test database.
"""
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase

from recovery.db_guard import DISPOSABLE_TEST_DB_NAME


def leaf():
    executor = MigrationExecutor(connection)
    return [key for key in executor.loader.graph.leaf_nodes() if key[0] == "recovery"][0]


def migrate_to(target):
    executor = MigrationExecutor(connection)
    executor.loader.build_graph()
    executor.migrate([("recovery", None if target == "zero" else target)])


def triggers():
    with connection.cursor() as cur:
        cur.execute("SELECT tgname FROM pg_trigger WHERE tgname LIKE 'dealrescue_%' "
                    "OR tgname LIKE 'a_dealrescue_%' ORDER BY 1")
        return [r[0] for r in cur.fetchall()]


def function_source(name):
    with connection.cursor() as cur:
        cur.execute("SELECT prosrc FROM pg_proc WHERE proname = %s", [name])
        row = cur.fetchone()
        return row[0] if row else None


def tables():
    with connection.cursor() as cur:
        cur.execute("SELECT tablename FROM pg_tables WHERE tablename LIKE 'recovery_%' ORDER BY 1")
        return [r[0] for r in cur.fetchall()]


def trigger_columns(name):
    """The UPDATE OF column list of a trigger, as text."""
    with connection.cursor() as cur:
        cur.execute("SELECT substring(pg_get_triggerdef(oid) from 'UPDATE OF (.*) ON ') FROM pg_trigger "
                    "WHERE tgname = %s", [name])
        return cur.fetchone()[0]


class ReverseMigrationQualification(TransactionTestCase):
    def assert_0016_state(self):
        for column in ("manufacturer", "hardware_model", "part_number"):
            self.assertIn(column, columns("recovery_product"))
        self.assertIn("p.manufacturer", function_source("dealrescue_component_fingerprint"))
        self.assertIn("issued quotation", function_source("dealrescue_product_component_guard"))
        self.assertIn("cannot decrease", function_source("dealrescue_config_verification_guard"))
        self.assertIn("hardware provenance", function_source("dealrescue_config_verification_guard"))
        self.assertIn("NEW.is_synthetic", function_source("dealrescue_require_read_committed"))
        expected = "id, sku, role, is_optional, is_synthetic, manufacturer, hardware_model, part_number, attributes"
        self.assertEqual(trigger_columns("dealrescue_product_component"), expected)
        self.assertEqual(trigger_columns("a_dealrescue_rc_product"), expected)

    def test_runs_only_in_disposable_database(self):
        self.assertEqual(connection.settings_dict["NAME"], DISPOSABLE_TEST_DB_NAME)

    def test_reverse_to_zero_and_forward_reconstruction(self):
        self.assertEqual(connection.settings_dict["NAME"], DISPOSABLE_TEST_DB_NAME)
        head = leaf()[1]
        full_triggers = triggers()
        self.assertIn("dealrescue_product_component", full_triggers)
        self.assertIn("dealrescue_config_delete", full_triggers)
        self.assertIn("a_dealrescue_rc_item", full_triggers)
        self.assertEqual(runtime_privileges(), (True, False))
        self.assert_0016_state()

        # 0016 reversed: provenance columns dropped; 0013 fingerprint and verification,
        # 0015 product/isolation guards and the old product trigger column lists restored.
        migrate_to("0015_component_text_comparison")
        self.assertEqual(triggers(), full_triggers)
        for column in ("manufacturer", "hardware_model", "part_number"):
            self.assertNotIn(column, columns("recovery_product"))
        self.assertNotIn("manufacturer", function_source("dealrescue_component_fingerprint"))
        self.assertNotIn("issued quotation", function_source("dealrescue_product_component_guard"))
        self.assertNotIn("cannot decrease", function_source("dealrescue_config_verification_guard"))
        self.assertIn("different component state", function_source("dealrescue_config_verification_guard"))
        self.assertNotIn("is_synthetic", function_source("dealrescue_require_read_committed"))
        self.assertEqual(trigger_columns("dealrescue_product_component"), "id, sku, role, is_optional, attributes")
        self.assertEqual(trigger_columns("a_dealrescue_rc_product"), "id, sku, role, is_optional, attributes")
        self.assertIn("attributes::text", function_source("dealrescue_product_component_guard"))
        self.assertIn("attributes::text", function_source("dealrescue_require_read_committed"))

        # 0015 reversed: jsonb equality restored in both guards; triggers unchanged.
        migrate_to("0014_require_read_committed")
        self.assertNotIn("attributes::text", function_source("dealrescue_product_component_guard"))
        self.assertIn("NEW.attributes IS DISTINCT FROM OLD.attributes",
                      function_source("dealrescue_require_read_committed"))
        self.assertIn("primary key", function_source("dealrescue_product_component_guard"))
        self.assertEqual(triggers(), full_triggers)

        # 0014 reversed: READ COMMITTED guard triggers and function removed.
        migrate_to("0013_evidence_fingerprint_binding")
        self.assertFalse([t for t in triggers() if t.startswith("a_dealrescue_rc_")])
        self.assertIsNone(function_source("dealrescue_require_read_committed"))
        self.assertIn("different component state", function_source("dealrescue_config_verification_guard"))

        # 0013 reversed: fingerprint function removed; 0009 verification restored.
        migrate_to("0012_evidence_fingerprint_field")
        self.assertIsNone(function_source("dealrescue_component_fingerprint"))
        self.assertNotIn("different component state", function_source("dealrescue_config_verification_guard"))
        self.assertIn("FOR SHARE OF i, p", function_source("dealrescue_config_verification_guard"))

        # 0012 reversed: fingerprint column removed.
        migrate_to("0011_item_parent_must_exist")
        self.assertNotIn("verified_component_fingerprint", columns("recovery_compatibilityconfiguration"))

        # 0011 reversed: 0004 item freeze (no parent-existence rule).
        migrate_to("0010_runtime_role_privileges")
        self.assertNotIn("does not exist or is not committed", function_source("dealrescue_item_freeze_guard"))
        self.assertEqual(runtime_privileges(), (True, False))

        # 0010 reversed: runtime role loses its grants (ownership unchanged).
        migrate_to("0009_identity_and_verification_locking")
        self.assertEqual(runtime_privileges(), (False, False))
        self.assertEqual(table_owners(), {connection.settings_dict["USER"]})

        # 0009 reversed: 0007 product guard (no delete/PK rules), no config delete guard,
        # verification without component locking.
        migrate_to("0008_m2_recovery_workflow")
        self.assertNotIn("dealrescue_config_delete", triggers())
        self.assertNotIn("primary key", function_source("dealrescue_product_component_guard"))
        self.assertNotIn("FOR SHARE OF i, p", function_source("dealrescue_config_verification_guard"))
        self.assertIn("mandatory", function_source("dealrescue_config_verification_guard"))

        # 0008 reversed: M2 tables removed, catalogue tables kept.
        migrate_to("0007_core_roles")
        self.assertNotIn("recovery_deal", tables())
        self.assertIn("recovery_product", tables())

        # 0007 reversed: 0004 product guard and trigger restored.
        migrate_to("0006_verification_rejects_unresolved_items")
        self.assertIn("dealrescue_product_sku", triggers())
        self.assertNotIn("dealrescue_product_component", triggers())
        self.assertIsNone(function_source("dealrescue_product_component_guard"))
        self.assertIn("LEFT JOIN", function_source("dealrescue_config_verification_guard"))
        self.assertNotIn("mandatory", function_source("dealrescue_config_verification_guard"))

        # 0006 reversed: 0004 verification function (INNER JOIN) restored.
        migrate_to("0005_product_sku_charset")
        self.assertNotIn("LEFT JOIN", function_source("dealrescue_config_verification_guard"))

        # 0004 reversed: no DealRescue triggers or functions remain.
        migrate_to("0003_compat_evidence_constraint")
        self.assertEqual(triggers(), [])
        self.assertIsNone(function_source("dealrescue_config_verification_guard"))

        migrate_to("zero")
        self.assertEqual(tables(), [])

        # Forward reconstruction to the current head.
        migrate_to(head)
        self.assertEqual(triggers(), full_triggers)
        self.assertIn("mandatory", function_source("dealrescue_config_verification_guard"))
        self.assertIn("FOR SHARE OF i, p", function_source("dealrescue_config_verification_guard"))
        self.assertIn("primary key", function_source("dealrescue_product_component_guard"))
        self.assertIn("does not exist or is not committed", function_source("dealrescue_item_freeze_guard"))
        self.assertIn("different component state", function_source("dealrescue_config_verification_guard"))
        self.assertIsNotNone(function_source("dealrescue_component_fingerprint"))
        self.assertIsNotNone(function_source("dealrescue_require_read_committed"))
        self.assert_0016_state()
        self.assertIn("verified_component_fingerprint", columns("recovery_compatibilityconfiguration"))
        self.assertIn("recovery_product", tables())
        self.assertIn("recovery_deal", tables())
        self.assertEqual(runtime_privileges(), (True, False))
        self.assertEqual(table_owners(), {connection.settings_dict["USER"]})


def columns(table):
    with connection.cursor() as cur:
        cur.execute("SELECT column_name FROM information_schema.columns WHERE table_name = %s", [table])
        return {r[0] for r in cur.fetchall()}


def runtime_privileges():
    """(runtime can DELETE from recovery_product, runtime can TRUNCATE it)."""
    from django.conf import settings

    with connection.cursor() as cur:
        cur.execute("SELECT has_table_privilege(%s, 'recovery_product', 'DELETE'), "
                    "has_table_privilege(%s, 'recovery_product', 'TRUNCATE')",
                    [settings.DEALRESCUE_RUNTIME_ROLE] * 2)
        return tuple(cur.fetchone())


def table_owners():
    with connection.cursor() as cur:
        cur.execute("SELECT DISTINCT pg_get_userbyid(relowner) FROM pg_class c JOIN pg_namespace n "
                    "ON n.oid = c.relnamespace WHERE n.nspname = 'public' AND relkind = 'r'")
        return {r[0] for r in cur.fetchall()}

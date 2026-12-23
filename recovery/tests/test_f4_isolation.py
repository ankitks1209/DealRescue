"""F4: integrity guards must not depend on the caller's isolation level.

Under REPEATABLE READ a trigger reads the transaction's start snapshot, so a
catalogue change can commit after waiting on a lock while its guard still
sees the configuration as unverified (stale snapshot). The supported
contract is READ COMMITTED for every integrity-sensitive mutation; anything
else is refused by the database itself, for any client.

Connections here are raw psycopg connections with the RUNTIME role (direct
SQL, no Django), on the disposable test database. Two connections per race,
deterministic ordering via pg_stat_activity lock waits, bounded timeouts.
"""
import threading
import time

import psycopg
from django.conf import settings
from django.db import connection
from django.test import TransactionTestCase

from recovery import seeding
from recovery.models import CompatibilityConfiguration, ConfigStatus
from recovery.tests.helpers import complete_coverage

KEY = "CASE-1:1|CPU-A1:1|MB-A1:1|PSU-1:1|RAM-16:1|SSD-512:1"
REFUSED = (psycopg.errors.CheckViolation, psycopg.errors.SerializationFailure,
           psycopg.errors.InvalidTransactionState, psycopg.errors.FeatureNotSupported)


def runtime_conn(isolation):
    db = settings.DATABASES["default"]
    conn = psycopg.connect(host=db["HOST"], port=db["PORT"], user=settings.DEALRESCUE_RUNTIME_DB["USER"],
                           password=settings.DEALRESCUE_RUNTIME_DB["PASSWORD"],
                           dbname=connection.settings_dict["NAME"], autocommit=True)
    conn.execute("BEGIN ISOLATION LEVEL %s" % isolation)
    return conn


def lock_waiters():
    # pg_locks is visible across roles; pg_stat_activity.wait_event of another
    # role's session is hidden without pg_read_all_stats.
    with connection.cursor() as cur:
        cur.execute("SELECT count(*) FROM pg_locks l JOIN pg_database d ON d.oid = l.database "
                    "WHERE NOT l.granted AND d.datname = current_database()")
        n = cur.fetchone()[0]
        if n:
            return n
        cur.execute("SELECT count(*) FROM pg_locks WHERE NOT granted AND locktype = 'transactionid'")
        return cur.fetchone()[0]


def wait_for_waiter(timeout=10):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if lock_waiters():
            return True
        time.sleep(0.02)
    return False


class Base(TransactionTestCase):
    def setUp(self):
        seeding.load_all()
        self.cfg = CompatibilityConfiguration.objects.get(canonical_key=KEY)
        self.fp = self.cfg.current_component_fingerprint()

    def verify_sql(self):
        import json

        return ("UPDATE recovery_compatibilityconfiguration SET status='verified', evidence_reference='TEST-ONLY', "
                "evidence_revision=1, verified_by='test-suite', verified_at=now(), coverage=%s::jsonb, "
                "verified_component_key=canonical_key, verified_component_fingerprint=%s WHERE id=%s",
                [json.dumps(complete_coverage()), self.fp, self.cfg.pk])

    def committed_state_is_consistent(self):
        for cfg in CompatibilityConfiguration.objects.filter(status=ConfigStatus.VERIFIED):
            self.assertEqual(cfg.verification_problems(), [], "stale mutation committed against verified evidence")


class StaleSnapshotUnderRepeatableRead(Base):
    """Reproduction: change transaction takes its snapshot first, then waits
    for a verification to commit, then runs its guard on the stale snapshot."""

    def race(self, change_sql, params=()):
        changer = runtime_conn("REPEATABLE READ")
        verifier = runtime_conn("READ COMMITTED")
        result = {}
        t = None
        try:
            changer.execute("SELECT 1 FROM recovery_product LIMIT 1")  # snapshot taken now
            sql, vparams = self.verify_sql()
            verifier.execute(sql, vparams)  # verification holds locks, not yet committed

            def change():
                try:
                    changer.execute(change_sql, params)
                    changer.execute("COMMIT")
                    result["committed"] = True
                except psycopg.Error as exc:
                    result["error"] = exc
                    changer.execute("ROLLBACK")

            t = threading.Thread(target=change)
            t.start()
            result["blocked"] = wait_for_waiter()
            verifier.execute("COMMIT")
            t.join(15)
            self.assertFalse(t.is_alive(), "change transaction did not finish")
        finally:
            verifier.close()  # rolls back if still open
            if t is not None:
                t.join(15)
            changer.close()
        # Either the change waited on the verification (the race really
        # happened) or it was refused before it could wait.
        self.assertTrue(result.get("blocked") or "error" in result,
                        "change transaction neither waited on the verification nor was refused")
        return result

    def test_role_change(self):
        result = self.race("UPDATE recovery_product SET role='monitor' WHERE sku='SSD-512'")
        self.assertIsInstance(result.get("error"), REFUSED, "stale-snapshot role change committed")
        self.committed_state_is_consistent()

    def test_attribute_change(self):
        result = self.race("UPDATE recovery_product SET attributes = attributes || '{\"socket\": \"X\"}' "
                           "WHERE sku='CPU-A1'")
        self.assertIsInstance(result.get("error"), REFUSED, "stale-snapshot attribute change committed")
        self.committed_state_is_consistent()

    def test_item_insertion(self):
        result = self.race("INSERT INTO recovery_configurationitem (configuration_id, product_id, quantity) "
                           "SELECT %s, id, 1 FROM recovery_product WHERE sku='SSD-1T'", [self.cfg.pk])
        self.assertIsInstance(result.get("error"), REFUSED, "stale-snapshot item insertion committed")
        self.committed_state_is_consistent()


class IsolationContract(Base):
    def run_alone(self, isolation, sql, params=()):
        conn = runtime_conn(isolation)
        try:
            conn.execute(sql, params)
            conn.execute("ROLLBACK")  # never keep anything
            return None
        except psycopg.Error as exc:
            conn.execute("ROLLBACK")
            return exc
        finally:
            conn.close()

    SENSITIVE = {
        "item insert": ("INSERT INTO recovery_configurationitem (configuration_id, product_id, quantity) "
                        "SELECT {cfg}, id, 1 FROM recovery_product WHERE sku='SSD-1T'"),
        "item quantity": "UPDATE recovery_configurationitem SET quantity = 2 WHERE configuration_id = {cfg} "
                         "AND product_id = (SELECT id FROM recovery_product WHERE sku='SSD-512')",
        "item delete": "DELETE FROM recovery_configurationitem WHERE configuration_id = {cfg} "
                       "AND product_id = (SELECT id FROM recovery_product WHERE sku='SSD-512')",
        "product role": "UPDATE recovery_product SET role='gpu' WHERE sku='SSD-512'",
        "product attributes": "UPDATE recovery_product SET attributes = attributes || '{{\"note\": 1}}' "
                              "WHERE sku='CPU-A1'",
    }

    def test_unsupported_isolation_levels_refused_for_sensitive_mutations(self):
        for isolation in ("REPEATABLE READ", "SERIALIZABLE"):
            for name, sql in self.SENSITIVE.items():
                with self.subTest(isolation=isolation, mutation=name):
                    exc = self.run_alone(isolation, sql.format(cfg=self.cfg.pk))
                    self.assertIsInstance(exc, psycopg.errors.InvalidTransactionState, repr(exc))
        sql, params = self.verify_sql()
        for isolation in ("REPEATABLE READ", "SERIALIZABLE"):
            with self.subTest(isolation=isolation, mutation="verification"):
                self.assertIsInstance(self.run_alone(isolation, sql, params), psycopg.errors.InvalidTransactionState)

    def test_read_committed_supported(self):
        for name, sql in self.SENSITIVE.items():
            with self.subTest(mutation=name):
                self.assertIsNone(self.run_alone("READ COMMITTED", sql.format(cfg=self.cfg.pk)))
        sql, params = self.verify_sql()
        self.assertIsNone(self.run_alone("READ COMMITTED", sql, params))

    def test_non_integrity_writes_allowed_at_any_level(self):
        for isolation in ("REPEATABLE READ", "SERIALIZABLE"):
            with self.subTest(isolation=isolation):
                self.assertIsNone(self.run_alone(
                    isolation, "UPDATE recovery_product SET net_unit_price_paise = net_unit_price_paise + 1 "
                               "WHERE sku='CPU-A1'"))
                self.assertIsNone(self.run_alone(
                    isolation, "UPDATE recovery_inventory SET on_hand = on_hand + 1 WHERE product_id = "
                               "(SELECT id FROM recovery_product WHERE sku='CPU-A1')"))

    def test_application_connections_are_read_committed(self):
        with connection.cursor() as cur:
            cur.execute("SHOW transaction_isolation")
            self.assertEqual(cur.fetchone()[0], "read committed")

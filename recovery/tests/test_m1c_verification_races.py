"""M1-L closure: verification versus concurrent catalogue changes.

Each case runs two real PostgreSQL connections (one per thread):
  * verify_first: thread V verifies configuration A512 and holds its
    transaction open at a gate; thread C then attempts the change.
  * change_first: thread C makes the change and holds its transaction open;
    thread V then verifies.
The holder is released once the other thread is waiting on a lock, or after
a bounded wait if it never blocks. Whichever order, the committed state must
never contain a verified configuration whose binding, roles or attributes are
stale (checked with the Python mirror of the rules). Exactly one side may
win; the loser fails with IntegrityError (check_violation) or
OperationalError (serialization_failure / deadlock).
"""
import json
import threading
import time

from django.db import IntegrityError, OperationalError, connection, transaction
from django.test import TransactionTestCase

from recovery import seeding
from recovery.models import CompatibilityConfiguration, ConfigStatus, ConfigurationItem, Product
from recovery.tests.helpers import mark_verified_for_test
from recovery.tests.test_m2_concurrency import Gate, Runner

KEY_A512 = "CASE-1:1|CPU-A1:1|MB-A1:1|PSU-1:1|RAM-16:1|SSD-512:1"


def _raw_reinsert_ssd512():
    with connection.cursor() as cur:
        cur.execute("SELECT * FROM recovery_product WHERE sku = 'SSD-512'")
        cols = [c.name for c in cur.description]
        row = dict(zip(cols, cur.fetchone()))
        cur.execute("DELETE FROM recovery_product WHERE id = %s", [row["id"]])
        row["sku"] = "SSD-512R"
        cur.execute("INSERT INTO recovery_product (%s) VALUES (%s)" % (", ".join(cols), ", ".join(["%s"] * len(cols))),
                    [json.dumps(row[c]) if c == "attributes" else row[c] for c in cols])


CHANGES = {
    "sku": lambda: Product.objects.filter(sku="SSD-512").update(sku="SSD-512B"),
    "role": lambda: Product.objects.filter(sku="SSD-512").update(role="monitor"),
    "attributes": lambda: Product.objects.filter(sku="CPU-A1").update(
        attributes={"socket": "SYN-SOCKET-1", "integrated_graphics": False, "cooler_included": True}),
    "optional_flag": lambda: Product.objects.filter(sku="RAM-16").update(is_optional=True),
    "quantity": lambda: ConfigurationItem.objects.filter(
        configuration__canonical_key=KEY_A512, product__sku="SSD-512").update(quantity=2),
    "replacement": lambda: ConfigurationItem.objects.filter(
        configuration__canonical_key=KEY_A512, product__sku="SSD-512").update(
        product=Product.objects.get(sku="SSD-1T")),
    "delete_reinsert": _raw_reinsert_ssd512,
}

EXPECTED_LOSER_ERRORS = (IntegrityError, OperationalError)


def _wait_blocked_or_done(thread, timeout=5.0):
    """True if some backend waits on a lock; False if the thread simply finished."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not thread.is_alive():
            return False
        with connection.cursor() as cur:
            cur.execute("SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
                        "AND wait_event_type = 'Lock'")
            if cur.fetchone()[0]:
                return True
        time.sleep(0.02)
    return False


class VerificationRaces(TransactionTestCase):
    def setUp(self):
        seeding.load_all()
        self.cfg_pk = CompatibilityConfiguration.objects.get(canonical_key=KEY_A512).pk

    def verify(self):
        mark_verified_for_test(CompatibilityConfiguration.objects.get(pk=self.cfg_pk))

    def run_case(self, change, first):
        gate_name = "first"
        gate = Gate(gate_name)
        run = Runner()

        def holder(fn):
            def body():
                with transaction.atomic():
                    fn()
                    gate("hold")
            return body

        def plain(fn):
            def body():
                with transaction.atomic():
                    fn()
            return body

        first_fn, second_fn = (self.verify, change) if first == "verify" else (change, self.verify)
        t1 = run.start(gate_name, holder(first_fn))
        self.assertTrue(gate.reached.wait(10), "first transaction never reached its gate")
        t2 = run.start("second", plain(second_fn))
        blocked = _wait_blocked_or_done(t2)
        gate.release.set()
        run.join()
        for name, exc in run.errors.items():
            self.assertIsInstance(exc, EXPECTED_LOSER_ERRORS, "%s raised %r" % (name, exc))
        self.assertLessEqual(len(run.errors), 1, run.errors)
        # Committed-state invariant: no stale verification survives.
        verified = list(CompatibilityConfiguration.objects.filter(status=ConfigStatus.VERIFIED))
        for cfg in verified:
            self.assertEqual(cfg.verification_problems(), [], "stale verification committed (blocked=%s)" % blocked)
        loser = {k: type(v).__name__ for k, v in run.errors.items()}
        print("RACE %-16s %-6s first: second_blocked=%s verified_after=%d loser=%s"
              % (self._testMethodName[5:], first, blocked,
                 len(verified), loser or "none"))
        # The guards serialize these operations: the second transaction must
        # have waited on a lock, not merely run before or after the first.
        self.assertTrue(blocked, "second transaction never blocked")
        return run, blocked


def _make(name, first):
    def test(self):
        self.run_case(CHANGES[name], first)
    test.__name__ = "test_%s_%s_first" % (name, first)
    return test


for _name in CHANGES:
    for _first in ("verify", "change"):
        setattr(VerificationRaces, "test_%s_%s_first" % (_name, _first), _make(_name, _first))

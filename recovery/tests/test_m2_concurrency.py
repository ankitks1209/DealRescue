"""M2: concurrency on real PostgreSQL connections (one per thread).

Deterministic synchronization: a named checkpoint pauses thread A while it
holds its locks; the test waits until PostgreSQL reports thread B waiting on
a lock (pg_stat_activity.wait_event_type = 'Lock'), then releases A. No
sleep-based ordering. Each test asserts the two threads used different
backend PIDs.
"""
import threading
import time

from django.db import connection, connections
from django.test import TransactionTestCase

from recovery.models import AttemptState, Customer, Deal, DealStatus, EscalationCase, RecoveryAttempt
from recovery.providers.simulated import SimulatedTransport
from recovery.services import _hooks, dispatch, escalation
from recovery.tests.helpers import DAY, M2_NOW, SECOND, m2_deal

NOW = M2_NOW
EVIDENCE = "TEST-ONLY customer STOP"


class Gate:
    def __init__(self, thread_name):
        self.thread_name = thread_name
        self.reached = threading.Event()
        self.release = threading.Event()

    def __call__(self, name):
        if threading.current_thread().name == self.thread_name:
            self.reached.set()
            if not self.release.wait(30):
                raise RuntimeError("gate never released")


class Runner:
    def __init__(self):
        self.results, self.errors, self.pids, self.threads = {}, {}, {}, []

    def start(self, name, fn):
        def target():
            try:
                with connection.cursor() as cur:
                    cur.execute("SELECT pg_backend_pid()")
                    self.pids[name] = cur.fetchone()[0]
                self.results[name] = fn()
            except BaseException as exc:  # noqa: BLE001
                self.errors[name] = exc
            finally:
                connections.close_all()

        t = threading.Thread(target=target, name=name)
        t.start()
        self.threads.append(t)
        return t

    def join(self):
        for t in self.threads:
            t.join(30)
            assert not t.is_alive(), "thread did not finish"


def wait_for_lock_waiter(timeout=10):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with connection.cursor() as cur:
            cur.execute("SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
                        "AND wait_event_type = 'Lock'")
            if cur.fetchone()[0] >= 1:
                return
        time.sleep(0.02)
    raise AssertionError("second transaction never waited on a lock")


class Base(TransactionTestCase):
    def race(self, first_name, first_fn, hook, second_name, second_fn):
        gate, run = Gate(first_name), Runner()
        with _hooks.installed(**{hook: gate}):
            run.start(first_name, first_fn)
            self.assertTrue(gate.reached.wait(10), "first thread never reached %s" % hook)
            run.start(second_name, second_fn)
            wait_for_lock_waiter()
            gate.release.set()
            run.join()
        self.assertEqual(run.errors, {})
        self.assertNotEqual(run.pids[first_name], run.pids[second_name])
        return run.results


class CompetingWorkers(Base):
    def test_two_workers_claim_each_deal_exactly_once(self):
        for i in range(3):
            m2_deal(NOW - DAY - i * SECOND)
        claim = lambda: [a.pk for a in dispatch.claim_due_deals(now=NOW)]  # noqa: E731
        results = self.race("worker-A", claim, "claim.control_locked", "worker-B", claim)
        self.assertEqual(len(results["worker-A"]), 3)
        self.assertEqual(results["worker-B"], [])
        self.assertEqual(RecoveryAttempt.objects.values("deal").distinct().count(), 3)
        self.assertEqual(RecoveryAttempt.objects.count(), 3)

    def test_two_workers_send_each_authorized_attempt_once(self):
        m2_deal(NOW - DAY)
        dispatch.claim_due_deals(now=NOW)
        t = SimulatedTransport()
        send = lambda: dispatch.dispatch_authorized(t, now=NOW)  # noqa: E731
        self.race("sender-A", send, "send.marked_sending", "sender-B", send)
        self.assertEqual(len(t.sent), 1)


class OptOutVersusAuthorization(Base):
    def test_opt_out_commits_first_no_authorization(self):
        deal = m2_deal(NOW - DAY)
        self.race("optout", lambda: dispatch.record_opt_out(deal.customer_id, source="customer_event",
                                                            evidence_ref=EVIDENCE, now=NOW),
                  "optout.customer_locked",
                  "worker", lambda: dispatch.claim_due_deals(now=NOW))
        self.assertFalse(RecoveryAttempt.objects.exists())
        self.assertEqual(Deal.objects.get(pk=deal.pk).status, DealStatus.OPTED_OUT)

    def test_authorization_commits_first_then_opt_out_cancels_before_send(self):
        deal = m2_deal(NOW - DAY)
        self.race("worker", lambda: dispatch.claim_due_deals(now=NOW), "claim.customer_locked",
                  "optout", lambda: dispatch.record_opt_out(deal.customer_id, source="customer_event",
                                                            evidence_ref=EVIDENCE, now=NOW))
        self.assertEqual(RecoveryAttempt.objects.get(deal=deal).state, AttemptState.CANCELLED)
        t = SimulatedTransport()
        dispatch.run_cycle(transport=t, now=NOW + SECOND)
        self.assertEqual(t.sent, [])
        self.assertEqual(Deal.objects.get(pk=deal.pk).status, DealStatus.OPTED_OUT)


class OptOutVersusSendStart(Base):
    def test_send_start_commits_first_message_in_flight_then_suppressed(self):
        deal = m2_deal(NOW - DAY)
        dispatch.claim_due_deals(now=NOW)
        t = SimulatedTransport()
        self.race("sender", lambda: dispatch.dispatch_authorized(t, now=NOW), "send.marked_sending",
                  "optout", lambda: dispatch.record_opt_out(deal.customer_id, source="customer_event",
                                                            evidence_ref=EVIDENCE, now=NOW))
        # Disclosed in-flight boundary: the send had already started.
        self.assertEqual(len(t.sent), 1)
        self.assertEqual(RecoveryAttempt.objects.get(deal=deal).state, AttemptState.PROVIDER_ACCEPTED)
        self.assertIsNotNone(Customer.objects.get(pk=deal.customer_id).opted_out_at)
        self.assertEqual(Deal.objects.get(pk=deal.pk).status, DealStatus.OPTED_OUT)
        dispatch.run_cycle(transport=t, now=NOW + DAY)
        self.assertEqual(len(t.sent), 1)

    def test_opt_out_commits_first_send_never_starts(self):
        deal = m2_deal(NOW - DAY)
        dispatch.claim_due_deals(now=NOW)
        t = SimulatedTransport()
        self.race("optout", lambda: dispatch.record_opt_out(deal.customer_id, source="customer_event",
                                                            evidence_ref=EVIDENCE, now=NOW),
                  "optout.customer_locked",
                  "sender", lambda: dispatch.dispatch_authorized(t, now=NOW))
        self.assertEqual(t.sent, [])
        self.assertEqual(RecoveryAttempt.objects.get(deal=deal).state, AttemptState.CANCELLED)


class ConcurrentEscalation(Base):
    def test_duplicate_concurrent_escalations_create_one_case(self):
        deal = m2_deal(NOW - DAY)
        t = SimulatedTransport()
        esc = lambda: escalation.escalate(deal.pk, reason="customer_requested_human", source="agent_function",  # noqa
                                          transport=t, now=NOW)
        results = self.race("esc-A", esc, "escalate.deal_locked", "esc-B", esc)
        (case_a, created_a), (case_b, created_b) = results["esc-A"], results["esc-B"]
        self.assertEqual((created_a, created_b), (True, False))
        self.assertEqual(case_a.pk, case_b.pk)
        self.assertEqual(EscalationCase.objects.filter(deal=deal).count(), 1)
        self.assertEqual(t.handoffs, [case_a.pk])

    def test_escalation_versus_send_start_never_sends_after_escalation_commits(self):
        deal = m2_deal(NOW - DAY)
        dispatch.claim_due_deals(now=NOW)
        t = SimulatedTransport()
        self.race("esc", lambda: escalation.escalate(deal.pk, reason="complaint", source="agent_function",
                                                     transport=t, now=NOW),
                  "escalate.deal_locked", "sender", lambda: dispatch.dispatch_authorized(t, now=NOW))
        self.assertEqual(t.sent, [])
        self.assertEqual(RecoveryAttempt.objects.get(deal=deal).state, AttemptState.CANCELLED)

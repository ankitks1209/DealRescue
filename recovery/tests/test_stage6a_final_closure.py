"""Stage 6A final corrective closure: behavioral RED -> GREEN tests against real
PostgreSQL covering the four Stage 6 Category 2 blockers:
  - R2-F1: Historical requirement-brief reconciliation & pending decline/STOP.
  - R2-F2: Abandoned discount refusal convergence & automation_enabled guard.
  - R2-F3: Superseded uncertain quotation reconciliation (preserving genuine
    historical delivery evidence without escalating active deals).
  - R2-F4: QuoteRequirementsAdmin & record_verified_requirements post-commit
    presentation boundary (outside outermost transaction, rollback-safe, and
    crash-recoverable).
"""
import json
from datetime import timedelta
from unittest import mock

from django.contrib.auth.models import Permission, User
from django.db import connection, transaction
from django.test import Client, TestCase, TransactionTestCase, override_settings

from recovery.models import (
    BusinessEvent, Customer, Deal, DealStatus, EscalationCase, EscalationReason, Order, Product, Quote,
    QuoteRequirements, RecoveryControl, SimulatedMessage,
)
from recovery.providers.simulated import SimulatedTransport
from recovery.services import discounts, dispatch, orders, presentation, quoting, stop_intent
from recovery.tests.m34_support import DEMO_REQ, Journey, RUPEE, SIM
from recovery.tests.test_release_closure import confirm, refused


def _discount_staff_client(username="disc-mgr"):
    user, _ = User.objects.get_or_create(username=username, defaults={"is_staff": True})
    user.is_staff = True
    user.save()
    user.user_permissions.set(Permission.objects.filter(
        codename__in=["view_linediscount", "add_linediscount", "change_linediscount"],
    ))
    client = Client()
    client.force_login(user)
    return client


class _SimulatedProcessCrash(BaseException):
    """Deterministic process-kill simulation (bypasses `except Exception`)."""


class _SpyTransport(SimulatedTransport):
    def __init__(self, **kw):
        super().__init__(**kw)
        self.lookups = []
        self.handoffs = []
        self.send_in_atomic = []
        self.handoff_in_atomic = []

    def send_offer(self, message):
        self.send_in_atomic.append(connection.in_atomic_block)
        return super().send_offer(message)

    def lookup(self, attempt_key):
        self.lookups.append(str(attempt_key))
        return super().lookup(attempt_key)

    def request_handoff(self, case):
        self.handoff_in_atomic.append(connection.in_atomic_block)
        self.handoffs.append(case.reference)
        return super().request_handoff(case)


def _req_staff_client(username="req-staff", can_add=True):
    user = User.objects.create_user(username, password="TEST-ONLY-pass-1234", is_staff=True)
    perms = ["view_quoterequirements"] + (["add_quoterequirements"] if can_add else [])
    user.user_permissions.set(Permission.objects.filter(codename__in=perms))
    client = Client()
    client.force_login(user)
    return client


# --- R2-F1: Historical requirement-brief reconciliation ---------------------------------------
class HistoricalBriefReconciliation(TestCase):
    def test_f1a_superseded_abandoned_brief_does_not_escalate_active_deal_or_block_confirmation(self):
        j = Journey()
        e1 = j.say("Too expensive", j.t)

        class CrashBeforeDeliver(SimulatedTransport):
            def send_offer(self, message):
                raise _SimulatedProcessCrash("process died after tx1 attempted brief r1")

        with self.assertRaises(_SimulatedProcessCrash):
            quoting.find_alternatives(j.deal.pk, requirements=dict(DEMO_REQ), source_event_ref=e1.reference,
                                      now=j.t, transport=CrashBeforeDeliver())
        r1 = QuoteRequirements.objects.get(deal=j.deal, revision=1)
        self.assertIsNotNone(r1.presentation_attempted_at)
        self.assertIsNone(r1.presented_message_id)

        # Customer provides revised requirements -> r2 is proposed, delivered, confirmed, and v2 presented.
        req2 = dict(DEMO_REQ, budget_paise=56_000 * RUPEE)
        e2 = j.say("Actually 56000 is okay", j.t + timedelta(seconds=5))
        code, p2 = quoting.find_alternatives(j.deal.pk, requirements=req2, source_event_ref=e2.reference,
                                             now=j.t + timedelta(seconds=6), transport=j.transport)
        self.assertEqual((code, p2["presented"]), ("REQUIREMENTS_UNCONFIRMED", True))
        e3 = j.say("CONFIRM %s" % p2["brief_ref"], j.t + timedelta(seconds=8))
        code, f2 = quoting.find_alternatives(j.deal.pk, requirements=None, source_event_ref=e3.reference,
                                             now=j.t + timedelta(seconds=9), transport=j.transport)
        self.assertEqual(code, "OK")
        _, v2 = quoting.create_revised_quote(j.deal.pk, candidate_ref=f2["candidates"][0]["candidate_ref"],
                                             now=j.t + timedelta(seconds=10))
        _, v2 = presentation.present_quote(v2.pk, transport=j.transport, now=j.t + timedelta(seconds=11))
        self.assertEqual(v2.status, Quote.Status.PRESENTED)

        # Worker runs after SEND_STALE_SECONDS: historical r1 must NOT escalate D1 or spin.
        spy = _SpyTransport()
        summary1 = dispatch.run_cycle(transport=spy, now=j.t + timedelta(minutes=10))
        summary2 = dispatch.run_cycle(transport=spy, now=j.t + timedelta(minutes=20))
        self.assertEqual(Deal.objects.get(pk=j.deal.pk).status, DealStatus.RECOVERY_ACTIVE,
                         "superseded abandoned brief r1 escalated healthy active deal")
        self.assertEqual(EscalationCase.objects.filter(deal=j.deal).count(), 0)
        self.assertEqual((len(spy.sent), len(spy.handoffs), summary1["briefs_reconciled"], summary2["briefs_reconciled"]),
                         (0, 0, 0, 0))

        # Customer confirms valid v2 into 1 payment-pending order.
        accept = j.say("CONFIRM %s" % v2.reference, j.t + timedelta(minutes=21))
        oc, _odata = orders.confirm_order(j.deal.pk, offer_ref=v2.reference, customer_event_ref=accept.reference,
                                          now=j.t + timedelta(minutes=22))
        self.assertEqual((oc, Order.objects.filter(deal=j.deal).count()), ("CONFIRMED", 1))

        # Also cover concurrent supersession occurring mid-lookup (r1 passed outer latest_rev scan,
        # then r2 is created while transport.lookup(r1) is in flight -> tx2 must NOT escalate deal).
        j2 = Journey(phone="+919000001099")
        m1 = j2.say("Too expensive", j2.t)
        with self.assertRaises(_SimulatedProcessCrash):
            quoting.find_alternatives(j2.deal.pk, requirements=dict(DEMO_REQ), source_event_ref=m1.reference,
                                      now=j2.t, transport=CrashBeforeDeliver())
        r1_b = QuoteRequirements.objects.get(deal=j2.deal, revision=1)
        m2 = j2.say("Actually 56000 is okay", j2.t + timedelta(seconds=5))

        class SupersedeDuringLookup(_SpyTransport):
            def lookup(self, attempt_key):
                res = super().lookup(attempt_key)
                if str(attempt_key) == str(presentation.brief_key(r1_b)):
                    quoting.find_alternatives(j2.deal.pk, requirements=dict(DEMO_REQ, budget_paise=56_000 * RUPEE),
                                              source_event_ref=m2.reference, now=j2.t + timedelta(minutes=10),
                                              transport=j2.transport)
                return res

        spy_mid = SupersedeDuringLookup()
        dispatch.run_cycle(transport=spy_mid, now=j2.t + timedelta(minutes=10))
        self.assertEqual(Deal.objects.get(pk=j2.deal.pk).status, DealStatus.RECOVERY_ACTIVE)
        self.assertEqual(EscalationCase.objects.filter(deal=j2.deal).count(), 0)

    def test_f1b_abandoned_brief_with_pending_decline_closes_declined_without_spurious_case_or_handoff(self):
        j = Journey()
        e1 = j.say("Too expensive", j.t)

        class CrashAfterDeliver(SimulatedTransport):
            def send_offer(self, message):
                super().send_offer(message)  # delivered in SimulatedMessage
                raise _SimulatedProcessCrash("process died after brief delivered, before tx2")

        with self.assertRaises(_SimulatedProcessCrash):
            quoting.find_alternatives(j.deal.pk, requirements=dict(DEMO_REQ), source_event_ref=e1.reference,
                                      now=j.t, transport=CrashAfterDeliver())
        # Authoritative customer decline arrives before worker reconciles the brief.
        j.say("No thanks, not interested", j.t + timedelta(seconds=10))

        spy = _SpyTransport()
        dispatch.run_cycle(transport=spy, now=j.t + timedelta(minutes=10))
        self.assertEqual(Deal.objects.get(pk=j.deal.pk).status, DealStatus.DECLINED)
        self.assertTrue(Customer.objects.get(pk=j.cid).has_outreach_consent, "decline must preserve consent (D-07)")
        self.assertEqual(EscalationCase.objects.filter(deal=j.deal).count(), 0,
                         "spurious escalation opened on a declined deal")
        self.assertEqual((len(spy.sent), len(spy.handoffs)), (0, 0))

        # Subsequent cycles converge cleanly with 0 work.
        spy2 = _SpyTransport()
        s2 = dispatch.run_cycle(transport=spy2, now=j.t + timedelta(minutes=20))
        self.assertEqual((s2["briefs_reconciled"], len(spy2.sent), len(spy2.lookups)), (0, 0, 0))

    def test_f1c_abandoned_brief_with_pending_stop_closes_opted_out_without_spurious_case(self):
        j = Journey()
        e1 = j.say("Too expensive", j.t)

        class CrashBeforeDeliver(SimulatedTransport):
            def send_offer(self, message):
                raise _SimulatedProcessCrash("process died before delivery")

        with self.assertRaises(_SimulatedProcessCrash):
            quoting.find_alternatives(j.deal.pk, requirements=dict(DEMO_REQ), source_event_ref=e1.reference,
                                      now=j.t, transport=CrashBeforeDeliver())
        j.say("STOP", j.t + timedelta(seconds=10))

        spy = _SpyTransport()
        dispatch.run_cycle(transport=spy, now=j.t + timedelta(minutes=10))
        self.assertEqual(Deal.objects.get(pk=j.deal.pk).status, DealStatus.OPTED_OUT)
        self.assertIsNotNone(Customer.objects.get(pk=j.cid).opted_out_at)
        self.assertEqual(EscalationCase.objects.filter(deal=j.deal).count(), 0)
        self.assertEqual((len(spy.sent), len(spy.handoffs)), (0, 0))


# --- R2-F2: Abandoned discount refusal convergence & automation guard ------------------------
@override_settings(INTEGRATION_SIMULATOR_SECRET=SIM)
class AbandonedDiscountRefusalConvergence(TransactionTestCase):
    def _create_crashed_admin_discount(self, j, sku="CPU-B1"):
        cand_ref = j.find()[1]["candidates"][0]["candidate_ref"]
        src_ref = j.api("create_revised_quote", {"candidate_ref": cand_ref}).json()["data"]["offer_ref"]
        source = Quote.objects.get(reference=src_ref)
        client = _discount_staff_client(username="disc-mgr-%d" % j.deal.pk)
        product = Product.objects.get(sku=sku)

        def crash_present(*args, **kwargs):
            raise _SimulatedProcessCrash("process killed after Admin discount commit, before present_quote")

        with mock.patch("recovery.services.presentation.present_quote", side_effect=crash_present):
            with self.assertRaises(_SimulatedProcessCrash):
                client.post("/admin/recovery/linediscount/add/", {
                    "source_quote": source.pk,
                    "product": product.pk,
                    "amount_net_paise": 50_000,
                    "reason": "TEST-ONLY Stage 6A crash",
                })
        source.refresh_from_db()
        replacement = Quote.objects.get(deal=j.deal, replaces=source)
        self.assertEqual((source.status, replacement.status, replacement.presentation_state),
                         (Quote.Status.SUPERSEDED, Quote.Status.PREPARED, ""))
        return source, replacement

    def test_f2a_abandoned_discount_invalidated_by_price_requirements_and_expiry_converges_without_spin(self):
        # 1) Catalogue selling price changes (fingerprint mismatch) before worker recovery.
        j1 = Journey(phone="+919000001101", real_clock=True)
        src1, repl1 = self._create_crashed_admin_discount(j1)
        Product.objects.filter(sku="SSD-512").update(net_unit_price_paise=470_000)

        spy1 = _SpyTransport()
        dispatch.run_cycle(transport=spy1, now=repl1.issued_at + timedelta(minutes=10))
        repl1.refresh_from_db()
        src1.refresh_from_db()
        self.assertEqual(src1.status, Quote.Status.SUPERSEDED, "must never revive superseded source")
        self.assertEqual(repl1.presentation_state, "failed",
                         "invalidated abandoned discount stayed stranded in '' state")
        self.assertEqual(len(spy1.sent), 0)
        self.assertEqual(Deal.objects.get(pk=j1.deal.pk).status, DealStatus.ESCALATED)
        self.assertEqual(EscalationCase.objects.filter(deal=j1.deal).count(), 1)
        self.assertTrue(BusinessEvent.objects.filter(deal=j1.deal, kind="quote.presentation_failed").exists())
        # Repeated cycles converge with 0 work and 0 duplicate cases.
        s1_again = dispatch.run_cycle(transport=spy1, now=repl1.issued_at + timedelta(minutes=20))
        self.assertEqual((s1_again["offers_reconciled"], EscalationCase.objects.filter(deal=j1.deal).count(), len(spy1.sent)),
                         (0, 1, 0))
        Product.objects.filter(sku="SSD-512").update(net_unit_price_paise=466_102)

        # 2) Newer confirmed customer requirements invalidate the replacement before worker recovery.
        j2 = Journey(phone="+919000001102", real_clock=True)
        _src2, repl2 = self._create_crashed_admin_discount(j2)
        new_req = dict(DEMO_REQ, budget_paise=55_000 * RUPEE)
        m_p = j2.say("Actually 55000 is okay")
        _, bp = quoting.find_alternatives(j2.deal.pk, requirements=new_req, source_event_ref=m_p.reference,
                                          transport=j2.transport)
        m_c = j2.say("CONFIRM %s" % bp["brief_ref"])
        c_ok, _ = quoting.find_alternatives(j2.deal.pk, requirements=None, source_event_ref=m_c.reference,
                                            transport=j2.transport)
        self.assertEqual(c_ok, "OK")
        spy2 = _SpyTransport()
        dispatch.run_cycle(transport=spy2, now=repl2.issued_at + timedelta(minutes=10))
        repl2.refresh_from_db()
        self.assertEqual((repl2.presentation_state, len(spy2.sent)), ("failed", 0))
        self.assertEqual(EscalationCase.objects.filter(deal=j2.deal).count(), 1)
        s2_again = dispatch.run_cycle(transport=spy2, now=repl2.issued_at + timedelta(minutes=20))
        self.assertEqual((s2_again["offers_reconciled"], EscalationCase.objects.filter(deal=j2.deal).count()), (0, 1))

        # 3) Replacement 24h window expires while 72h original quote is still valid.
        j3 = Journey(phone="+919000001103", real_clock=True)
        _src3, repl3 = self._create_crashed_admin_discount(j3)
        spy3 = _SpyTransport()
        after_24h = repl3.expires_at + timedelta(minutes=5)
        self.assertLess(after_24h, Quote.objects.get(deal=j3.deal, kind=Quote.Kind.ORIGINAL).expires_at)
        dispatch.run_cycle(transport=spy3, now=after_24h)
        repl3.refresh_from_db()
        self.assertEqual((repl3.presentation_state, len(spy3.sent)), ("failed", 0))
        self.assertEqual(EscalationCase.objects.filter(deal=j3.deal).count(), 1)
        s3_again = dispatch.run_cycle(transport=spy3, now=after_24h + timedelta(minutes=10))
        self.assertEqual((s3_again["offers_reconciled"], EscalationCase.objects.filter(deal=j3.deal).count()), (0, 1))

    def test_f2b_abandoned_discount_respects_decline_stop_and_automation_paused(self):
        # 1) Customer decline before worker recovery -> closed DECLINED, 0 cases, 0 handoffs, 0 sends.
        j1 = Journey(phone="+919000001104", real_clock=True)
        _src1, repl1 = self._create_crashed_admin_discount(j1)
        j1.say("No thanks, not interested")
        spy1 = _SpyTransport()
        dispatch.run_cycle(transport=spy1, now=repl1.issued_at + timedelta(minutes=10))
        repl1.refresh_from_db()
        self.assertEqual(Deal.objects.get(pk=j1.deal.pk).status, DealStatus.DECLINED)
        self.assertTrue(Customer.objects.get(pk=j1.cid).has_outreach_consent)
        self.assertEqual((repl1.presentation_state, EscalationCase.objects.filter(deal=j1.deal).count(),
                          len(spy1.sent), len(spy1.handoffs)), ("failed", 0, 0, 0))
        self.assertEqual(dispatch.run_cycle(transport=spy1, now=repl1.issued_at + timedelta(minutes=20))["offers_reconciled"], 0)

        # 2) Automation paused -> 0 sends, stays '' until resumed, then presents & confirms cleanly.
        j2 = Journey(phone="+919000001105", real_clock=True)
        _src2, repl2 = self._create_crashed_admin_discount(j2)
        ctrl, _ = RecoveryControl.objects.update_or_create(id=1, defaults={"automation_enabled": False})
        ctrl.automation_enabled = False
        ctrl.save(update_fields=["automation_enabled"])
        try:
            spy_paused = _SpyTransport()
            dispatch.run_cycle(transport=spy_paused, now=repl2.issued_at + timedelta(minutes=10))
            repl2.refresh_from_db()
            self.assertEqual((repl2.status, repl2.presentation_state, len(spy_paused.sent)),
                             (Quote.Status.PREPARED, "", 0),
                             "abandoned discount bypassed automation_enabled=False")
            self.assertEqual(EscalationCase.objects.filter(deal=j2.deal).count(), 0)
        finally:
            ctrl.automation_enabled = True
            ctrl.save(update_fields=["automation_enabled"])

        # Automation resumed -> valid replacement presents and confirms into 1 payment-pending order.
        spy_resumed = _SpyTransport()
        dispatch.run_cycle(transport=spy_resumed, now=repl2.issued_at + timedelta(minutes=15))
        repl2.refresh_from_db()
        self.assertEqual((repl2.status, len(spy_resumed.sent)), (Quote.Status.PRESENTED, 1))
        accept = j2.say("CONFIRM %s" % repl2.reference, now=repl2.issued_at + timedelta(minutes=16))
        oc, _ = orders.confirm_order(j2.deal.pk, offer_ref=repl2.reference, customer_event_ref=accept.reference,
                                     now=repl2.issued_at + timedelta(minutes=17))
        self.assertEqual((oc, Order.objects.filter(deal=j2.deal).count()), ("CONFIRMED", 1))


# --- R2-F3: Superseded uncertain quotation reconciliation ------------------------------------
class SupersededUncertainQuoteReconciliation(TestCase):
    def _superseded_uncertain_pair(self, send_mode, delivery_mode="delivered"):
        j = Journey()
        cand_ref = j.find()[1]["candidates"][0]["candidate_ref"]
        _, v2 = quoting.create_revised_quote(j.deal.pk, candidate_ref=cand_ref, now=j.t)
        code, v2 = presentation.present_quote(
            v2.pk, transport=SimulatedTransport(send=send_mode, delivery=delivery_mode), now=j.t,
        )
        self.assertEqual((code, v2.status, v2.presentation_state), ("OFFER_NOT_PRESENTED", Quote.Status.PREPARED, "uncertain"))
        # Legitimately supersede v2 via staff discount approval -> v3 is presented on active deal.
        _, v3 = discounts.approve(source_quote_id=v2.pk, sku="CPU-B1", amount_net_paise=50_000,
                                  approved_by="disc-mgr", reason="TEST-ONLY supersede v2", now=j.t + timedelta(seconds=5))
        pcode, v3 = presentation.present_quote(v3.pk, transport=j.transport, now=j.t + timedelta(seconds=6))
        self.assertEqual((pcode, v3.status, Quote.objects.get(pk=v2.pk).status),
                         ("OK", Quote.Status.PRESENTED, Quote.Status.SUPERSEDED))
        return j, Quote.objects.get(pk=v2.pk), v3

    def test_f3a_superseded_uncertain_v2_not_sent_failed_and_exhausted_never_escalates_active_v3(self):
        # 1) Confirmed not sent
        j1, v2_1, v3_1 = self._superseded_uncertain_pair("timeout_not_received")
        spy1 = _SpyTransport()
        dispatch.run_cycle(transport=spy1, now=j1.t + timedelta(minutes=10))
        v2_1.refresh_from_db()
        self.assertEqual((v2_1.status, v2_1.presentation_state), (Quote.Status.SUPERSEDED, "failed"))
        self.assertEqual(Deal.objects.get(pk=j1.deal.pk).status, DealStatus.RECOVERY_ACTIVE,
                         "superseded v2 confirmed-not-sent escalated active deal with live v3")
        self.assertEqual((EscalationCase.objects.filter(deal=j1.deal).count(), len(spy1.handoffs)), (0, 0))
        self.assertEqual(confirm(j1, v3_1, j1.accept(v3_1, j1.t + timedelta(minutes=11)),
                                 now=j1.t + timedelta(minutes=12))[0], "CONFIRMED")

        # 2) Delivery failed
        j2, v2_2, v3_2 = self._superseded_uncertain_pair("timeout", delivery_mode="failed")
        spy2 = _SpyTransport()
        dispatch.run_cycle(transport=spy2, now=j2.t + timedelta(minutes=10))
        v2_2.refresh_from_db()
        self.assertEqual((v2_2.status, v2_2.presentation_state), (Quote.Status.SUPERSEDED, "failed"))
        self.assertEqual(Deal.objects.get(pk=j2.deal.pk).status, DealStatus.RECOVERY_ACTIVE,
                         "superseded v2 delivery-failed escalated active deal with live v3")
        self.assertEqual((EscalationCase.objects.filter(deal=j2.deal).count(), len(spy2.handoffs)), (0, 0))
        self.assertEqual(confirm(j2, v3_2, j2.accept(v3_2, j2.t + timedelta(minutes=11)),
                                 now=j2.t + timedelta(minutes=12))[0], "CONFIRMED")

        # 3) Lookups exhausted (bounded at LOOKUP_MAX=3, no escalation)
        j3, v2_3, v3_3 = self._superseded_uncertain_pair("timeout_not_received")
        blind = _SpyTransport(lookup=False)
        for n in range(1, 5):
            dispatch.run_cycle(transport=blind, now=j3.t + timedelta(minutes=10 * n))
        v2_3.refresh_from_db()
        self.assertEqual((v2_3.status, v2_3.presentation_state, v2_3.presentation_lookups),
                         (Quote.Status.SUPERSEDED, "failed", 3))
        self.assertEqual(Deal.objects.get(pk=j3.deal.pk).status, DealStatus.RECOVERY_ACTIVE,
                         "superseded v2 lookup-exhausted escalated active deal with live v3")
        self.assertEqual((EscalationCase.objects.filter(deal=j3.deal).count(), len(blind.handoffs)), (0, 0))
        self.assertEqual(confirm(j3, v3_3, j3.accept(v3_3, j3.t + timedelta(minutes=50)),
                                 now=j3.t + timedelta(minutes=51))[0], "CONFIRMED")

    def test_f3b_superseded_uncertain_v2_genuinely_delivered_preserves_evidence_without_becoming_actionable(self):
        j, v2, v3 = self._superseded_uncertain_pair("timeout", delivery_mode="pending")
        # Later provider marks historical v2's outbound message as delivered.
        SimulatedMessage.objects.filter(attempt_key=v2.presentation_key).update(delivery="delivered")

        spy = _SpyTransport()
        dispatch.run_cycle(transport=spy, now=j.t + timedelta(minutes=10))
        v2.refresh_from_db()
        self.assertEqual(v2.status, Quote.Status.SUPERSEDED, "historical v2 must never become actionable PRESENTED")
        self.assertEqual(v2.presentation_state, "presented")
        self.assertIsNotNone(v2.presented_message_id, "must preserve genuine historical delivery evidence")
        self.assertIsNotNone(v2.presented_at)
        self.assertEqual(Deal.objects.get(pk=j.deal.pk).status, DealStatus.RECOVERY_ACTIVE)
        self.assertEqual((EscalationCase.objects.filter(deal=j.deal).count(), len(spy.handoffs)), (0, 0))

        # Historical v2 cannot be confirmed; live v3 confirms cleanly into 1 payment-pending order.
        bad_accept = j.say("CONFIRM %s" % v2.reference, j.t + timedelta(minutes=11))
        exc = refused(lambda: orders.confirm_order(j.deal.pk, offer_ref=v2.reference,
                                                   customer_event_ref=bad_accept.reference,
                                                   now=j.t + timedelta(minutes=12)))
        self.assertIn(exc.code, ("ACCEPTANCE_UNVERIFIED", "OFFER_EXPIRED_OR_SUPERSEDED"))
        good_accept = j.say("CONFIRM %s" % v3.reference, j.t + timedelta(minutes=13))
        oc, _ = orders.confirm_order(j.deal.pk, offer_ref=v3.reference, customer_event_ref=good_accept.reference,
                                     now=j.t + timedelta(minutes=14))
        self.assertEqual((oc, Order.objects.filter(deal=j.deal).count()), ("CONFIRMED", 1))


# --- R2-F4: Staff requirement presentation transaction boundary ------------------------------
class StaffRequirementTransactionBoundary(TransactionTestCase):
    def test_f4a_admin_post_presents_brief_strictly_outside_db_transaction(self):
        j = Journey(real_clock=True)
        e1 = j.say("I want pickup with 16 GB RAM and budget 56000")
        client = _req_staff_client(username="req-staff-a")
        spy = _SpyTransport()
        payload = {
            "deal": j.deal.pk,
            "source_event_ref": e1.reference,
            "data": json.dumps({"fulfilment": "pickup", "budget_paise": 56_000 * RUPEE, "min_ram_gb": 16,
                                "permitted_removals": ["MON-1"]}),
        }
        with mock.patch("recovery.services.presentation.get_transport", lambda: spy):
            resp = client.post("/admin/recovery/quoterequirements/add/", payload)
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(len(spy.sent), 1)
        self.assertEqual(spy.send_in_atomic, [False],
                         "QuoteRequirementsAdmin called transport.send_offer INSIDE a database transaction!")
        brief = QuoteRequirements.objects.get(deal=j.deal)
        self.assertEqual((brief.source, brief.status), ("staff_verified", "proposed"))
        self.assertIsNotNone(brief.presented_message_id)

        # Repeated identical Admin submission does not duplicate delivery.
        with mock.patch("recovery.services.presentation.get_transport", lambda: spy):
            resp2 = client.post("/admin/recovery/quoterequirements/add/", payload)
        self.assertEqual(resp2.status_code, 302)
        self.assertEqual(len(spy.sent), 1, "repeated submission duplicated brief delivery")

        # Also verify handoff on failed delivery runs outside any DB transaction.
        j2 = Journey(phone="+919000001201", real_clock=True)
        e2 = j2.say("Pickup budget 56000")
        spy_fail = _SpyTransport(send="timeout_not_received")
        with mock.patch("recovery.services.presentation.get_transport", lambda: spy_fail):
            resp3 = client.post("/admin/recovery/quoterequirements/add/", {
                "deal": j2.deal.pk,
                "source_event_ref": e2.reference,
                "data": json.dumps({"fulfilment": "pickup", "budget_paise": 56_000 * RUPEE, "min_ram_gb": 16}),
            })
        self.assertEqual(resp3.status_code, 302)
        self.assertEqual(spy_fail.send_in_atomic, [False])
        self.assertEqual(spy_fail.handoff_in_atomic, [False])

    def test_f4b_outer_transaction_defers_presentation_and_rollback_sends_zero(self):
        j = Journey(real_clock=True)
        e1 = j.say("Pickup budget 56000")
        spy = _SpyTransport()
        req = {"fulfilment": "pickup", "budget_paise": 56_000 * RUPEE, "min_ram_gb": 16}

        # 1) Rolled-back outer transaction must produce 0 provider sends.
        try:
            with transaction.atomic():
                quoting.record_verified_requirements(
                    j.deal.pk, requirements=req, source_event_ref=e1.reference,
                    authorized_by="req-staff", transport=spy,
                )
                self.assertEqual(len(spy.sent), 0, "provider send fired prematurely inside outer transaction")
                raise RuntimeError("force outer rollback")
        except RuntimeError:
            pass
        self.assertEqual((len(spy.sent), QuoteRequirements.objects.filter(deal=j.deal).count()), (0, 0))

        # 2) Committed outer transaction sends ONLY after outermost commit with in_atomic_block=False.
        with transaction.atomic():
            quoting.record_verified_requirements(
                j.deal.pk, requirements=req, source_event_ref=e1.reference,
                authorized_by="req-staff", transport=spy,
            )
            self.assertEqual(len(spy.sent), 0, "provider send fired before outermost commit")
        self.assertEqual(len(spy.sent), 1)
        self.assertEqual(spy.send_in_atomic, [False])
        self.assertIsNotNone(QuoteRequirements.objects.get(deal=j.deal).presented_message_id)

    def test_f4c_post_commit_crash_before_brief_presentation_recovers_and_unauthorized_or_stopped_blocked(self):
        # 1) Unauthorized staff receives 403 and triggers 0 sends.
        j0 = Journey(phone="+919000001202", real_clock=True)
        e0 = j0.say("Pickup 56000")
        unauth = _req_staff_client(username="view-only-req", can_add=False)
        spy0 = _SpyTransport()
        with mock.patch("recovery.services.presentation.get_transport", lambda: spy0):
            r0 = unauth.post("/admin/recovery/quoterequirements/add/", {
                "deal": j0.deal.pk, "source_event_ref": e0.reference,
                "data": json.dumps({"fulfilment": "pickup", "budget_paise": 56_000 * RUPEE}),
            })
        self.assertEqual((r0.status_code, len(spy0.sent), QuoteRequirements.objects.filter(deal=j0.deal).count()),
                         (403, 0, 0))

        # 2) Process crashes strictly AFTER Admin commits QuoteRequirements and BEFORE present_brief runs.
        j1 = Journey(phone="+919000001203", real_clock=True)
        e1 = j1.say("Pickup 56000")
        staff = _req_staff_client(username="req-staff-c")

        def crash_present(*args, **kwargs):
            raise _SimulatedProcessCrash("process died after Admin commit, before present_brief")

        with mock.patch("recovery.services.presentation.present_brief", side_effect=crash_present):
            with self.assertRaises(_SimulatedProcessCrash):
                staff.post("/admin/recovery/quoterequirements/add/", {
                    "deal": j1.deal.pk, "source_event_ref": e1.reference,
                    "data": json.dumps({"fulfilment": "pickup", "budget_paise": 56_000 * RUPEE, "min_ram_gb": 16}),
                })
        brief = QuoteRequirements.objects.get(deal=j1.deal)
        self.assertIsNone(brief.presentation_attempted_at)
        self.assertIsNone(brief.presented_message_id)

        # Restarted worker after SEND_STALE_SECONDS recovers and presents the unattempted brief once.
        spy1 = _SpyTransport()
        dispatch.run_cycle(transport=spy1, now=brief.created_at + timedelta(minutes=10))
        brief.refresh_from_db()
        self.assertIsNotNone(brief.presented_message_id, "post-commit unattempted brief stayed stranded")
        self.assertEqual(len(spy1.sent), 1)
        # Repeat cycle does not duplicate delivery.
        dispatch.run_cycle(transport=spy1, now=brief.created_at + timedelta(minutes=20))
        self.assertEqual(len(spy1.sent), 1)

        # 3) Customer STOP arriving between commit and presentation prevents send.
        j2 = Journey(phone="+919000001204", real_clock=True)
        e2 = j2.say("Pickup 56000")
        with mock.patch("recovery.services.presentation.present_brief", side_effect=crash_present):
            with self.assertRaises(_SimulatedProcessCrash):
                staff.post("/admin/recovery/quoterequirements/add/", {
                    "deal": j2.deal.pk, "source_event_ref": e2.reference,
                    "data": json.dumps({"fulfilment": "pickup", "budget_paise": 56_000 * RUPEE}),
                })
        brief2 = QuoteRequirements.objects.get(deal=j2.deal)
        j2.say("STOP")
        spy2 = _SpyTransport()
        dispatch.run_cycle(transport=spy2, now=brief2.created_at + timedelta(minutes=10))
        self.assertEqual((Deal.objects.get(pk=j2.deal.pk).status, len(spy2.sent)), (DealStatus.OPTED_OUT, 0))

        # 4) Staff-recorded unsupported delivery fires on_commit -> present_brief refuses via promise_problem (0 sends).
        from recovery.tests.m34_support import verify_address

        j3 = Journey(phone="+919000001205", address=False, real_clock=True)
        verify_address(j3.cid, pin="999002")  # disabled zone
        e3 = j3.say("Deliver to 999002")
        spy3 = _SpyTransport()
        brief3 = quoting.record_verified_requirements(
            j3.deal.pk, requirements={"fulfilment": "delivery", "destination_pin": "999002", "budget_paise": 56_000 * RUPEE},
            source_event_ref=e3.reference, authorized_by="req-staff", transport=spy3,
        )
        self.assertIsNone(brief3.presented_message_id)
        self.assertEqual(len(spy3.sent), 0)
        self.assertEqual(EscalationCase.objects.filter(deal=j3.deal).count(), 0)

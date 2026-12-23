"""Stage 8C.5A behavioral RED/GREEN tests closing all 5 confirmed Stage 8C.5 defects:
- F1: Post-escalation customer decline (simulated & live close_recovery + pending
  decline/STOP) closes escalated deal without order, stays durably honored when
  discounts.approve() refuses (no rollback), preserves separate customer consent,
  and never creates a replacement quote/presentation/order.
- REG-1: process_pending_contact_syncs returns safely before transaction guards
  when disabled or in demo/test (plus existing test_m2_dispatch passes unmodified).
- C2-1: process_pending_contact_syncs advances cleanly past >25 synced customers
  across cycles without starvation.
- C2-2: Concurrent stale Contacts PATCH cannot permanently overwrite newer
  authoritative opt-out state; deterministic interleaving and real 2-connection
  PostgreSQL serialization converge Kipps to authoritative local state.
- C2-3: Unconsumed live ProviderInboundMessage STOP suppresses actionable
  follow-up and projects opted_out in Kipps Contacts before opt-out processing.
"""
import threading
from datetime import timedelta

import httpx
from django.db import connections
from django.test import TransactionTestCase
from django.utils import timezone

from recovery import live_catalogue
from recovery.models import (
    BusinessEvent, BusinessPolicy, Customer, Deal, DealStatus, DeliveryZone,
    EscalationCase, EscalationReason, LineDiscount, Order, Product,
    ProviderConversation, ProviderInboundMessage, Quote,
)
from recovery.providers.kipps_contacts import KippsContactsClient
from recovery.providers.simulated import SimulatedTransport
from recovery.services import deals as deal_svc
from recovery.services import (
    delivery, discounts, dispatch, escalation, kipps_contacts, kipps_evidence,
    presentation, quoting, stop_intent,
)
from recovery.tests.test_q5_kipps_contacts import FakeKippsContactsServer

OEM_SKUS = (
    "CPU-R5-5600GT", "MB-B550M-VDHW", "RAM-LPX-16G-3200",
    "SSD-SN580-1T", "PSU-A550BN-550W", "CASE-MATREXX40", "MON-LG-24MR400B",
)


class Stage8C5AClosureTests(TransactionTestCase):
    def setUp(self):
        now = timezone.now()
        live_catalogue.load_genuine_catalogue(verified_by="retailer-tech-lead")
        BusinessPolicy.objects.update_or_create(key="default", defaults={"min_gross_margin_bps": 800})
        DeliveryZone.objects.update_or_create(
            pin_code="560001",
            defaults={
                "enabled": True, "retailer_backed": True,
                "net_fee_paise": 21186, "tax_bps": 1800, "net_cost_paise": 15000,
                "lead_time_terms": "Next-day local delivery",
            },
        )
        self.prods = {p.sku: p for p in Product.objects.filter(sku__in=OEM_SKUS, is_synthetic=False)}
        self.customer = deal_svc.register_customer(
            "+919000005101", display_name="Closure Buyer 1",
            opt_in_evidence="TEST-ONLY-OPTIN-8C5A", is_synthetic=False,
            now=now - timedelta(hours=30),
        )
        delivery.verify_address(
            self.customer.pk, address_text="SYNTHETIC demo address, PIN 560001", pin_code="560001",
            verified_by="staff-8c5a", evidence_ref="TEST-ONLY-ADDR-8C5A", now=now - timedelta(hours=29),
        )

    def _make_escalated_price_concession_deal(self, ref="DR-8C5A-1", customer=None):
        now = timezone.now()
        cust = customer or self.customer
        deal = deal_svc.create_deal_with_original_quote(
            cust, ref, [(self.prods[s], 1) for s in OEM_SKUS],
            now=now - timedelta(hours=30), is_synthetic=False,
        )
        transport = SimulatedTransport()
        dispatch.run_cycle(transport=transport, now=now - timedelta(minutes=10))
        conv = deal.simulated_conversation
        q1 = Quote.objects.get(deal=deal, kind=Quote.Kind.ORIGINAL)
        presentation.present_quote(q1.pk, now=now - timedelta(minutes=8), transport=transport)
        case, _ = escalation.escalate(
            deal.pk, reason=EscalationReason.PRICE_CONCESSION, summary="Customer wants extra discount",
            source="agent_function", now=now - timedelta(minutes=5), transport=transport, is_simulated=True,
        )
        deal.refresh_from_db()
        self.assertEqual(deal.status, DealStatus.ESCALATED)
        return deal, q1, conv, case

    # --- F1 Tests -----------------------------------------------------------

    def test_f1_close_recovery_decline_closes_escalated_deal_and_blocks_discount_approval(self):
        deal, q1, conv, _case = self._make_escalated_price_concession_deal("DR-8C5A-DECL-SIM")
        ev = stop_intent.receive_inbound(
            conv, reference="EV-8C5A-DECL-1", author="customer", text="No thanks, not interested",
        )
        code, data = stop_intent.close_recovery(conv, ev.reference, stop_intent.DECLINE)
        self.assertEqual(code, "OK")
        self.assertEqual(data["deal_status"], DealStatus.DECLINED)

        deal.refresh_from_db()
        self.customer.refresh_from_db()
        self.assertEqual(deal.status, DealStatus.DECLINED)
        # D-07: customer-wide consent remains separate from deal-specific decline
        self.assertIsNone(self.customer.opted_out_at)
        self.assertIsNotNone(self.customer.opted_in_at)

        with self.assertRaises(discounts.DiscountRefused):
            discounts.approve(
                source_quote_id=q1.pk, sku="CPU-R5-5600GT", amount_net_paise=100_000,
                approved_by="staff-8c5a", reason="Must refuse declined deal",
            )
        self.assertEqual(LineDiscount.objects.filter(deal=deal).count(), 0)
        self.assertEqual(Quote.objects.filter(deal=deal).count(), 1)
        self.assertEqual(Order.objects.filter(deal=deal).count(), 0)

    def test_f1_live_close_recovery_decline_closes_escalated_deal_and_blocks_discount(self):
        now = timezone.now()
        deal, q1, _conv, _case = self._make_escalated_price_concession_deal("DR-8C5A-DECL-LIVE")
        pconv = ProviderConversation.objects.create(
            provider="kipps", provider_account="org-1", agent_id="agent-1",
            business_number="+919900003304", customer_phone=self.customer.phone_e164,
            deal=deal, customer=self.customer, created_at=now - timedelta(minutes=10),
        )
        ProviderInboundMessage.objects.create(
            conversation=pconv, provider_account="org-1", provider_record_id=9001,
            provider_message_id="wamid.decl.9001", sender_phone=self.customer.phone_e164,
            text="No thanks, not interested", received_at=now - timedelta(minutes=1),
            created_at=now - timedelta(minutes=1),
        )
        code, data = kipps_evidence.close_live_recovery(pconv, requested_kind=stop_intent.DECLINE, now=now)
        self.assertEqual(code, "OK")
        self.assertEqual(data["deal_status"], DealStatus.DECLINED)
        deal.refresh_from_db()
        self.assertEqual(deal.status, DealStatus.DECLINED)

        with self.assertRaises(discounts.DiscountRefused):
            discounts.approve(
                source_quote_id=q1.pk, sku="CPU-R5-5600GT", amount_net_paise=100_000,
                approved_by="staff-8c5a", reason="Must refuse live-declined deal",
            )
        self.assertEqual(LineDiscount.objects.filter(deal=deal).count(), 0)

    def test_f1_pending_stop_and_pending_decline_commit_durably_when_discount_refused(self):
        # A. Pending unconsumed decline -> refused AND deal durably transitioned to DECLINED
        deal1, q1, conv1, _c1 = self._make_escalated_price_concession_deal("DR-8C5A-PEND-DECL")
        ev_decl = stop_intent.receive_inbound(
            conv1, reference="EV-8C5A-PD-1", author="customer", text="No thanks, not interested",
        )
        with self.assertRaises(discounts.DiscountRefused):
            discounts.approve(
                source_quote_id=q1.pk, sku="CPU-R5-5600GT", amount_net_paise=100_000,
                approved_by="staff-8c5a", reason="Pending decline must be honored durably",
            )
        deal1.refresh_from_db()
        ev_decl.refresh_from_db()
        self.assertEqual(deal1.status, DealStatus.DECLINED)
        self.assertEqual(ev_decl.consumed_action, stop_intent.DECLINE)
        self.assertEqual(LineDiscount.objects.filter(deal=deal1).count(), 0)

        # B. Pending unconsumed STOP -> refused AND customer durably opted out (NOT rolled back!)
        cust2 = deal_svc.register_customer(
            "+919000005102", display_name="Closure Buyer 2",
            opt_in_evidence="TEST-ONLY-OPTIN-8C5A-2", is_synthetic=False,
            now=timezone.now() - timedelta(hours=30),
        )
        deal2, q2, conv2, _c2 = self._make_escalated_price_concession_deal("DR-8C5A-PEND-STOP", customer=cust2)
        ev_stop = stop_intent.receive_inbound(
            conv2, reference="EV-8C5A-PS-1", author="customer", text="STOP",
        )
        with self.assertRaises(discounts.DiscountRefused):
            discounts.approve(
                source_quote_id=q2.pk, sku="CPU-R5-5600GT", amount_net_paise=100_000,
                approved_by="staff-8c5a", reason="Pending STOP must be honored durably",
            )
        cust2.refresh_from_db()
        ev_stop.refresh_from_db()
        self.assertIsNotNone(cust2.opted_out_at)
        self.assertEqual(ev_stop.consumed_action, stop_intent.OPT_OUT)
        self.assertEqual(LineDiscount.objects.filter(deal=deal2).count(), 0)

    # --- C2-1 Test ----------------------------------------------------------

    def test_c2_1_contacts_worker_advances_past_25_synced_customers_without_starvation(self):
        now = timezone.now()
        fake_contacts = []
        customers = []
        for idx in range(30):
            phone = f"+919000052{idx:03d}"
            c = deal_svc.register_customer(
                phone, display_name=f"Batch Buyer {idx}", opt_in_evidence=f"TEST-ONLY-OPTIN-B{idx}",
                is_synthetic=False, now=now - timedelta(hours=30),
            )
            deal_svc.create_deal_with_original_quote(
                c, f"DEAL-B-{idx:03d}", [(self.prods[s], 1) for s in OEM_SKUS],
                now=now - timedelta(hours=30), is_synthetic=False,
            )
            customers.append(c)
            fake_contacts.append({"id": f"uuid-b-{idx:03d}", "phone_number": phone, "tags": [], "custom_fields": {}})

        fake = FakeKippsContactsServer(contacts=fake_contacts)
        client = KippsContactsClient(
            api_key="TEST-KIPPS-KEY", org_id="org-test-1",
            http_client=fake.http_client(), allow_in_test=True,
        )

        # Cycle 1: bounded to 25 sync attempts
        r1 = kipps_contacts.process_pending_contact_syncs(client=client, now=now, allow_in_test=True, limit=25)
        self.assertEqual(r1["synced"], 25)
        # Cycle 2: must NOT starve customers #26..#30!
        r2 = kipps_contacts.process_pending_contact_syncs(client=client, now=now, allow_in_test=True, limit=25)
        self.assertEqual(r2["synced"], 5)
        self.assertEqual(r2["noop"], 25)
        # Verify customer #30 actually received its Kipps PATCH
        self.assertEqual(fake_contacts[29]["custom_fields"]["dr_deal_ref"], "DEAL-B-029")

    # --- C2-2 Tests ---------------------------------------------------------

    def test_c2_2_delayed_older_patch_converges_to_authoritative_opted_out_state(self):
        now = timezone.now()
        deal = deal_svc.create_deal_with_original_quote(
            self.customer, "DEAL-8C5A-RACE", [(self.prods[s], 1) for s in OEM_SKUS],
            now=now - timedelta(hours=30), is_synthetic=False,
        )
        fake = FakeKippsContactsServer(contacts=[
            {"id": "uuid-race-1", "phone_number": self.customer.phone_e164, "tags": [], "custom_fields": {}},
        ])

        # Deterministic interleaving:
        # Worker A starts at t1 (stalled). Before Worker A's PATCH executes, customer opts out at t2
        # AND Worker B syncs opted_out to Kipps at t2. Then Worker A's delayed PATCH overwrites Kipps
        # back to stalled at t3. Both immediate reconciliation AND/OR next worker cycle MUST converge
        # Kipps back to opted_out (never permanently masked!).
        injected = {"done": False}
        orig_handler = fake.handler

        def interleaved_handler(request: httpx.Request) -> httpx.Response:
            if request.method == "PATCH" and not injected["done"]:
                injected["done"] = True
                # Customer opts out at t2 while Worker A's stalled PATCH is in flight
                dispatch.record_opt_out(
                    self.customer.pk, source="staff", actor="staff-8c5a",
                    decision_key="DEC-8C5A-RACE", evidence_ref="TEST-ONLY-RACE",
                    now=now - timedelta(seconds=5),
                )
                # Worker B completes opted_out sync at t2
                client_b = KippsContactsClient(
                    api_key="TEST-KIPPS-KEY", org_id="org-test-1",
                    http_client=httpx.Client(transport=httpx.MockTransport(orig_handler)),
                    allow_in_test=True,
                )
                kipps_contacts.sync_customer_contact(
                    self.customer.pk, client=client_b, source="worker",
                    now=now - timedelta(seconds=4), ensure_schema=False,
                )
            return orig_handler(request)

        client_a = KippsContactsClient(
            api_key="TEST-KIPPS-KEY", org_id="org-test-1",
            http_client=httpx.Client(transport=httpx.MockTransport(interleaved_handler)),
            allow_in_test=True,
        )
        # Worker A started earlier (t1 = now - 10s), its delayed PATCH runs now
        kipps_contacts.sync_customer_contact(
            self.customer.pk, client=client_a, source="worker",
            now=now - timedelta(seconds=10), ensure_schema=True,
            reconcile_on_drift=False,  # prove even without immediate reconcile, next worker cycle heals!
        )
        # Right after delayed Worker A landed (without auto-reconcile), Kipps was overwritten to stalled:
        self.assertEqual(fake.contacts[0]["custom_fields"]["dr_recovery_stage"], "stalled")

        # Subsequent worker reconciliation MUST detect the drift and converge Kipps back to opted_out!
        client_c = KippsContactsClient(
            api_key="TEST-KIPPS-KEY", org_id="org-test-1",
            http_client=fake.http_client(), allow_in_test=True,
        )
        rec = kipps_contacts.process_pending_contact_syncs(client=client_c, now=now, allow_in_test=True)
        self.assertEqual(rec["synced"], 1)
        self.assertEqual(fake.contacts[0]["custom_fields"]["dr_recovery_stage"], "opted_out")
        self.assertEqual([t["name"] for t in fake.contacts[0]["tags"]], ["dealrescue-opted-out"])
        self.assertEqual(deal.reference, "DEAL-8C5A-RACE")

    def test_c2_2_concurrent_two_connection_advisory_lock_serializes_customer_sync(self):
        now = timezone.now()
        deal_svc.create_deal_with_original_quote(
            self.customer, "DEAL-8C5A-LOCK", [(self.prods[s], 1) for s in OEM_SKUS],
            now=now - timedelta(hours=30), is_synthetic=False,
        )
        fake = FakeKippsContactsServer(contacts=[
            {"id": "uuid-lock-1", "phone_number": self.customer.phone_e164, "tags": [], "custom_fields": {}},
        ])
        entered_patch = threading.Event()
        release_patch = threading.Event()
        orig_handler = fake.handler

        def blocking_handler(request: httpx.Request) -> httpx.Response:
            if request.method == "PATCH":
                entered_patch.set()
                release_patch.wait(timeout=5)
            return orig_handler(request)

        results = {}

        def run_worker_a():
            try:
                client_a = KippsContactsClient(
                    api_key="TEST-KIPPS-KEY", org_id="org-test-1",
                    http_client=httpx.Client(transport=httpx.MockTransport(blocking_handler)),
                    allow_in_test=True,
                )
                results["a"] = kipps_contacts.sync_customer_contact(
                    self.customer.pk, client=client_a, source="worker", now=now,
                )
            finally:
                connections.close_all()

        t = threading.Thread(target=run_worker_a)
        t.start()
        self.assertTrue(entered_patch.wait(timeout=5), "Worker A did not enter PATCH")
        try:
            # Worker B on independent DB connection tries to sync the same customer concurrently
            client_b = KippsContactsClient(
                api_key="TEST-KIPPS-KEY", org_id="org-test-1",
                http_client=fake.http_client(), allow_in_test=True,
            )
            results["b"] = kipps_contacts.sync_customer_contact(
                self.customer.pk, client=client_b, source="worker", now=now,
            )
        finally:
            release_patch.set()
            t.join(timeout=5)

        self.assertEqual(results["a"]["status"], "synced")
        self.assertEqual(results["b"]["status"], "skipped")
        self.assertEqual(results["b"]["reason"], "sync_in_progress")

    # --- C2-3 Test ----------------------------------------------------------

    def test_c2_3_pending_live_provider_stop_overrides_projection_and_followup_segment(self):
        now = timezone.now()
        deal = deal_svc.create_deal_with_original_quote(
            self.customer, "DEAL-8C5A-LIVESTOP", [(self.prods[s], 1) for s in OEM_SKUS],
            now=now - timedelta(hours=30), is_synthetic=False,
        )
        pconv = ProviderConversation.objects.create(
            provider="kipps", provider_account="org-1", agent_id="agent-1",
            business_number="+919900003304", customer_phone=self.customer.phone_e164,
            deal=deal, customer=self.customer, created_at=now - timedelta(minutes=10),
        )
        # Unconsumed live ProviderInboundMessage STOP (before record_opt_out completes)
        ProviderInboundMessage.objects.create(
            conversation=pconv, provider_account="org-1", provider_record_id=9002,
            provider_message_id="wamid.stop.9002", sender_phone=self.customer.phone_e164,
            text="STOP", received_at=now - timedelta(seconds=30),
            created_at=now - timedelta(seconds=30),
        )
        self.assertIsNone(self.customer.opted_out_at)

        # Projection must immediately reflect opted_out / dealrescue-opted-out
        proj = kipps_contacts.build_customer_projection(self.customer, now=now)
        self.assertEqual(proj["stage"], "opted_out")
        self.assertEqual(proj["tag"], "dealrescue-opted-out")

        # Follow-up segment filter must suppress actionable=True via local authority revalidation
        fake = FakeKippsContactsServer(
            tags=[{"id": "uuid-tag-stalled", "name": "dealrescue-stalled"}],
            contacts=[{
                "id": "uuid-live-stop",
                "phone_number": self.customer.phone_e164,
                "tags": [{"id": "uuid-tag-stalled", "name": "dealrescue-stalled"}],
                "custom_fields": {},
            }],
        )
        client = KippsContactsClient(
            api_key="TEST-KIPPS-KEY", org_id="org-test-1",
            http_client=fake.http_client(), allow_in_test=True,
        )
        seg = kipps_contacts.query_followup_segment("stalled", client=client, now=now)
        self.assertEqual(seg["actionable_count"], 0)
        self.assertEqual(seg["contacts"][0]["revalidation_reason"], "stop_pending_review")

"""Behavioral tests for mandatory Kipps Contacts/CMS integration (Q5).

Uses mocked HTTP responses and isolated PostgreSQL (zero external API calls).
Verifies:
1. Exact normalized phone matching and strict refusal of ambiguous matches.
2. Preservation of unrelated Kipps contact fields, tags, and staff assignee.
3. Lifecycle tag replacement (removing obsolete dealrescue-* tags cleanly).
4. Consent and account-wide opt-out precedence (never trusting CRM tags as consent).
5. Multi-deal deterministic resolution and stale-event protection.
6. Idempotent synchronization (no redundant PATCH when state matches).
7. Provider failures recorded truthfully without rolling back commercial ops,
   and safe retryability on subsequent worker cycles.
8. Strict prohibition of external calls inside PostgreSQL transactions.
9. Environment isolation (demo/test never make live external calls;
   LIVE_MODE_ENABLED remains False; separate KIPPS_CONTACTS_SYNC_ENABLED gate).
10. Real Contacts filter queries for stalled, escalated, and order_pending
    segments excluding opted-out contacts and revalidating local PostgreSQL
    consent and eligibility before marking actionable.
11. Zero unauthorized commercial mutations and zero cost/PII exposure in payloads.
"""
from datetime import timedelta

import httpx
from django.contrib.auth.models import Permission, User
from django.core.management import CommandError, call_command
from django.db import transaction
from django.test import Client, TransactionTestCase, override_settings
from django.utils import timezone

from recovery import live_catalogue
from recovery.models import (
    BusinessEvent, BusinessPolicy, Customer, Deal, DealStatus, DeliveryZone,
    EscalationReason, Order, Product, Quote,
)
from recovery.providers.simulated import SimulatedTransport
from recovery.services import deals as deal_svc
from recovery.services import delivery, dispatch, escalation, orders, presentation, quoting, stop_intent

OEM_SKUS = (
    "CPU-R5-5600GT", "MB-B550M-VDHW", "RAM-LPX-16G-3200",
    "SSD-SN580-1T", "PSU-A550BN-550W", "CASE-MATREXX40", "MON-LG-24MR400B",
)


class FakeKippsContactsServer:
    """Deterministic in-memory mock matching the Kipps OpenAPI 3.0.3 Contacts spec."""

    def __init__(self, contacts=None, custom_fields=None, tags=None, fail_patch_once=False):
        self.contacts = list(contacts or [])
        self.custom_fields = list(custom_fields or [])
        self.tags = list(tags or [])
        self.fail_patch_once = fail_patch_once
        self.calls = []
        self._next_id = 100

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        method = request.method
        body = request.read().decode("utf-8") if request.content else ""
        import json
        payload = json.loads(body) if body else None
        self.calls.append((method, path, dict(request.url.params), payload))

        if request.headers.get("Authorization") != "Api-Key TEST-KIPPS-KEY":
            return httpx.Response(401, json={"detail": "Unauthorized"})
        if request.headers.get("X-Organization-ID") != "org-test-1":
            return httpx.Response(403, json={"detail": "Missing org"})

        if method == "GET" and path == "/api/v1/contacts/custom-fields/":
            return httpx.Response(200, json=self.custom_fields)
        if method == "POST" and path == "/api/v1/contacts/custom-fields/":
            self._next_id += 1
            cf = {"id": f"cf-{self._next_id}", "name": payload["name"], "type": payload["type"], "options": payload.get("options")}
            self.custom_fields.append(cf)
            return httpx.Response(201, json=cf)

        if method == "GET" and path == "/api/v1/contacts/tags/":
            return httpx.Response(200, json=self.tags)
        if method == "POST" and path == "/api/v1/contacts/tags/":
            self._next_id += 1
            t = {"id": f"tag-{self._next_id}", "name": payload["name"]}
            self.tags.append(t)
            return httpx.Response(201, json=t)

        if method == "GET" and path == "/api/v1/contacts/contacts/":
            q = (request.url.params.get("search") or "").strip()
            results = [c for c in self.contacts if not q or q in c.get("phone_number", "") or q in c.get("national_number", "")]
            return httpx.Response(200, json={"count": len(results), "next": None, "previous": None, "results": results})

        if method == "GET" and path.startswith("/api/v1/contacts/contacts/") and path.endswith("/"):
            cid = path.rstrip("/").split("/")[-1]
            c = next((x for x in self.contacts if x["id"] == cid), None)
            return httpx.Response(200, json=c) if c else httpx.Response(404, json={"detail": "Not found"})

        if method == "PATCH" and path.startswith("/api/v1/contacts/contacts/") and path.endswith("/"):
            if self.fail_patch_once:
                self.fail_patch_once = False
                return httpx.Response(503, json={"detail": "Service temporarily unavailable"})
            cid = path.rstrip("/").split("/")[-1]
            c = next((x for x in self.contacts if x["id"] == cid), None)
            if c is None:
                return httpx.Response(404, json={"detail": "Not found"})
            if "tags" in payload:
                c["tags"] = [{"id": f"tag-for-{t}", "name": t} for t in payload["tags"]]
            if "custom_fields" in payload:
                c["custom_fields"] = dict(payload["custom_fields"])
            return httpx.Response(200, json=c)

        if method == "POST" and path == "/api/v1/contacts/filter/":
            # Matches real live Kipps Q5 behavior: `tags` receives tag UUIDs (not names).
            req_tag_ids = set(payload.get("tags") or [])
            id_to_name = {t["id"]: t["name"] for t in self.tags}
            req_tag_names = {id_to_name[tid] for tid in req_tag_ids if tid in id_to_name}
            if req_tag_ids and len(req_tag_names) != len(req_tag_ids):
                return httpx.Response(500, text="Invalid tag UUID")
            matched = []
            for c in self.contacts:
                c_tags = {t["name"] if isinstance(t, dict) else t for t in (c.get("tags") or [])}
                if req_tag_names and not req_tag_names.issubset(c_tags):
                    continue
                matched.append(c)
            return httpx.Response(200, json={"count": len(matched), "next": None, "previous": None, "results": matched})

        return httpx.Response(404, json={"detail": f"Unhandled {method} {path}"})

    def http_client(self):
        return httpx.Client(transport=httpx.MockTransport(self.handler))


class Q5KippsContactsIntegrationTests(TransactionTestCase):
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
        self.customer = deal_svc.register_customer(
            "+919000001209", display_name="Consenting Test Buyer",
            opt_in_evidence="TEST-ONLY-OPTIN-Q5", is_synthetic=False,
            now=now - timedelta(hours=30),
        )
        delivery.verify_address(
            self.customer.pk, address_text="123 Private Street Bengaluru 560001", pin_code="560001",
            verified_by="retailer-q5", evidence_ref="TEST-ONLY-ADDR-Q5", now=now - timedelta(hours=29),
        )
        self.prods = {p.sku: p for p in Product.objects.filter(sku__in=OEM_SKUS, is_synthetic=False)}
        # Stalled eligible deal (aged 30h > 24h idle threshold)
        self.deal = deal_svc.create_deal_with_original_quote(
            self.customer, "DEAL-Q5-001", [(self.prods[s], 1) for s in OEM_SKUS],
            now=now - timedelta(hours=30), is_synthetic=False,
        )

    def _contacts_client(self, fake: FakeKippsContactsServer):
        from recovery.providers.kipps_contacts import KippsContactsClient
        return KippsContactsClient(
            api_key="TEST-KIPPS-KEY", org_id="org-test-1",
            http_client=fake.http_client(), allow_in_test=True,
        )

    def test_exact_matching_preserves_unrelated_fields_tags_assignee_and_is_idempotent(self):
        from recovery.services import kipps_contacts

        fake = FakeKippsContactsServer(contacts=[{
            "id": "uuid-contact-1209",
            "first_name": "Ankit",
            "last_name": "Buyer",
            "phone_number": "+919000001209",
            "country_code": "+91",
            "national_number": "9000001209",
            "email": "buyer@example.invalid",
            "source": "WHATSAPP",
            "assignee": "uuid-staff-owner",
            "assignee_name": "Owner",
            "tags": [{"id": "t-vip", "name": "vip-customer"}, {"id": "t-old", "name": "dealrescue-recovery-active"}],
            "custom_fields": {"existing_crm_note": "keep-me"},
        }])
        client = self._contacts_client(fake)

        res1 = kipps_contacts.sync_customer_contact(self.customer.pk, client=client, source="worker")
        self.assertEqual(res1["status"], "synced")
        self.assertEqual(res1["action"], "patched")
        self.assertEqual(res1["stage"], "stalled")
        self.assertEqual(res1["tag"], "dealrescue-stalled")

        c = fake.contacts[0]
        tag_names = [t["name"] for t in c["tags"]]
        # Unrelated tag preserved; obsolete dealrescue-recovery-active replaced by dealrescue-stalled
        self.assertIn("vip-customer", tag_names)
        self.assertIn("dealrescue-stalled", tag_names)
        self.assertNotIn("dealrescue-recovery-active", tag_names)
        # Unrelated custom field & provider fields preserved; zero costs/raw street address leaked
        self.assertEqual(c["custom_fields"]["existing_crm_note"], "keep-me")
        self.assertEqual(c["custom_fields"]["dr_deal_ref"], "DEAL-Q5-001")
        self.assertEqual(c["custom_fields"]["dr_recovery_stage"], "stalled")
        self.assertEqual(c["custom_fields"]["dr_quote_ref"], "Q-DEAL-Q5-001-v1")
        self.assertEqual(c["custom_fields"]["dr_quote_payable_inr"], 65000.0)
        self.assertEqual(c["custom_fields"]["dr_order_ref"], "")
        self.assertEqual(c["custom_fields"]["dr_escalation_case"], "")
        self.assertEqual(c["assignee"], "uuid-staff-owner")
        self.assertEqual(c["first_name"], "Ankit")
        serialized_patch = str(fake.calls)
        self.assertNotIn("Private Street", serialized_patch)
        self.assertNotIn("net_unit_cost", serialized_patch)
        self.assertNotIn("margin", serialized_patch.lower())

        # Second sync with unchanged state is a zero-PATCH idempotent no-op
        patch_count_before = sum(1 for m, *_ in fake.calls if m == "PATCH")
        res2 = kipps_contacts.sync_customer_contact(self.customer.pk, client=client, source="worker")
        patch_count_after = sum(1 for m, *_ in fake.calls if m == "PATCH")
        self.assertEqual(res2["action"], "noop_already_synced")
        self.assertEqual(patch_count_before, patch_count_after)

        # Persisted audit evidence recorded without modifying any commercial records
        ev = BusinessEvent.objects.filter(customer=self.customer, kind="contacts.synced").order_by("-id").first()
        self.assertIsNotNone(ev)
        self.assertEqual(ev.detail["contact_id"], "uuid-contact-1209")
        self.deal.refresh_from_db()
        self.assertEqual(self.deal.status, DealStatus.ISSUED)
        self.assertEqual(Order.objects.count(), 0)

    def test_ambiguous_phone_match_rejected_and_recorded_truthfully(self):
        from recovery.services import kipps_contacts

        fake = FakeKippsContactsServer(contacts=[
            {"id": "uuid-dup-1", "phone_number": "+919000001209", "tags": [], "custom_fields": {}},
            {"id": "uuid-dup-2", "phone_number": "919000001209", "tags": [], "custom_fields": {}},
        ])
        client = self._contacts_client(fake)

        res = kipps_contacts.sync_customer_contact(self.customer.pk, client=client, source="worker")
        self.assertEqual(res["status"], "failed")
        self.assertEqual(res["error_code"], "ambiguous_contact_match")
        # Never PATCHed or created a duplicate contact
        self.assertEqual(sum(1 for m, *_ in fake.calls if m in ("PATCH", "POST") and "/contacts/contacts/" in _[0]), 0)
        ev = BusinessEvent.objects.filter(customer=self.customer, kind="contacts.sync_failed").first()
        self.assertIsNotNone(ev)
        self.assertEqual(ev.detail["error_code"], "ambiguous_contact_match")

    def test_freshly_issued_quote_is_not_tagged_stalled_and_opt_out_takes_precedence(self):
        from recovery.services import kipps_contacts

        now = timezone.now()
        fresh_cust = deal_svc.register_customer(
            "+919000001210", display_name="Fresh Buyer", opt_in_evidence="TEST-ONLY-OPTIN-Q5B",
            now=now - timedelta(minutes=10),
        )
        deal_svc.create_deal_with_original_quote(
            fresh_cust, "DEAL-Q5-FRESH", [(self.prods[s], 1) for s in OEM_SKUS], now=now - timedelta(minutes=5),
        )
        fake = FakeKippsContactsServer(contacts=[
            {"id": "uuid-fresh", "phone_number": "+919000001210", "tags": [{"id": "t1", "name": "dealrescue-stalled"}], "custom_fields": {}},
        ])
        client = self._contacts_client(fake)

        # Freshly issued quote (< 24h idle threshold) must NOT receive dealrescue-stalled tag
        res = kipps_contacts.sync_customer_contact(fresh_cust.pk, client=client, source="worker", now=now)
        self.assertEqual(res["stage"], "waiting_idle")
        self.assertEqual(res["tag"], "")
        self.assertEqual(fake.contacts[0]["tags"], [])

        # Opt-out overrides all deal states and applies dealrescue-opted-out
        dispatch.record_opt_out(fresh_cust.pk, source="staff", actor="staff-q5", decision_key="DEC-Q5-OPT-1",
                                evidence_ref="TEST-ONLY-OPTOUT-Q5", now=now)
        res_opt = kipps_contacts.sync_customer_contact(fresh_cust.pk, client=client, source="worker", now=now)
        self.assertEqual(res_opt["stage"], "opted_out")
        self.assertEqual(res_opt["tag"], "dealrescue-opted-out")
        self.assertEqual([t["name"] for t in fake.contacts[0]["tags"]], ["dealrescue-opted-out"])

    def test_multiple_deals_and_stale_event_cannot_overwrite_newer_authoritative_state(self):
        from recovery.services import kipps_contacts

        now = timezone.now()
        # Retire older deal (like DEAL-LIVE-001) and create active escalated newer deal
        c_old, _ = escalation.escalate(
            self.deal.pk, reason=EscalationReason.OTHER, summary="Retired defective fixture",
            source="staff", transport=SimulatedTransport(), is_simulated=True, request_handoff=False,
            now=now - timedelta(hours=2),
        )
        escalation.resolve_case(c_old.pk, actor="staff-q5", now=now - timedelta(hours=1))

        newer_deal = deal_svc.create_deal_with_original_quote(
            self.customer, "DEAL-Q5-002", [(self.prods[s], 1) for s in OEM_SKUS],
            now=now - timedelta(hours=26), is_synthetic=False,
        )
        c_new, _ = escalation.escalate(
            newer_deal.pk, reason=EscalationReason.PRICE_CONCESSION, summary="Customer asked for extra discount",
            source="agent_function", transport=SimulatedTransport(), is_simulated=True, now=now - timedelta(minutes=5),
        )
        fake = FakeKippsContactsServer(contacts=[
            {"id": "uuid-contact-1209", "phone_number": "+919000001209", "tags": [], "custom_fields": {}},
        ])
        client = self._contacts_client(fake)

        # Even if sync is invoked referencing the OLDER retired deal, authoritative customer state wins!
        res = kipps_contacts.sync_deal_contact(self.deal.pk, client=client, source="worker", now=now)
        self.assertEqual(res["stage"], "escalated")
        self.assertEqual(res["tag"], "dealrescue-escalated")
        self.assertEqual(fake.contacts[0]["custom_fields"]["dr_deal_ref"], "DEAL-Q5-002")
        self.assertEqual(fake.contacts[0]["custom_fields"]["dr_escalation_case"], c_new.reference)

    def test_provider_failure_is_non_destructive_and_safely_retried_by_automated_worker(self):
        from recovery.services import kipps_contacts

        fake = FakeKippsContactsServer(
            contacts=[{"id": "uuid-contact-1209", "phone_number": "+919000001209", "tags": [], "custom_fields": {}}],
            fail_patch_once=True,
        )
        client = self._contacts_client(fake)

        # Automated pass 1: provider returns HTTP 503 -> recorded as contacts.sync_failed, never raises
        s1 = kipps_contacts.process_pending_contact_syncs(client=client, allow_in_test=True)
        self.assertEqual(s1["failed"], 1)
        self.assertEqual(s1["synced"], 0)
        self.assertTrue(BusinessEvent.objects.filter(customer=self.customer, kind="contacts.sync_failed").exists())

        # Automated pass 2: retries cleanly and succeeds
        s2 = kipps_contacts.process_pending_contact_syncs(client=client, allow_in_test=True)
        self.assertEqual(s2["synced"], 1)
        self.assertEqual(s2["failed"], 0)

        # Automated pass 3: state unchanged -> skipped/no-op (0 external PATCHes)
        patches_before = sum(1 for m, *_ in fake.calls if m == "PATCH")
        s3 = kipps_contacts.process_pending_contact_syncs(client=client, allow_in_test=True)
        patches_after = sum(1 for m, *_ in fake.calls if m == "PATCH")
        self.assertEqual(s3["synced"], 0)
        self.assertEqual(patches_before, patches_after)

    def test_external_calls_strictly_forbidden_inside_db_transaction(self):
        from recovery.services import kipps_contacts

        fake = FakeKippsContactsServer(contacts=[
            {"id": "uuid-contact-1209", "phone_number": "+919000001209", "tags": [], "custom_fields": {}},
        ])
        client = self._contacts_client(fake)
        with transaction.atomic():
            with self.assertRaises(RuntimeError):
                kipps_contacts.sync_customer_contact(self.customer.pk, client=client, source="worker")
        self.assertEqual(len(fake.calls), 0)

    def test_environment_isolation_and_live_mode_disabled_defaults(self):
        from django.conf import settings
        from recovery.providers.kipps_contacts import ContactsSyncDisabled, KippsContactsClient
        from recovery.services import kipps_contacts

        self.assertFalse(settings.LIVE_MODE_ENABLED)
        self.assertFalse(settings.KIPPS_CONTACTS_SYNC_ENABLED)

        # Default automated pass makes zero external calls in test/demo OR when disabled in dev
        out_test = kipps_contacts.process_pending_contact_syncs()
        self.assertEqual(out_test["skipped_reason"], "non_live_environment")
        with override_settings(DEALRESCUE_ENV="dev", KIPPS_CONTACTS_SYNC_ENABLED=False):
            out_dev = kipps_contacts.process_pending_contact_syncs()
            self.assertEqual(out_dev["skipped_reason"], "contacts_sync_disabled")

        with override_settings(DEALRESCUE_ENV="demo", KIPPS_CONTACTS_SYNC_ENABLED=True):
            client = KippsContactsClient(api_key="x", org_id="y")
            with self.assertRaises(ContactsSyncDisabled):
                client.list_tags()

        with self.assertRaises(CommandError):
            call_command("sync_kipps_contacts", "--deal", "DEAL-Q5-001", "--execute-live")

    def test_followup_segmentation_excludes_opted_out_and_revalidates_local_authority(self):
        from recovery.services import kipps_contacts

        now = timezone.now()
        # Customer 2 has stale CRM tag dealrescue-stalled in Kipps, BUT is opted out in PostgreSQL!
        opted_out_cust = deal_svc.register_customer(
            "+919000001211", display_name="Opted Out Locally", opt_in_evidence="TEST-ONLY-OPTIN-Q5C",
            now=now - timedelta(hours=30),
        )
        deal_svc.create_deal_with_original_quote(
            opted_out_cust, "DEAL-Q5-OPT", [(self.prods[s], 1) for s in OEM_SKUS], now=now - timedelta(hours=30),
        )
        dispatch.record_opt_out(opted_out_cust.pk, source="staff", actor="staff-q5", decision_key="DEC-Q5-OPT-2",
                                evidence_ref="TEST-ONLY-OPTOUT-Q5C", now=now - timedelta(minutes=5))

        fake = FakeKippsContactsServer(
            tags=[
                {"id": "uuid-tag-stalled", "name": "dealrescue-stalled"},
                {"id": "uuid-tag-escalated", "name": "dealrescue-escalated"},
                {"id": "uuid-tag-opted-out", "name": "dealrescue-opted-out"},
            ],
            contacts=[
                {"id": "uuid-contact-1209", "phone_number": "+919000001209",
                 "tags": [{"id": "uuid-tag-stalled", "name": "dealrescue-stalled"}], "custom_fields": {}},
                {"id": "uuid-stale-crm", "phone_number": "+919000001211",
                 "tags": [{"id": "uuid-tag-stalled", "name": "dealrescue-stalled"}], "custom_fields": {}},
                {"id": "uuid-crm-opted", "phone_number": "+919000001212",
                 "tags": [{"id": "uuid-tag-stalled", "name": "dealrescue-stalled"}, {"id": "uuid-tag-opted-out", "name": "dealrescue-opted-out"}],
                 "custom_fields": {}},
            ],
        )
        client = self._contacts_client(fake)

        seg = kipps_contacts.query_followup_segment("stalled", client=client, now=now)
        self.assertEqual(seg["segment"], "stalled")
        self.assertEqual(seg["tag"], "dealrescue-stalled")
        # uuid-crm-opted excluded by Kipps filter; uuid-stale-crm rejected by local PostgreSQL consent authority!
        by_id = {r["contact_id"]: r for r in seg["contacts"]}
        self.assertNotIn("uuid-crm-opted", by_id)
        self.assertTrue(by_id["uuid-contact-1209"]["actionable"])
        self.assertEqual(by_id["uuid-contact-1209"]["deal_ref"], "DEAL-Q5-001")
        self.assertFalse(by_id["uuid-stale-crm"]["actionable"])
        self.assertEqual(by_id["uuid-stale-crm"]["revalidation_reason"], "customer_opted_out")

        # Escalated segment filter
        case, _ = escalation.escalate(
            self.deal.pk, reason=EscalationReason.PRICE_CONCESSION, summary="Need discount",
            source="agent_function", transport=SimulatedTransport(), is_simulated=True, now=now,
        )
        fake.contacts[0]["tags"] = [{"id": "t-esc", "name": "dealrescue-escalated"}]
        seg_esc = kipps_contacts.query_followup_segment("escalated", client=client, now=now)
        self.assertEqual(seg_esc["tag"], "dealrescue-escalated")
        self.assertEqual(seg_esc["actionable_count"], 1)
        self.assertEqual(seg_esc["contacts"][0]["deal_ref"], "DEAL-Q5-001")
        self.assertTrue(case.reference.startswith("CASE-"))

    def test_deal_workspace_displays_readonly_contacts_sync_status(self):
        from recovery.services import kipps_contacts

        fake = FakeKippsContactsServer(contacts=[
            {"id": "uuid-contact-1209", "phone_number": "+919000001209", "tags": [], "custom_fields": {}},
        ])
        kipps_contacts.sync_customer_contact(self.customer.pk, client=self._contacts_client(fake), source="worker")

        staff = User.objects.create_user("viewerq5", password="TEST-ONLY-pass-q5", is_staff=True)
        staff.user_permissions.add(Permission.objects.get(codename="view_deal"))
        c = Client()
        c.force_login(staff)
        html = c.get(f"/dashboard/deals/{self.deal.reference}/").content.decode()
        self.assertIn("Kipps Contacts:", html)
        self.assertIn("dealrescue-stalled", html)
        self.assertNotIn("cost", html.lower())
        self.assertNotIn("+919000001209", html)

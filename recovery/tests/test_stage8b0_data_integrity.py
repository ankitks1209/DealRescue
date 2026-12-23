"""Stage 8B.0 behavioral tests:
- Decision 2: Auditable SKU-keyed preparation command (`prepare_live_deal`) retiring a
  defective un-dispatched fixture strictly via existing authorized lifecycle services
  (zero historical QuoteLine rewrites, zero commercial bypasses), creating DEAL-LIVE-002 /
  Q-LIVE-002 with exact per-SKU pricing, explicit fixture-aging disclosure, idempotency,
  and fail-closed refusal on unexpected existing state.
- Decision 3: Truthful `timezone.now()` OEM verification timestamp and guarded
  `recovery.services.verification.verify_configuration` routing in `live_catalogue.py`,
  plus monotonic `revoke_configuration` -> `verify_configuration` (rev 1 -> 2) lifecycle.
"""
import io
import json
import uuid
from datetime import timedelta

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase
from django.utils import timezone

from recovery import live_catalogue
from recovery.models import (
    BusinessEvent, BusinessPolicy, CompatibilityConfiguration, ConfigStatus, ConsentRecord,
    Customer, Deal, DealStatus, DeliveryAddress, DeliveryZone, EscalationCase, Order, Product,
    Quote, QuoteLine, RecoveryAttempt,
)
from recovery.services import delivery, dispatch, pricing, verification

EXPECTED_SKU_PAYABLE_PAISE = {
    "CPU-R5-5600GT": 2_050_000,
    "MB-B550M-VDHW": 1_100_000,
    "RAM-LPX-16G-3200": 1_210_000,
    "SSD-SN580-1T": 620_000,
    "PSU-A550BN-550W": 420_000,
    "CASE-MATREXX40": 350_000,
    "MON-LG-24MR400B": 750_000,
}


class Stage8B0DataIntegrityTests(TestCase):
    def _setup_customer_and_defective_deal(self):
        now = timezone.now()
        live_catalogue.load_genuine_catalogue(verified_by="author-retailer-verification")
        BusinessPolicy.objects.update_or_create(key="default", defaults={"min_gross_margin_bps": 800})
        DeliveryZone.objects.update_or_create(
            pin_code="560001",
            defaults={"enabled": True, "retailer_backed": True, "net_fee_paise": 21186, "tax_bps": 1800, "net_cost_paise": 15000},
        )
        cust = Customer.objects.create(
            phone_e164="+919800001209", display_name="Qualification Buyer",
            opted_in_at=now - timedelta(hours=30), opt_in_evidence="Written opt-in",
            is_synthetic=False,
        )
        ConsentRecord.objects.create(
            customer=cust, kind=ConsentRecord.Kind.OPT_IN, source="staff",
            evidence_ref="Written opt-in", actor="author-retailer-verification",
            recorded_at=now - timedelta(hours=30),
        )
        delivery.verify_address(
            cust.pk, address_text="Demo Verified Address", pin_code="560001",
            verified_by="author-retailer-verification", evidence_ref="DEMO-QUAL-ADDR-001",
            now=now - timedelta(hours=28),
        )
        # Reproduce the Stage 7.6 defective zip fixture (swapped line prices summing to ₹65,000)
        deal1 = Deal.objects.create(
            reference="DEAL-LIVE-001", customer=cust, status=DealStatus.ISSUED,
            last_activity_at=now - timedelta(hours=30), is_synthetic=False,
        )
        skus_alpha = sorted(EXPECTED_SKU_PAYABLE_PAISE.keys())
        skus_input = list(EXPECTED_SKU_PAYABLE_PAISE.keys())
        prods = {p.sku: p for p in Product.objects.filter(sku__in=skus_input)}
        priced = pricing.price_lines([(prods[s], 1) for s in skus_input])
        q1 = Quote.objects.create(
            deal=deal1, reference="Q-LIVE-001", version=1, kind=Quote.Kind.ORIGINAL,
            status=Quote.Status.ISSUED, issued_at=now - timedelta(hours=30),
            expires_at=now + timedelta(hours=42), total_payable_paise=priced["payable"],
        )
        for sku_a, line in zip(skus_alpha, priced["lines"]):
            p = prods[sku_a]
            QuoteLine.objects.create(
                quote=q1, product=p, sku_snapshot=p.sku, name_snapshot=p.name,
                quantity=1, unit_net_price_paise=p.net_unit_price_paise, tax_bps=p.tax_bps,
                line_net_paise=line["net"], line_tax_paise=line["tax"],
                unit_net_cost_paise=p.net_unit_cost_paise,
            )
        return cust, deal1, q1

    def test_load_genuine_catalogue_uses_truthful_now_and_guarded_verification_audit(self):
        before = timezone.now()
        summary = live_catalogue.load_genuine_catalogue(verified_by="author-retailer-verification")
        after = timezone.now()

        self.assertEqual(summary["products_created"], 12)
        self.assertEqual(summary["configs_verified"], 6)

        cfgs = list(CompatibilityConfiguration.objects.order_by("pk"))
        self.assertEqual(len(cfgs), 6)
        for cfg in cfgs:
            self.assertEqual(cfg.status, ConfigStatus.VERIFIED)
            self.assertEqual(cfg.evidence_revision, 1)
            self.assertGreaterEqual(cfg.verified_at, before)
            self.assertLessEqual(cfg.verified_at, after)

        verified_events = BusinessEvent.objects.filter(kind="compatibility.verified")
        self.assertEqual(verified_events.count(), 6)

        # Monotonic revoke -> re-verify at revision 2 preserves history and audit trail
        target = cfgs[0]
        verification.revoke_configuration(
            target.pk, expected_revision=1, actor="author-retailer-verification",
            reason="Audit re-verification test",
        )
        reverify_time = timezone.now()
        verification.verify_configuration(
            target.pk, expected_previous_revision=1, evidence_revision=2,
            evidence_reference=target.evidence_reference, verified_by="author-retailer-verification",
            coverage=target.coverage, verified_component_fingerprint=target.current_component_fingerprint(),
            verified_at=reverify_time,
        )
        target.refresh_from_db()
        self.assertEqual(target.status, ConfigStatus.VERIFIED)
        self.assertEqual(target.evidence_revision, 2)
        self.assertEqual(target.verified_at, reverify_time)
        self.assertEqual(BusinessEvent.objects.filter(kind="compatibility.revoked").count(), 1)
        self.assertEqual(BusinessEvent.objects.filter(kind="compatibility.verified").count(), 7)

    def test_prepare_live_deal_retires_defective_fixture_via_authorized_lifecycle_and_creates_verified_replacement(self):
        cust, deal1, q1 = self._setup_customer_and_defective_deal()
        orig_q1_snapshot = list(
            q1.lines.order_by("sku_snapshot").values_list("sku_snapshot", "line_net_paise", "line_tax_paise")
        )

        out = io.StringIO()
        call_command(
            "prepare_live_deal",
            retire_deal="DEAL-LIVE-001",
            deal_ref="DEAL-LIVE-002",
            quote_ref="Q-LIVE-002",
            actor="author-retailer-verification",
            idle_hours=30,
            stdout=out,
        )
        res = json.loads(out.getvalue())
        self.assertEqual(res["retired_deal"], "DEAL-LIVE-001")
        self.assertEqual(res["deal_ref"], "DEAL-LIVE-002")
        self.assertEqual(res["quote_ref"], "Q-LIVE-002")
        self.assertEqual(res["total_payable_paise"], 6_500_000)

        # Historical Q-LIVE-001 lines MUST remain byte-for-byte untouched!
        after_q1_snapshot = list(
            q1.lines.order_by("sku_snapshot").values_list("sku_snapshot", "line_net_paise", "line_tax_paise")
        )
        self.assertEqual(after_q1_snapshot, orig_q1_snapshot)

        # Defective DEAL-LIVE-001 retired via authorized escalation + resolution; 0 open cases; ineligible for recovery
        deal1.refresh_from_db()
        self.assertEqual(deal1.status, DealStatus.ESCALATED)
        self.assertEqual(EscalationCase.objects.filter(deal=deal1, status="open").count(), 0)
        self.assertEqual(EscalationCase.objects.filter(deal=deal1, status="resolved").count(), 1)
        ok1, _reason1 = dispatch.eligibility(deal1, timezone.now())
        self.assertFalse(ok1)

        # Replacement DEAL-LIVE-002 / Q-LIVE-002 has exact SKU-keyed lines and is eligible for recovery
        deal2 = Deal.objects.get(reference="DEAL-LIVE-002")
        q2 = Quote.objects.get(reference="Q-LIVE-002")
        self.assertEqual(deal2.customer_id, cust.pk)
        self.assertEqual(deal2.status, DealStatus.ISSUED)
        self.assertEqual(q2.total_payable_paise, 6_500_000)
        actual_map = {l.sku_snapshot: l.line_payable_paise for l in q2.lines.all()}
        self.assertEqual(actual_map, EXPECTED_SKU_PAYABLE_PAISE)
        for line in q2.lines.select_related("product"):
            self.assertEqual(line.quantity, 1)
            self.assertEqual(line.tax_bps, 1800)
            self.assertEqual(line.sku_snapshot, line.product.sku)
        ok2, reason2 = dispatch.eligibility(deal2, timezone.now())
        self.assertTrue(ok2, f"Replacement deal should be eligible, got {reason2}")

        # Explicit demonstration fixture aging disclosure in BusinessEvent
        ev = BusinessEvent.objects.get(deal=deal2, kind="deal.issued")
        self.assertIn("demonstration fixture", str(ev.detail.get("fixture_aging_note", "")).lower())

        # Customer consent and verified delivery address preserved untouched
        cust.refresh_from_db()
        self.assertIsNotNone(cust.opted_in_at)
        self.assertIsNone(cust.opted_out_at)
        self.assertEqual(DeliveryAddress.objects.filter(customer=cust, active=True, pin_code="560001").count(), 1)

        # Safe idempotency on repeat invocation
        out2 = io.StringIO()
        call_command(
            "prepare_live_deal",
            retire_deal="DEAL-LIVE-001",
            deal_ref="DEAL-LIVE-002",
            quote_ref="Q-LIVE-002",
            actor="author-retailer-verification",
            idle_hours=30,
            stdout=out2,
        )
        res2 = json.loads(out2.getvalue())
        self.assertEqual(res2["status"], "already_prepared")
        self.assertEqual(Deal.objects.count(), 2)
        self.assertEqual(EscalationCase.objects.count(), 1)

    def test_prepare_live_deal_refuses_unexpected_existing_state(self):
        cust, deal1, _q1 = self._setup_customer_and_defective_deal()
        # Attach an existing recovery attempt -> MUST refuse retiring DEAL-LIVE-001!
        RecoveryAttempt.objects.create(
            deal=deal1, attempt_key=uuid.uuid4(), state="authorized", transport="simulated",
            is_simulated=True, authorized_at=timezone.now(),
        )
        with self.assertRaises(CommandError):
            call_command(
                "prepare_live_deal",
                retire_deal="DEAL-LIVE-001",
                deal_ref="DEAL-LIVE-002",
                quote_ref="Q-LIVE-002",
                actor="author-retailer-verification",
            )

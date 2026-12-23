"""Stage 7.5 behavioral tests:
1. Retailer dashboard LIVE/SIMULATED presentation badges from persisted evidence,
   QualificationRun status banner, and optimization explanation + calculated savings.
2. Live quotation template `remove_items` parity and depth-3 preferences normalization.
3. Reproducible, non-destructive genuine (is_synthetic=False) cross-platform AMD + Intel
   catalogue loader, OEM 7-area verification, synthetic quarantine, and live optimization.
"""
from datetime import datetime, timedelta, timezone as dt_tz

from django.contrib.auth.models import Permission, User
from django.test import Client, TestCase, override_settings

from recovery.models import (
    BusinessPolicy, CompatibilityConfiguration, ConfigStatus, Customer, Deal, DealStatus,
    DeliveryAddress, DeliveryZone, Inventory, Order, Product, ProviderConversation,
    ProviderInboundMessage, ProviderOutboundMessage, Quote, QuoteLine, QuoteRequirements,
)
from recovery.services import inventory, kipps_evidence, pricing, qualification, quoting
from recovery.tests.m34_support import Journey
from recovery.views import _normalize_kipps_live_payload

ORG_UUID = "f1884f00-1111-2222-3333-444444444444"
AGENT_UUID = "00000000-0000-4000-8000-00000000a001"
BIZ_PHONE = "+919999993304"


class Stage75DashboardAndTemplateParityTests(TestCase):
    def setUp(self):
        self.j = Journey()
        self.staff = User.objects.create_user("staff75", password="TEST-ONLY-staff75-pass", is_staff=True)
        self.staff.user_permissions.set(Permission.objects.filter(codename__in=["view_deal", "view_order"]))
        self.client = Client()
        self.client.force_login(self.staff)

    def test_offer_template_params_includes_remove_items_and_normalizes_preferences_empty_strings(self):
        quote = self.j.offer(
            fulfilment="pickup",
            destination_pin="",
            budget_paise=5400000,
            min_ram_gb=16,
            remove_items=["MON-1"],
            permitted_removals=[],
        )
        params = kipps_evidence.offer_template_params(quote)
        self.assertIn("without MON-1", params["body_4"])

        norm = _normalize_kipps_live_payload("find_alternatives", {
            "requirements": {
                "fulfilment": "pickup",
                "preferences": {"ram_min_gb": "", "storage_min_gb": 500},
            },
        })
        self.assertEqual(norm["requirements"]["preferences"], {"storage_min_gb": 500})

    def test_dashboard_shows_simulated_badge_optimization_explanation_and_savings(self):
        quote = self.j.offer()
        html = self.client.get("/dashboard/").content.decode()
        self.assertIn(quote.reference, html)
        self.assertIn("SIMULATED", html)
        # Savings vs original quotation (65,000 - 53,750 = 11,250) and optimization summary visible
        self.assertIn("₹11,250.00", html)
        self.assertIn("MON-1", html)

    def test_dashboard_shows_live_badge_and_qualification_banner_from_persisted_evidence(self):
        now = self.j.t + timedelta(minutes=20)
        quote = self.j.offer()
        with override_settings(LIVE_MODE_ENABLED=True):
            run = qualification.open_run(
                deal_id=self.j.deal.pk,
                operator="author-stage75",
                revision="2680066",
                provider_account=ORG_UUID,
                sender=BIZ_PHONE,
                conversation_ref=f"{AGENT_UUID}:{self.j.deal.customer.phone_e164}",
                prerequisite_evidence="Q0+Q1+Q4 verified",
                expires_at=now + timedelta(hours=1),
                now=now - timedelta(minutes=5),
            )
            conv = ProviderConversation.objects.create(
                provider="kipps",
                provider_account=ORG_UUID,
                agent_id=AGENT_UUID,
                business_number=BIZ_PHONE,
                customer_phone=self.j.deal.customer.phone_e164,
                deal=self.j.deal,
                customer=self.j.deal.customer,
                created_at=now,
            )
            offer_p = kipps_evidence.offer_template_params(quote)
            rendered = kipps_evidence.render_template_body("dealrescue_offer_terms_v1", offer_p)
            out = ProviderOutboundMessage.objects.create(
                conversation=conv,
                attempt_key=quote.presentation_key,
                provider_record_id=700001,
                provider_message_id="wamid.HBgMOTE5MDAwMDAwMDAxFQIAERgSTElWRV9PRkZFUl8wMDAwMDAwMDAwMDA=",
                template_name="dealrescue_offer_terms_v1",
                template_parameters=offer_p,
                rendered_body=rendered,
                provider_content=rendered,
                delivery_status="delivered",
                delivered_at=now,
                created_at=now,
            )
            # Switch quote evidence to genuine live ProviderOutboundMessage
            Quote.objects.filter(pk=quote.pk).update(presented_message=None, live_presented_message=out)

            html = self.client.get("/dashboard/").content.decode()
            self.assertIn("RESTRICTED LIVE QUALIFICATION", html)
            self.assertIn(run.operator, html)
            # Row for this live-presented offer MUST display LIVE, NOT SIMULATED!
            start = html.index(f'data-offer="{quote.reference}"')
            end = html.index("</tr>", start)
            offer_row = html[start:end]
            self.assertIn("LIVE", offer_row)
            self.assertNotIn("SIMULATED", offer_row)


class Stage75GenuineCatalogueLoaderTests(TestCase):
    def test_load_genuine_catalogue_is_verified_idempotent_non_destructive_and_optimizes_cross_platform(self):
        from recovery import live_catalogue, seeding

        # Seed synthetic catalogue first to confirm genuine loader coexists & never weakens quarantine
        seeding.load_all()
        summary1 = live_catalogue.load_genuine_catalogue(verified_by="retailer-tech-lead")
        self.assertEqual(summary1["products_created"], 12)
        self.assertEqual(summary1["configs_verified"], 6)

        # Modify stock on one genuine SKU and re-run loader -> MUST be non-destructive!
        inventory.set_on_hand("CPU-I5-12400", 2, actor="clerk", reason="stock count")
        summary2 = live_catalogue.load_genuine_catalogue(verified_by="retailer-tech-lead")
        self.assertEqual(summary2["products_created"], 0)
        self.assertEqual(summary2["configs_verified"], 0)
        self.assertEqual(Inventory.objects.get(product__sku="CPU-I5-12400").on_hand, 2)

        # Under LIVE_MODE_ENABLED=True: offerable() admits ONLY the 6 genuine configs, 0 synthetic!
        with override_settings(LIVE_MODE_ENABLED=True):
            offerable = list(CompatibilityConfiguration.objects.offerable().order_by("canonical_key"))
            self.assertEqual(len(offerable), 6)
            for cfg in offerable:
                self.assertFalse(cfg.items.filter(product__is_synthetic=True).exists())
                self.assertEqual(cfg.status, ConfigStatus.VERIFIED)
                self.assertEqual(cfg.verification_problems(), [])

            # Build original ₹65,000 AM4 Ryzen 5 5600GT + LG Monitor quotation and run live optimization
            now = datetime(2026, 12, 23, 1, 45, 0, tzinfo=dt_tz.utc)
            BusinessPolicy.objects.update_or_create(key="default", defaults={"min_gross_margin_bps": 800})
            zone, _ = DeliveryZone.objects.update_or_create(
                pin_code="560001",
                defaults={
                    "enabled": True, "retailer_backed": True,
                    "net_fee_paise": 21186, "tax_bps": 1800, "net_cost_paise": 15000,
                    "lead_time_terms": "Local retailer van delivery within 24-48 hours",
                },
            )
            cust = Customer.objects.create(
                phone_e164="+919811112222", display_name="Demo Buyer", is_synthetic=False,
                opted_in_at=now - timedelta(days=2), opt_in_evidence="Written opt-in for qualification",
            )
            DeliveryAddress.objects.create(
                customer=cust, address_text="MG Road, Bengaluru", pin_code="560001",
                verified_by="retailer-staff", verified_at=now - timedelta(days=1),
                evidence_ref="ADDR-QUAL-1", active=True,
            )
            deal = Deal.objects.create(
                reference="DEAL-REAL-1", customer=cust, status=DealStatus.RECOVERY_ACTIVE,
                last_activity_at=now - timedelta(hours=30), recovery_started_at=now - timedelta(hours=1),
                is_synthetic=False,
            )
            orig_skus = [
                "CPU-R5-5600GT", "MB-B550M-VDHW", "RAM-LPX-16G-3200", "SSD-SN580-1T",
                "PSU-A550BN-550W", "CASE-MATREXX40", "MON-LG-24MR400B",
            ]
            orig_products = [Product.objects.get(sku=s) for s in orig_skus]
            priced = pricing.price_lines([(p, 1) for p in orig_products])
            self.assertEqual(priced["payable"], 6_500_000)  # exact ₹65,000.00 derived from sourced net + 18% GST!
            orig_quote = Quote.objects.create(
                deal=deal, reference="Q-REAL-1", version=1, kind=Quote.Kind.ORIGINAL,
                status=Quote.Status.ISSUED, issued_at=now - timedelta(hours=30),
                expires_at=now + timedelta(hours=42), total_payable_paise=priced["payable"],
            )
            for p, line in zip(orig_products, priced["lines"]):
                QuoteLine.objects.create(
                    quote=orig_quote, product=p, sku_snapshot=p.sku, name_snapshot=p.name,
                    quantity=1, unit_net_price_paise=p.net_unit_price_paise, tax_bps=p.tax_bps,
                    line_net_paise=line["net"], line_tax_paise=line["tax"],
                    unit_net_cost_paise=p.net_unit_cost_paise,
                )

            conv = ProviderConversation.objects.create(
                provider="kipps", provider_account=ORG_UUID, agent_id=AGENT_UUID,
                business_number=BIZ_PHONE, customer_phone=cust.phone_e164,
                deal=deal, customer=cust, created_at=now,
            )
            ev_prop = ProviderInboundMessage.objects.create(
                conversation=conv, provider_account=ORG_UUID, provider_record_id=800001,
                provider_message_id="wamid.HBgMOTE5ODExMTEyMjIyFQIAERgSUFJPUE9TQUwwMDAwMDAwMDAwMDA=",
                sender_phone=cust.phone_e164, text="Budget 54000 incl delivery, 16GB RAM, own monitor",
                received_at=now - timedelta(minutes=2), created_at=now,
            )
            req = {
                "fulfilment": "delivery", "destination_pin": "560001",
                "budget_paise": 5_400_000, "budget_includes_delivery": True,
                "min_ram_gb": 16, "owned_roles": ["monitor"],
            }
            norm_req, _missing = quoting.normalize_requirements(req)
            brief = QuoteRequirements.objects.create(
                deal=deal, revision=1, data=norm_req, live_source_event=ev_prop,
                created_at=now - timedelta(minutes=2), source="agent_hint", status="proposed",
                reference="BR-DEAL-REAL-1-r1", presentation_attempted_at=now - timedelta(minutes=2),
            )
            bp = kipps_evidence.brief_template_params(brief)
            brendered = kipps_evidence.render_template_body("dealrescue_requirement_brief_v1", bp)
            out_b = ProviderOutboundMessage.objects.create(
                conversation=conv, attempt_key=quoting.uuid.uuid5(quoting.uuid.UUID("5b0e2a52-6a1e-4a43-9f0b-2f7f3a1d9c11"), brief.reference),
                provider_record_id=800002,
                provider_message_id="wamid.HBgMOTE5ODExMTEyMjIyFQIAERgSQlJJRUYwMDAwMDAwMDAwMDAwMDA=",
                template_name="dealrescue_requirement_brief_v1", template_parameters=bp,
                rendered_body=brendered, provider_content=brendered,
                delivery_status="delivered", delivered_at=now - timedelta(minutes=1), created_at=now,
            )
            brief.live_presented_message = out_b
            brief.presented_at = now - timedelta(minutes=1)
            brief.presentation_watermark = 800002
            brief.save(update_fields=["live_presented_message", "presented_at", "presentation_watermark"])

            ev_conf = ProviderInboundMessage.objects.create(
                conversation=conv, provider_account=ORG_UUID, provider_record_id=800003,
                provider_message_id="wamid.HBgMOTE5ODExMTEyMjIyFQIAERgSQ09ORklSTTAwMDAwMDAwMDAwMDA=",
                sender_phone=cust.phone_e164, text="CONFIRM BR-DEAL-REAL-1-r1",
                received_at=now - timedelta(seconds=10), created_at=now,
            )

            code, data = quoting.find_alternatives(deal.pk, live_event_id=ev_conf.pk, now=now)
            self.assertEqual(code, "OK")
            self.assertEqual(len(data["candidates"]), 2)
            # #1 Intel LGA1700 Core i5-12400 (16GB / 500GB) <= ₹54,000, #2 AMD AM4 Ryzen 5 5500GT (16GB / 500GB)
            # Both 8GB builds rejected (<16GB) and both 5600GT builds rejected (>₹54,000)!
            c1, c2 = data["candidates"][0], data["candidates"][1]
            self.assertIn("i5-12400", c1["configuration"])
            self.assertEqual(c1["total_payable_paise"], 4_515_000)  # ₹44,900.01 + ₹249.99 delivery = ₹45,150.00
            self.assertIn("5500GT", c2["configuration"])
            self.assertEqual(c2["total_payable_paise"], 5_004_998)  # ₹49,799.99 + ₹249.99 delivery = ₹50,049.98
            self.assertEqual(c1["requirements_met"]["ram_gb"], 16)
            self.assertEqual(c2["requirements_met"]["ram_gb"], 16)

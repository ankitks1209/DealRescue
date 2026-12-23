"""Stage 1 commercial integrity: each finding reproduced through the supported
entry points (confirm_order, present_quote) against real PostgreSQL. Written
and run RED against 78cc972 before any production change; tests that pass
there are labelled CONTROL.
"""
import json
import threading
from types import SimpleNamespace

from django.db import transaction
from django.test import TestCase

from recovery.models import (
    CompatibilityConfiguration, ConfigurationItem, DeliveryZone, EscalationCase, Inventory, Order, Product, Quote, Reservation,
    SimulatedMessage,
)
from recovery.services import presentation, verification
from recovery.tests.helpers import complete_coverage, make_test_product
from recovery.tests.m34_support import Journey
from recovery.tests.test_m2_concurrency import Base, Runner, wait_for_lock_waiter
from recovery.tests.test_release_closure import confirm, prepared, refused


def reverify(cfg_id):
    cfg = CompatibilityConfiguration.objects.get(pk=cfg_id)
    verification.revoke_configuration(cfg_id, expected_revision=cfg.evidence_revision, actor="test-staff")
    return cfg


def verify_again(cfg_id, previous_revision):
    cfg = CompatibilityConfiguration.objects.get(pk=cfg_id)
    verification.verify_configuration(
        cfg_id, expected_previous_revision=previous_revision, evidence_reference="TEST-ONLY-EVIDENCE",
        evidence_revision=previous_revision + 1, verified_by="test-staff", coverage=complete_coverage(),
        verified_component_fingerprint=cfg.current_component_fingerprint())


def repoint_to_other_core(cfg_id):
    """Revoke, change the row's items to a different (unused) core and key,
    and verify it again: exactly what the Admin allows while unverified."""
    reverify(cfg_id)
    cfg = CompatibilityConfiguration.objects.get(pk=cfg_id)
    old_revision = cfg.evidence_revision
    items = {i.product.sku: i for i in ConfigurationItem.objects.filter(configuration_id=cfg_id).select_related("product")}
    items["RAM-16"].product = Product.objects.get(sku="RAM-8")
    items["RAM-16"].save()
    items["SSD-512"].product = Product.objects.get(sku="SSD-1T")
    items["SSD-512"].save()
    cfg.canonical_key = CompatibilityConfiguration.build_canonical_key(
        [(i.product.sku, i.quantity) for i in ConfigurationItem.objects.filter(configuration_id=cfg_id)
         .select_related("product")])
    cfg.save()
    verify_again(cfg_id, old_revision)


class CompatibilityIdentity(TestCase):
    def offered(self):
        j = Journey()
        quote = j.offer()
        return j, quote, j.accept(quote)

    def test_s1_verified_row_for_a_different_core_cannot_authorize_the_ordered_components(self):
        j, quote, event = self.offered()
        repoint_to_other_core(quote.candidate.configuration_id)
        exc = refused(lambda: confirm(j, quote, event))
        self.assertEqual(exc.code, "UNSUPPORTED_DATA")
        self.assertEqual(EscalationCase.objects.filter(reason="unsupported_requirement").count(), 1)  # refusal persisted
        self.assertEqual(Order.objects.count(), 0)
        self.assertEqual(Reservation.objects.count(), 0)
        self.assertEqual(Inventory.objects.exclude(reserved=0).count(), 0)

    def test_control_unchanged_components_reverified_still_confirm_at_the_committed_price(self):
        j, quote, event = self.offered()
        cfg = reverify(quote.candidate.configuration_id)
        verify_again(cfg.pk, cfg.evidence_revision)
        code, data = confirm(j, quote, event)
        self.assertEqual(code, "CONFIRMED")
        self.assertEqual(Order.objects.get().total_payable_paise, quote.total_payable_paise)

    def test_s1b_prepared_version_is_not_presented_for_a_repointed_row(self):
        j = Journey()
        quote = prepared(j)
        repoint_to_other_core(quote.candidate.configuration_id)
        refused(lambda: presentation.present_quote(quote.pk, transport=j.transport, now=j.t))
        self.assertEqual(Quote.objects.get(pk=quote.pk).status, Quote.Status.PREPARED)

    def test_s1c_optional_flag_does_not_remove_a_core_role_component_from_the_identity(self):
        j = Journey()
        gpu = make_test_product("GPU-T1", "gpu", is_optional=True)
        base = Quote.objects.filter(deal=j.deal).first() or j.offer()
        lines = [SimpleNamespace(sku_snapshot=l.sku_snapshot, quantity=l.quantity, product=l.product)
                 for l in base.lines.select_related("product")]
        lines.append(SimpleNamespace(sku_snapshot=gpu.sku, quantity=1, product=gpu))
        # no verified row exists for the core-plus-GPU set: it must not resolve to the row without the GPU
        from recovery.services import terms
        self.assertIsNone(terms.configuration_for(SimpleNamespace(candidate_id=None), lines))

    def test_s1d_the_locked_row_must_carry_the_quoted_key_in_the_final_decision(self):
        """The decision itself rejects a verified row whose key differs from the quoted core."""
        from recovery.services import terms
        j, quote, _event = self.offered()
        lines = terms.lines_of(quote)
        products = Product.objects.in_bulk([l.product_id for l in lines])
        cfg, policy, zone = terms.lock_terms(quote, lines)
        self.assertIsNone(terms.hard_terms_problem(quote.deal, quote, lines, products, cfg, policy, zone))
        other = CompatibilityConfiguration.objects.exclude(pk=cfg.pk).filter(status="verified").first()
        problem = terms.hard_terms_problem(quote.deal, quote, lines, products, other, policy, zone)
        self.assertEqual(problem.code, "UNSUPPORTED_DATA")


class DeliveryZoneIdentity(Base):
    def setUp(self):
        self.j = Journey()
        self.quote = self.j.offer()
        self.event = self.j.accept(self.quote)

    def edit_zone(self, release=None, reached=None):
        def run():
            with transaction.atomic():
                zone = DeliveryZone.objects.select_for_update().get(pin_code="999001")
                zone.pin_code = "999009"
                zone.save()
                if reached:
                    reached.set()
                    if not release.wait(30):
                        raise RuntimeError("never released")
        return run

    def test_s2_edit_committed_before_validation_prevents_an_unsupported_order(self):
        reached, release, run = threading.Event(), threading.Event(), Runner()
        run.start("edit", self.edit_zone(release, reached))
        self.assertTrue(reached.wait(10))
        run.start("confirm", lambda: refused(lambda: confirm(self.j, self.quote, self.event)))
        wait_for_lock_waiter()
        release.set()
        run.join()
        self.assertEqual(run.errors, {})
        self.assertEqual(run.results["confirm"].code, "DELIVERY_UNSUPPORTED")
        self.assertEqual(EscalationCase.objects.filter(reason="delivery_unsupported").count(), 1)  # refusal persisted
        self.assertEqual((Order.objects.count(), Reservation.objects.count()), (0, 0))
        self.assertEqual(Inventory.objects.exclude(reserved=0).count(), 0)

    def test_s2_order_committed_before_the_edit_succeeds(self):
        results = self.race("confirm", lambda: confirm(self.j, self.quote, self.event), "order.stock_reserved",
                            "edit", self.edit_zone())
        self.assertEqual(results["confirm"][0], "CONFIRMED")
        self.assertEqual(Order.objects.count(), 1)
        self.assertTrue(DeliveryZone.objects.filter(pin_code="999009").exists())


class DecisionEvidence(TestCase):
    def test_s3_acceptance_keeps_the_costs_policy_and_margins_it_decided_on(self):
        j = Journey()
        quote = j.offer()
        event = j.accept(quote)
        cpu, zone = Product.objects.get(sku="CPU-B1"), DeliveryZone.objects.get(pin_code="999001")
        Product.objects.filter(pk=cpu.pk).update(net_unit_cost_paise=cpu.net_unit_cost_paise + 111)
        DeliveryZone.objects.filter(pk=zone.pk).update(net_cost_paise=zone.net_cost_paise + 37)
        code, data = confirm(j, quote, event)
        self.assertEqual(code, "CONFIRMED")
        decided_cpu_cost, decided_delivery_cost = cpu.net_unit_cost_paise + 111, zone.net_cost_paise + 37
        # later changes must not alter what the order recorded
        Product.objects.filter(pk=cpu.pk).update(net_unit_cost_paise=cpu.net_unit_cost_paise + 5000)
        DeliveryZone.objects.filter(pk=zone.pk).update(net_cost_paise=zone.net_cost_paise + 900)
        order = Order.objects.get()
        self.assertEqual(order.evidence_version, 2)
        d = order.acceptance_evidence["decision"]
        by_sku = {l["sku"]: l for l in d["lines"]}
        self.assertEqual(by_sku["CPU-B1"]["unit_net_cost_paise"], decided_cpu_cost)
        self.assertEqual(d["delivery_net_cost_paise"], decided_delivery_cost)
        self.assertEqual(d["merchandise"]["cost_paise"], sum(l["quantity"] * l["unit_net_cost_paise"] for l in d["lines"]))
        self.assertEqual(d["merchandise"]["net_paise"], sum(l["line_net_paise"] for l in d["lines"]))
        self.assertEqual(d["combined"]["cost_paise"], d["merchandise"]["cost_paise"] + decided_delivery_cost)
        self.assertEqual(d["combined"]["net_paise"], d["merchandise"]["net_paise"] + d["delivery_net_paise"])
        self.assertTrue(d["merchandise"]["passes"] and d["combined"]["passes"])
        self.assertIn("policy_floor_bps", d)
        self.assertEqual(d["configuration"]["canonical_key"], quote.candidate.configuration.canonical_key)
        # private: absent from the customer response and every customer message
        public = json.dumps(data, default=str) + " ".join(SimulatedMessage.objects.values_list("body", flat=True))
        self.assertNotIn("decision", public)
        for private in (str(decided_cpu_cost), str(decided_delivery_cost)):
            self.assertNotIn(private, public)

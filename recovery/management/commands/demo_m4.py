"""M3/M4 demonstration harness (isolated demo database only; SIMULATED).

Runs the journeys through the real services, the worker cycle and the
simulated transport, and prints what is actually persisted. Stock is
changed only through services.inventory (stock loss / receipt), never by
overwriting reservations. It never touches the M2 demo records (DR-DEMO-*);
its own deals are DR-M4-*. Delivery addresses are SYNTHETIC and recorded by
the harness acting as retailer staff.

  --verify-synthetic  record SYNTHETIC demonstration compatibility evidence
                      for the four fixture configurations (never for the
                      unsupported one); not a retailer verification of real
                      hardware.
  --run               journeys A-J (see the report keys)
  --compare           bounded-versus-expanded comparison (read-only)
  --status            JSON of the persisted M3/M4 records and stock
  --reset-m4          release the DR-M4-* reservations through the staff
                      release service, then delete only DR-M4-* records
"""
import json
import uuid
from datetime import timedelta

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction
from django.utils import timezone

from recovery import db_guard
from recovery.models import (
    BusinessEvent, CompatibilityConfiguration, ConsentRecord, Customer, Deal, DeliveryAddress, EscalationCase,
    Inventory, LineDiscount, Order, Product, Quote, QuoteCandidate, QuoteRequirements, RecoveryAttempt, Reservation,
    Scenario, SimulatedConversation, SimulatedInboundMessage, SimulatedMessage,
)
from recovery.providers.simulated import SimulatedTransport
from recovery.services import (
    comparison, delivery, dispatch, escalation, inventory, orders, presentation, quoting, release, stop_intent,
    verification,
)
from recovery.services.deals import create_deal_with_original_quote, register_customer
from recovery.services.errors import ApiRefused

PREFIX = "DR-M4-"
STAFF = "SYNTHETIC demo retailer (demo_m4)"
COVERAGE = {area: {"status": "evidence", "detail": "SYNTHETIC demonstration evidence, not real hardware testing"}
            for area in ("bios", "memory", "storage", "physical", "thermal", "power", "graphics")}
COVERAGE["graphics"] = {"status": "not_applicable", "detail": "SYNTHETIC: integrated graphics in the synthetic CPUs"}
DEMO_CONFIGS = (  # the four fixture configurations that may be verified (X-MIXED-SOCKET never is)
    ("CPU-A1", "MB-A1", "RAM-16", "SSD-1T"), ("CPU-A1", "MB-A1", "RAM-16", "SSD-512"),
    ("CPU-B1", "MB-B1", "RAM-16", "SSD-512"), ("CPU-B1", "MB-B1", "RAM-8", "SSD-512"))
CORE_COMMON = ("PSU-1", "CASE-1")
REQUIREMENTS = {"fulfilment": "delivery", "budget_paise": 5_400_000, "budget_includes_delivery": True,
                "min_ram_gb": 16, "owned_roles": ["monitor"]}


def _refusal(call):
    try:
        return call()[0]
    except ApiRefused as exc:
        return exc.code


class Command(BaseCommand):
    help = __doc__

    def add_arguments(self, parser):
        parser.add_argument("--verify-synthetic", action="store_true")
        parser.add_argument("--run", action="store_true")
        parser.add_argument("--compare", action="store_true")
        parser.add_argument("--status", action="store_true")
        parser.add_argument("--reset-m4", action="store_true")

    def handle(self, *args, **o):
        if settings.DEALRESCUE_ENV != "demo":
            raise CommandError("demo_m4 runs only with DEALRESCUE_ENV=demo (current: %s)." % settings.DEALRESCUE_ENV)
        identity = db_guard.check_connection(connection)
        if o["reset_m4"]:
            db_guard.assert_destructive_allowed(identity, settings.DEALRESCUE_EXPECTED)
            self._reset()
        if o["verify_synthetic"]:
            self._verify()
        if o["run"]:
            self.stdout.write(json.dumps(self._run(), indent=2, default=str))
        if o["compare"]:
            self.stdout.write(json.dumps(comparison.compare(), indent=2, default=str))
        if o["status"]:
            self.stdout.write(json.dumps(self._status(), indent=2, default=str))

    # -- setup -----------------------------------------------------------------
    def _verify(self):
        done = []
        for items in DEMO_CONFIGS:
            key = CompatibilityConfiguration.build_canonical_key([(s, 1) for s in items + CORE_COMMON])
            cfg = CompatibilityConfiguration.objects.filter(canonical_key=key).first()
            if cfg is None:
                raise CommandError("fixture configuration %s is missing: run seed_demo first" % key)
            if cfg.status != "verified":
                verification.verify_configuration(
                    cfg.pk, expected_previous_revision=cfg.evidence_revision,
                    evidence_reference="SYNTHETIC-DEMO-EVIDENCE %s" % cfg.pk,
                    evidence_revision=(cfg.evidence_revision or 0) + 1,
                    verified_by="SYNTHETIC demo harness (not a retailer verification)", coverage=COVERAGE,
                    verified_component_fingerprint=cfg.current_component_fingerprint(), source="demo_m4")
            done.append(key)
        self.stdout.write("synthetic demonstration evidence recorded for %d configurations" % len(done))

    def _deal(self, suffix, phone, name, address=True):
        now = timezone.now()
        brief = Scenario.objects.get(key="primary_delivered_54000").brief
        lines = [(Product.objects.get(sku=l["sku"]), l["qty"]) for l in brief["original_lines"]]
        customer = Customer.objects.filter(phone_e164=phone).first() or register_customer(
            phone, display_name=name, now=now - timedelta(minutes=5), source="seed",
            opt_in_evidence="SYNTHETIC demo consent record")
        if address and delivery.active_address(customer.pk) is None:
            delivery.verify_address(customer.pk, address_text="SYNTHETIC demo address for %s" % name,
                                    pin_code="999001", verified_by=STAFF, evidence_ref="SYNTHETIC demo phone call")
        # issued two idle thresholds ago, so the worker finds it due now (demo idle threshold: 15 s)
        return create_deal_with_original_quote(customer, PREFIX + suffix, lines,
                                               now=now - timedelta(seconds=settings.RECOVERY["IDLE_SECONDS"] * 2))

    def _start(self, suffix, phone, name, transport, address=True):
        deal = self._deal(suffix, phone, name, address)
        dispatch.run_cycle(transport=transport)
        return deal, SimulatedConversation.objects.filter(deal=deal).first()

    def _say(self, conv, text):
        return stop_intent.receive_inbound(conv, reference="%s-IN-%s" % (conv.reference, uuid.uuid4().hex[:12]),
                                           author="customer", text=text)

    def _brief(self, deal, conv, transport, requirements, text):
        """The model's hint is proposed as a brief; the customer confirms it
        exactly; the search runs on the confirmation. Returns (code, data, brief)."""
        objection = self._say(conv, text)
        code, data = quoting.find_alternatives(deal.pk, requirements=dict(requirements),
                                               source_event_ref=objection.reference, transport=transport)
        brief = {"proposal_code": code, "brief_ref": data.get("brief_ref"), "presented": data.get("presented")}
        if code in ("REQUIREMENTS_UNCONFIRMED", "REQUIREMENT_CHANGE_UNVERIFIED") and data.get("presented"):
            ok = self._say(conv, "CONFIRM %s" % data["brief_ref"])
            code, data = quoting.find_alternatives(deal.pk, source_event_ref=ok.reference, transport=transport)
            brief["confirmed"] = QuoteRequirements.objects.get(reference=brief["brief_ref"]).status == "confirmed"
        return code, data, brief

    def _offer(self, deal, conv, transport, present_with=None):
        code, found, brief = self._brief(deal, conv, transport, REQUIREMENTS,
                                         "Too expensive. Budget 54000 with delivery, I already own a monitor, 16 GB RAM.")
        if code != "OK":
            return code, found, None
        _c, quote = quoting.create_revised_quote(deal.pk, candidate_ref=found["candidates"][0]["candidate_ref"])
        _p, quote = presentation.present_quote(quote.pk, transport=present_with or transport)
        found["brief"] = brief
        return code, found, quote

    def _confirm(self, deal, quote, event):
        return lambda: orders.confirm_order(deal.pk, offer_ref=quote.reference, customer_event_ref=event.reference)

    # -- journeys --------------------------------------------------------------
    def _run(self):
        if not CompatibilityConfiguration.objects.offerable().exists():
            raise CommandError("no verified configuration: run demo_m4 --verify-synthetic first")
        if Deal.objects.filter(reference__startswith=PREFIX).exists():
            raise CommandError("DR-M4-* records exist: run demo_m4 --reset-m4 first")
        now = timezone.now()
        others = [d.reference for d in Deal.objects.exclude(reference__startswith=PREFIX)
                  if dispatch.eligibility(d, now)[0]]
        if others:  # the worker cycle processes every due deal; never touch the M2 demo journeys
            raise CommandError("other deals are due for recovery and would be processed too: %s" % ", ".join(others))
        t = SimulatedTransport()
        j = {}
        j["A_recovery_to_order_and_duplicate_confirmation"] = self._journey_a(t)
        j["B_no_feasible_offer"] = self._journey_b(t)
        j["C_stock_unavailable_at_confirmation"] = self._journey_c(t)
        j["D_invalid_and_stale_acceptance"] = self._journey_d(t)
        j["E_competing_reservations_for_the_last_unit"] = self._journey_e(t)
        j["F_customer_stop"] = self._journey_f(t)
        j["G_customer_decline"] = self._journey_g(t)
        j["H_retailer_release"] = self._journey_h()
        j["I_original_quotation_accepted"] = self._journey_i(t)
        j["J_pending_presentation"] = self._journey_j(t)
        j["K_expired_acceptance"] = self._journey_k(t)
        return {"simulated": True, "journeys": j, "state": self._status()}

    def _journey_a(self, t):
        deal, conv = self._start("A", "+919000000201", "SYNTHETIC M4 customer A", t)
        attempt = RecoveryAttempt.objects.get(deal=deal)
        code, found, quote = self._offer(deal, conv, t)
        accept = self._say(conv, "CONFIRM %s" % quote.reference)
        ccode, confirmed = self._confirm(deal, quote, accept)()
        before = (self._stock(), BusinessEvent.objects.count(), Order.objects.count())
        retries = [self._confirm(deal, quote, accept)()[0] for _ in range(2)]
        brief = QuoteRequirements.objects.get(reference=found["brief"]["brief_ref"])
        return {
            "worker_outreach": {"state": attempt.state, "simulated": attempt.is_simulated},
            "requirement_brief": dict(found["brief"], status=brief.status, data=brief.data,
                                      confirmed_by=brief.confirmed_event.reference),
            "find_alternatives": {"code": code, "ranked_totals_paise": [c["total_payable_paise"]
                                                                        for c in found["candidates"]],
                                  "combinations": found["combinations"], "proven_minimum": found["proven_minimum"],
                                  "rejected": [(r["configuration"], r["total_payable_paise"], r["reasons"])
                                               for r in found["rejected"]]},
            "revised_quote": {"offer_ref": quote.reference, "status": quote.status,
                              "total_payable_paise": quote.total_payable_paise,
                              "customer_message": presentation.offer_text(quote)},
            "confirm_order": {"code": ccode, "order": confirmed["order_ref"],
                              "payment_status": confirmed["payment_status"], "reservation": confirmed["reservation"],
                              "acceptance_evidence_keys": sorted(Order.objects.get(
                                  reference=confirmed["order_ref"]).acceptance_evidence)},
            "duplicate_confirmations": {"codes": retries, "no_effect": before == (
                self._stock(), BusinessEvent.objects.count(), Order.objects.count())},
        }

    def _journey_b(self, t):
        deal, conv = self._start("B", "+919000000202", "SYNTHETIC M4 customer B", t)
        code, found, _brief = self._brief(deal, conv, t, dict(REQUIREMENTS, budget_paise=4_000_000),
                                          "I can only spend 40000")
        case, _created = escalation.escalate(deal.pk, reason="unsupported_requirement", source="agent_function",
                                             summary="no verified configuration within 40,000", transport=t,
                                             is_simulated=True)
        return {"find_alternatives": {"code": code, "candidates": len(found["candidates"]),
                                      "combinations": found["combinations"], "complete": found["complete"]},
                "escalation_case": case.reference, "deal_status": Deal.objects.get(pk=deal.pk).status,
                "orders": Order.objects.filter(deal=deal).count()}

    def _make_unavailable(self, sku, keep):
        """Stock loss through the inventory service until ``keep`` units are available."""
        inv = Inventory.objects.get(product__sku=sku)
        lose = inv.on_hand - inv.reserved - keep
        if lose > 0:
            inventory.record_stock_loss(sku, lose, actor=STAFF, reason="SYNTHETIC demo: units sold elsewhere")
        return lose

    def _restore(self, sku, quantity):
        if quantity > 0:
            inventory.record_stock_receipt(sku, quantity, actor=STAFF, reason="SYNTHETIC demo: stock restored")

    def _journey_c(self, t):
        deal, conv = self._start("C", "+919000000203", "SYNTHETIC M4 customer C", t)
        _code, _found, quote = self._offer(deal, conv, t)
        accept = self._say(conv, "CONFIRM %s" % quote.reference)
        lost = self._make_unavailable("CPU-B1", keep=0)
        try:
            before = self._stock()
            code = _refusal(self._confirm(deal, quote, accept))
            return {"confirm_code": code, "units_lost_through_the_inventory_service": lost,
                    "stock_unchanged_by_the_refusal": self._stock() == before,
                    "orders": Order.objects.filter(deal=deal).count(),
                    "case": EscalationCase.objects.filter(deal=deal, status="open").values_list("reference",
                                                                                                flat=True).first(),
                    "deal_status": Deal.objects.get(pk=deal.pk).status}
        finally:
            self._restore("CPU-B1", lost)

    def _journey_d(self, t):
        deal, conv = self._start("D", "+919000000204", "SYNTHETIC M4 customer D", t)
        _code, _found, quote = self._offer(deal, conv, t)
        generic = self._say(conv, "yes ok")
        wrong = self._say(conv, "CONFIRM Q-DR-M4-X-v9")
        out = {"generic_yes": _refusal(self._confirm(deal, quote, generic)),
               "wrong_reference": _refusal(self._confirm(deal, quote, wrong))}
        stale_accept = self._say(conv, "CONFIRM %s" % quote.reference)
        # the customer confirms a tighter budget; the old offer is bound to the superseded brief
        self._brief(deal, conv, t, dict(REQUIREMENTS, budget_paise=5_380_000), "Actually my budget is 53800")
        out["acceptance_of_stale_terms"] = _refusal(self._confirm(deal, quote, stale_accept))
        out["orders"] = Order.objects.filter(deal=deal).count()
        return out

    def _journey_e(self, t):
        first, conv1 = self._start("E1", "+919000000205", "SYNTHETIC M4 customer E1", t)
        second, conv2 = self._start("E2", "+919000000206", "SYNTHETIC M4 customer E2", t)
        _c, _f, q1 = self._offer(first, conv1, t)
        _c, _f, q2 = self._offer(second, conv2, t)
        a1, a2 = self._say(conv1, "CONFIRM %s" % q1.reference), self._say(conv2, "CONFIRM %s" % q2.reference)
        lost = self._make_unavailable("CPU-B1", keep=1)
        try:
            c1 = _refusal(self._confirm(first, q1, a1))
            c2 = _refusal(self._confirm(second, q2, a2))
            inv = Inventory.objects.get(product__sku="CPU-B1")
            return {"first": c1, "second": c2, "CPU-B1_on_hand_reserved": (inv.on_hand, inv.reserved),
                    "orders": Order.objects.filter(deal__in=[first, second]).count(),
                    "second_case": EscalationCase.objects.filter(deal=second, status="open").exists(),
                    "note": "sequential here; the concurrent race is qualified in test_m4_concurrency"}
        finally:
            self._restore("CPU-B1", lost)

    def _journey_f(self, t):
        deal, conv = self._start("F", "+919000000207", "SYNTHETIC M4 customer F", t)
        self._say(conv, "STOP")
        event = self._say(conv, "hello again")
        outcome = _refusal(lambda: quoting.find_alternatives(deal.pk, requirements=dict(REQUIREMENTS),
                                                             source_event_ref=event.reference))
        later = self._deal("F2", "+919000000207", "SYNTHETIC M4 customer F")
        dispatch.run_cycle(transport=t)
        return {"customer_suppressed": Customer.objects.get(pk=deal.customer_id).opted_out_at is not None,
                "deal_status": Deal.objects.get(pk=deal.pk).status, "find_alternatives": outcome,
                "second_deal_outreach_attempts": RecoveryAttempt.objects.filter(deal=later).count(),
                "orders": Order.objects.filter(deal__in=[deal, later]).count()}

    def _journey_g(self, t):
        deal, conv = self._start("G", "+919000000208", "SYNTHETIC M4 customer G", t)
        _c, _f, quote = self._offer(deal, conv, t)
        accept = self._say(conv, "CONFIRM %s" % quote.reference)
        decline = self._say(conv, "No thanks, not interested")
        withdrawn = _refusal(self._confirm(deal, quote, accept))
        closed = stop_intent.close_recovery(conv, decline.reference, "decline")[0]
        return {"confirm_after_decline": withdrawn, "close_recovery_decline": closed,
                "deal_status": Deal.objects.get(pk=deal.pk).status,
                "customer_still_consented": Customer.objects.get(pk=deal.customer_id).opted_out_at is None,
                "orders": Order.objects.filter(deal=deal).count()}

    def _journey_h(self):
        order = Order.objects.get(deal__reference=PREFIX + "A")
        before = self._stock()["CPU-B1"]
        _o, released = release.release_reservation(order.pk, actor=STAFF, reason="SYNTHETIC demo: customer called")
        after = self._stock()["CPU-B1"]
        _o, again = release.release_reservation(order.pk, actor=STAFF, reason="repeat")
        order.refresh_from_db()
        return {"order": order.reference, "released": released, "repeat_released": again,
                "CPU-B1_before_after_repeat": (before, after, self._stock()["CPU-B1"]),
                "order_status": order.status, "payment_status": order.payment_status,
                "deal_status": order.deal.status}

    def _journey_i(self, t):
        deal, conv = self._start("I", "+919000000209", "SYNTHETIC M4 customer I", t, address=False)
        original = Quote.objects.get(deal=deal, kind="original")
        pcode, original = presentation.present_quote(original.pk, transport=t)
        accept = self._say(conv, "CONFIRM %s" % original.reference)
        code, data = self._confirm(deal, original, accept)()
        return {"present_original": pcode, "confirm": code, "total_payable_paise": data["total_payable_paise"],
                "fulfilment": Order.objects.get(deal=deal).fulfilment, "payment_status": data["payment_status"],
                "reservation": data["reservation"]}

    def _journey_j(self, t):
        deal, conv = self._start("J", "+919000000210", "SYNTHETIC M4 customer J", t)
        pending = SimulatedTransport(delivery="pending")  # the provider accepted it; delivery not confirmed
        _c, _f, quote = self._offer(deal, conv, t, present_with=pending)
        accept = self._say(conv, "CONFIRM %s" % quote.reference)
        return {"quote_status": Quote.objects.get(pk=quote.pk).status,
                "presentation_state": Quote.objects.get(pk=quote.pk).presentation_state,
                "confirm_code": _refusal(self._confirm(deal, quote, accept)),
                "orders": Order.objects.filter(deal=deal).count()}

    def _journey_k(self, t):
        deal, conv = self._start("K", "+919000000211", "SYNTHETIC M4 customer K", t)
        _c, _f, quote = self._offer(deal, conv, t)
        accept = self._say(conv, "CONFIRM %s" % quote.reference)
        late = quote.expires_at + timedelta(seconds=1)
        code = _refusal(lambda: orders.confirm_order(deal.pk, offer_ref=quote.reference,
                                                     customer_event_ref=accept.reference, now=late))
        return {"offer_expires_at": quote.expires_at, "decision_time": late,
                "note": "SIMULATED clock: the confirmation decision is evaluated at expiry + 1 s",
                "confirm_code": code, "orders": Order.objects.filter(deal=deal).count(),
                "case": EscalationCase.objects.filter(deal=deal, status="open").values_list("reason", flat=True).first()}

    # -- state -----------------------------------------------------------------
    def _stock(self):
        return {i.product.sku: (i.on_hand, i.reserved) for i in Inventory.objects.select_related("product")}

    def _status(self):
        now = timezone.now()
        return {
            "orders": [{"order": o.reference, "deal": o.deal.reference, "status": o.status,
                        "payment_status": o.payment_status, "total_payable_paise": o.total_payable_paise,
                        "review_overdue": o.review_overdue(now), "reservation_status": o.reservation.status,
                        "reservation": [(l.product.sku, l.quantity) for l in o.reservation.lines.select_related(
                            "product").order_by("product__sku")]}
                       for o in Order.objects.select_related("deal", "reservation").order_by("id")],
            "quotes": [(q.reference, q.kind, q.status, q.total_payable_paise)
                       for q in Quote.objects.filter(deal__reference__startswith=PREFIX).exclude(
                           kind="original", status="issued").order_by("id")],
            "open_cases": list(EscalationCase.objects.filter(status="open").values_list("reference",
                                                                                         "deal__reference", "reason")),
            "stock_with_holds": {s: v for s, v in self._stock().items() if v[1]},
        }

    def _reset(self):
        deals = list(Deal.objects.filter(reference__startswith=PREFIX))
        for order in Order.objects.filter(deal__in=deals):
            release.release_reservation(order.pk, actor="demo_m4 --reset-m4", reason="demo reset")
        with transaction.atomic():
            customers = {d.customer_id for d in deals}
            Reservation.objects.filter(order__deal__in=deals).delete()
            Order.objects.filter(deal__in=deals).delete()
            LineDiscount.objects.filter(deal__in=deals).delete()
            Quote.objects.filter(deal__in=deals, kind="revised").update(replaces=None)
            Quote.objects.filter(deal__in=deals, kind="revised").delete()
            QuoteCandidate.objects.filter(deal__in=deals).delete()
            QuoteRequirements.objects.filter(deal__in=deals).delete()
            SimulatedInboundMessage.objects.filter(conversation__deal__in=deals).delete()
            Quote.objects.filter(deal__in=deals).update(presented_message=None, presented_at=None, status="issued")
            SimulatedMessage.objects.filter(conversation__deal__in=deals).delete()
            SimulatedConversation.objects.filter(deal__in=deals).delete()
            BusinessEvent.objects.filter(deal__in=deals).delete()
            BusinessEvent.objects.filter(customer_id__in=customers, deal__isnull=True).delete()
            EscalationCase.objects.filter(deal__in=deals).delete()
            RecoveryAttempt.objects.filter(deal__in=deals).delete()
            Quote.objects.filter(deal__in=deals).delete()
            Deal.objects.filter(pk__in=[d.pk for d in deals]).delete()
            DeliveryAddress.objects.filter(customer_id__in=customers).delete()
            ConsentRecord.objects.filter(customer_id__in=customers).delete()
            Customer.objects.filter(pk__in=customers).delete()
        self.stdout.write("reset: %d DR-M4-* deals removed; their reservations were released first" % len(deals))

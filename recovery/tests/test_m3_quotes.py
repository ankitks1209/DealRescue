"""M3: quotation optimization, ranking and revised quotes.

Amounts are hand-derived in m34_support (not computed with production
helpers). The search domain is the retailer-verified configuration
allowlist; compatibility evidence in these tests is synthetic TEST-ONLY.
"""
from datetime import timedelta

from django.db import transaction
from django.test import TestCase

from recovery.models import (
    BusinessPolicy, CompatibilityConfiguration, Customer, Deal, DealStatus, DeliveryZone, Product, Quote,
    QuoteCandidate, QuoteLine, SimulatedMessage,
)
from recovery.services import dispatch, escalation, presentation, quoting
from recovery.services.errors import ApiRefused
from recovery.tests.helpers import DAY, M2_NOW, mark_verified_for_test
from recovery.tests.m34_support import (
    CONFIGS, DEMO_REQ, Journey, RUPEE, TOTAL, config_key, ensure_catalogue, stock, verify_address,
)


def labels(data, key="candidates"):
    return [c["configuration"] for c in data[key]]


def totals(data):
    return [c["total_payable_paise"] for c in data["candidates"]]


class DemoScenario(TestCase):
    """Customer budget 54,000 delivered, owns a monitor, 16 GB mandatory."""

    def setUp(self):
        self.j = Journey()

    def test_valid_affordable_configuration_is_found_with_actual_totals(self):
        code, data = self.j.find()
        self.assertEqual(code, "OK")
        self.assertTrue(data["complete"] and data["proven_minimum"])
        self.assertEqual(totals(data), [TOTAL["B"]])  # 53,750: the only configuration within the budget
        top = data["candidates"][0]
        self.assertEqual(top["changed_roles"], ["cpu", "motherboard", "storage"])
        self.assertEqual(top["removed_items"], ["MON-1"])
        self.assertEqual(top["previous_total_payable_paise"], 65_000 * RUPEE)
        self.assertEqual(top["reference_total_payable_paise"], TOTAL["A"])  # original without monitor, delivered
        self.assertEqual(top["savings_vs_reference_paise"], TOTAL["A"] - TOTAL["B"])  # 4,000
        self.assertEqual(top["savings_vs_previous_paise"], (65_000 - 53_750) * RUPEE)
        self.assertEqual(top["budget"]["headroom_paise"], 250 * RUPEE)
        self.assertEqual(top["delivery_payable_paise"], 250 * RUPEE)
        self.assertEqual(top["merchandise_payable_paise"], 53_500 * RUPEE)
        self.assertEqual(top["requirements_met"]["ram_gb"], 16)
        self.assertEqual({"cpu": (["CPU-A1"], ["CPU-B1"]), "motherboard": (["MB-A1"], ["MB-B1"]),
                          "storage": (["SSD-1T"], ["SSD-512"])},
                         {c["role"]: (c["from"], c["to"]) for c in top["changes"]})

    def test_cheaper_8gb_configuration_is_rejected_for_the_mandatory_ram(self):
        _code, data = self.j.find()
        rejected = {r["configuration"]: r for r in data["rejected"]}
        b8 = [r for r in data["rejected"] if r["total_payable_paise"] == TOTAL["B8"]]
        self.assertEqual(len(b8), 1)
        self.assertEqual(b8[0]["reasons"], ["ram_below_minimum:8<16"])
        self.assertNotIn(TOTAL["B8"], totals(data))

    def test_configurations_above_the_delivery_inclusive_budget_are_rejected(self):
        _code, data = self.j.find()
        over = {r["total_payable_paise"]: r["reasons"] for r in data["rejected"]}
        self.assertEqual(over[TOTAL["A"]], ["over_budget:%d>%d" % (TOTAL["A"], 54_000 * RUPEE)])
        self.assertEqual(over[TOTAL["A512"]], ["over_budget:%d>%d" % (TOTAL["A512"], 54_000 * RUPEE)])

    def test_budget_boundary_is_inclusive_and_delivery_is_part_of_it(self):
        self.assertEqual(self.j.find(budget_paise=TOTAL["B"], verified=True)[0], "OK")
        code, data = self.j.find(budget_paise=TOTAL["B"] - 1, verified=True)
        self.assertEqual(code, "NO_FEASIBLE_OFFER")
        # The same budget measured on merchandise alone (53,500) passes.
        code, data = self.j.find(budget_paise=53_500 * RUPEE, budget_includes_delivery=False, verified=True)
        self.assertEqual((code, totals(data)), ("OK", [TOTAL["B"]]))

    def test_looser_budget_ranks_by_full_payable_price_and_returns_up_to_three(self):
        code, data = self.j.find(budget_paise=70_000 * RUPEE, verified=True)
        self.assertEqual(code, "OK")
        self.assertEqual(totals(data), [TOTAL["B"], TOTAL["A512"], TOTAL["A"]])
        self.assertEqual([c["rank"] for c in data["candidates"]], [1, 2, 3])
        code, data = self.j.find(budget_paise=70_000 * RUPEE, min_ram_gb=None, verified=True)
        self.assertEqual(totals(data), [TOTAL["B8"], TOTAL["B"], TOTAL["A512"]])  # capped at three

    def test_search_is_deterministic(self):
        first = self.j.find(budget_paise=70_000 * RUPEE, verified=True)[1]
        second = self.j.find(budget_paise=70_000 * RUPEE, verified=True)[1]
        strip = lambda d: [(c["candidate_ref"], c["total_payable_paise"]) for c in d["candidates"]]
        self.assertEqual(strip(first), strip(second))  # same requirements: same persisted candidates

    def test_unsupported_unverified_and_revoked_configurations_are_never_offered(self):
        _code, data = self.j.find(budget_paise=70_000 * RUPEE, verified=True)
        keys = {QuoteCandidate.objects.get(reference=c["candidate_ref"]).canonical_key for c in data["candidates"]}
        mixed = CompatibilityConfiguration.build_canonical_key(
            [(s, 1) for s in ("CPU-A1", "MB-B1", "RAM-16", "SSD-512", "PSU-1", "CASE-1")])
        self.assertFalse(any("CPU-A1:1" in k and "MB-B1:1" in k for k in keys))
        self.assertEqual(CompatibilityConfiguration.objects.get(canonical_key=mixed).status, "unsupported")
        from recovery.services.verification import revoke_configuration

        cfg = CompatibilityConfiguration.objects.get(canonical_key=config_key("B"))
        revoke_configuration(cfg.pk, expected_revision=cfg.evidence_revision, actor="test")
        code, data = self.j.find()
        self.assertEqual(code, "NO_FEASIBLE_OFFER")  # B-SWAP was the only affordable one; nothing else is invented
        self.assertEqual(data["candidates"], [])

    def test_no_verified_configuration_is_unsupported_data_not_a_guess(self):
        from recovery.services.verification import revoke_configuration

        for cfg in CompatibilityConfiguration.objects.filter(status="verified"):
            revoke_configuration(cfg.pk, expected_revision=cfg.evidence_revision, actor="test")
        code, data = self.j.find()
        self.assertEqual((code, data["candidates"]), ("UNSUPPORTED_DATA", []))

    def test_out_of_stock_configuration_is_rejected_with_a_structured_outcome(self):
        stock("CPU-B1", on_hand=0)  # all five units sold elsewhere (integrity cycle: holds belong to orders)
        code, data = self.j.find()
        self.assertEqual(code, "NO_FEASIBLE_OFFER")
        reasons = [r["reasons"] for r in data["rejected"] if r["total_payable_paise"] == TOTAL["B"]]
        self.assertEqual(reasons, [["out_of_stock:CPU-B1"]])
        self.assertTrue(data["complete"])
        self.assertFalse(data["proven_minimum"])

    def test_pickup_has_no_delivery_charge_and_budget_applies_to_merchandise(self):
        code, data = self.j.find(fulfilment="pickup", destination_pin=None, budget_paise=58_000 * RUPEE, verified=True)
        self.assertEqual(code, "OK")
        self.assertEqual(totals(data), [53_500 * RUPEE, 55_000 * RUPEE, 57_500 * RUPEE])
        self.assertTrue(all(c["delivery_payable_paise"] == 0 for c in data["candidates"]))

    def test_clarification_and_delivery_outcomes(self):
        # Corrected setup (integrity cycle, F20): delivery now needs a retailer-verified address, so the PIN
        # comes from that address. The outcomes asserted are unchanged.
        code, data = self.j.find(fulfilment=None, destination_pin=None)
        self.assertEqual((code, data["missing"]), ("NEED_CLARIFICATION", ["fulfilment"]))
        unverified = Journey(address=False)
        code, data = unverified.find(destination_pin=None)
        self.assertEqual((code, data["missing"]), ("NEED_CLARIFICATION", ["verified_delivery_address"]))
        for pin in ("999002", "123456"):  # disabled zone; unknown zone
            customer = Journey(address=False)
            verify_address(customer.cid, pin=pin)
            code, data = customer.find(destination_pin=pin)
            self.assertEqual((code, data["candidates"]), ("DELIVERY_UNSUPPORTED", []))

    def test_search_bound_gives_search_incomplete_and_persists_no_candidate(self):
        from django.conf import settings
        from django.test import override_settings

        with override_settings(RECOVERY=dict(settings.RECOVERY, SEARCH_MAX_COMBINATIONS=2)):
            code, data = self.j.find(budget_paise=70_000 * RUPEE, verified=True)
        self.assertEqual(code, "SEARCH_INCOMPLETE")
        self.assertEqual((data["complete"], data["proven_minimum"], data["candidates"]), (False, False, []))
        self.assertEqual(data["scanned"], 2)
        self.assertEqual(QuoteCandidate.objects.count(), 0)  # an incomplete search never becomes an offer

    def test_unknown_or_malformed_requirements_are_validation_errors(self):
        event = self.j.say("budget is 54000")
        for bad in ({"fulfilment": "delivery", "destination_pin": "999001", "discount_percent": 20},
                    {"fulfilment": "courier"}, {"fulfilment": "pickup", "budget_paise": "54000"},
                    {"fulfilment": "pickup", "min_ram_gb": True}, {"fulfilment": "pickup", "permitted_removals": "MON-1"},
                    {"fulfilment": "pickup", "permitted_substitution_roles": ["monitor"]}, "x"):
            with self.subTest(bad=bad), self.assertRaises(quoting.RequirementsInvalid):
                quoting.find_alternatives(self.j.deal.pk, requirements=bad, source_event_ref=event.reference,
                                          now=self.j.t)

    def test_role_substitution_can_be_restricted(self):
        code, data = self.j.find(budget_paise=70_000 * RUPEE, permitted_substitution_roles=["storage"], verified=True)
        # Corrected expectation (integrity cycle, F13/F14): the monitor is a permitted (optional) removal, so
        # keeping it is a combination too; A/512 GB with the monitor (62,750) is now the third candidate.
        self.assertEqual(totals(data), [TOTAL["A512"], TOTAL["A"], TOTAL["A512"] + 7_500 * RUPEE])
        reasons = [r["reasons"] for r in data["rejected"] if r["total_payable_paise"] == TOTAL["B"]]
        self.assertEqual(reasons, [["role_change_not_permitted:cpu,motherboard"]])

    def test_requirement_sets_are_versioned_and_reused_when_unchanged(self):
        self.j.find()
        self.j.find()
        self.assertEqual(self.j.deal.requirement_sets.count(), 1)
        self.j.find(budget_paise=70_000 * RUPEE, verified=True)
        self.assertEqual(self.j.deal.requirement_sets.count(), 2)
        self.assertEqual(self.j.deal.requirement_sets.order_by("revision").last().revision, 2)

    def test_retained_accessory_is_kept_when_not_removed(self):
        code, data = self.j.find(permitted_removals=None, budget_paise=80_000 * RUPEE, verified=True)
        top = data["candidates"][0]
        self.assertEqual(top["removed_items"], [])
        self.assertIn("MON-1", [l["sku"] for l in top["lines"]])
        self.assertEqual(top["total_payable_paise"], TOTAL["B"] + 7_500 * RUPEE)


class FinancialPolicy(TestCase):
    def setUp(self):
        self.j = Journey()

    def test_merchandise_margin_floor_is_enforced(self):
        BusinessPolicy.objects.filter(key="default").update(min_gross_margin_bps=1500)  # fixture margin is 12%
        code, data = self.j.find(budget_paise=70_000 * RUPEE, verified=True)
        self.assertEqual((code, data["candidates"]), ("NO_FEASIBLE_OFFER", []))
        self.assertTrue(all("merchandise_margin_below_policy" in r["reasons"] for r in data["rejected"]))

    def test_combined_margin_fails_independently_of_merchandise_margin(self):
        DeliveryZone.objects.filter(pin_code="999001").update(net_cost_paise=300_000)  # delivery sold below cost
        code, data = self.j.find(budget_paise=70_000 * RUPEE, verified=True)
        self.assertEqual(code, "NO_FEASIBLE_OFFER")
        for reasons in (r["reasons"] for r in data["rejected"]):
            self.assertIn("combined_margin_below_policy", reasons)
            self.assertNotIn("merchandise_margin_below_policy", reasons)
        # The same catalogue sold for pickup passes: only the delivery service broke the combined test.
        self.assertEqual(self.j.find(fulfilment="pickup", destination_pin=None, budget_paise=70_000 * RUPEE, verified=True)[0], "OK")

    def test_the_engine_has_no_discount_input_and_never_reduces_a_price(self):
        _code, data = self.j.find(budget_paise=70_000 * RUPEE, verified=True)
        for cand in data["candidates"]:
            merch = sum(l["line_payable_paise"] for l in cand["lines"])
            self.assertEqual(merch, cand["merchandise_payable_paise"])
        # prices are exactly catalogue price plus half-up line tax
        b = {l["sku"]: l["line_payable_paise"] for l in data["candidates"][0]["lines"]}
        self.assertEqual(b["CPU-B1"], 17_500 * RUPEE)
        self.assertEqual(b["PSU-1"], 6_000 * RUPEE)

    def test_no_private_cost_or_margin_is_exposed(self):
        code, data = self.j.find(budget_paise=70_000 * RUPEE, verified=True)
        blob = str(data).lower()
        for secret in ("cost", "margin_bps", "net_unit_cost"):
            self.assertNotIn(secret, blob.replace("combined_margin_below_policy", "").replace(
                "merchandise_margin_below_policy", ""))


class RankingOrder(TestCase):
    def test_tie_breaks_follow_the_approved_policy(self):
        cand = lambda total, prefs, roles, key: {"total": total, "prefs_met": prefs, "changed": roles,
                                                 "canonical_key": key}
        ordered = [cand(100, 1, ["a"], "B:1"), cand(100, 1, ["a"], "C:1"), cand(100, 0, [], "A:1"),
                   cand(101, 2, [], "A:1")]
        import itertools

        for perm in itertools.permutations(ordered):
            self.assertEqual(sorted(perm, key=quoting.rank_key), ordered)
        # price first; then more preferences; then fewer changed roles; then SKU/quantity order
        self.assertEqual(sorted([cand(100, 1, ["a", "b"], "A:1"), cand(100, 1, ["a"], "Z:1"),
                                 cand(100, 2, ["a", "b", "c"], "Z:1")], key=quoting.rank_key)[0]["prefs_met"], 2)

    def test_preferences_are_counted_but_never_outrank_a_lower_price(self):
        j = Journey()
        code, data = j.find(fulfilment="pickup", destination_pin=None, budget_paise=70_000 * RUPEE,
                            preferences={"storage_min_gb": 1000})
        prefs = [c["requirements_met"]["preferences_met"] for c in data["candidates"]]
        self.assertEqual(prefs, [0, 0, 1])  # price ordering still comes first; the SSD-1T configuration meets it


class RevisedQuotes(TestCase):
    def setUp(self):
        self.j = Journey()
        self.code, self.data = self.j.find()
        self.cand_ref = self.data["candidates"][0]["candidate_ref"]
        self.t = self.j.t

    def prepare(self, now=None):
        return quoting.create_revised_quote(self.j.deal.pk, candidate_ref=self.cand_ref, now=now or self.t)[1]

    def test_revised_quote_persists_exact_terms_and_preserves_the_original(self):
        original = Quote.objects.get(deal=self.j.deal, kind="original")
        snapshot = (original.total_payable_paise, original.status, original.lines.count())
        quote = self.prepare()
        self.assertEqual((quote.kind, quote.version, quote.status, quote.reference),
                         ("revised", 2, "prepared", "Q-%s-v2" % self.j.deal.reference))
        self.assertEqual(quote.total_payable_paise, TOTAL["B"])
        self.assertEqual(quote.expires_at - quote.issued_at, timedelta(hours=24))
        self.assertEqual((quote.fulfilment, quote.destination_pin, quote.delivery_net_paise,
                          quote.delivery_tax_paise), ("delivery", "999001", 22_321, 2_679))
        self.assertEqual(sorted((l.sku_snapshot, l.quantity) for l in quote.lines.all()),
                         sorted((s, 1) for s in CONFIGS["B"] + ("PSU-1", "CASE-1")))
        self.assertEqual(sum(l.line_payable_paise for l in quote.lines.all()) + 25_000, quote.total_payable_paise)
        original.refresh_from_db()
        self.assertEqual((original.total_payable_paise, original.status, original.lines.count()), snapshot)
        self.assertIsNone(quote.presented_at)

    def test_preparing_is_idempotent_for_the_same_candidate(self):
        first, second = self.prepare(), self.prepare()
        self.assertEqual(first.pk, second.pk)
        self.assertEqual(Quote.objects.filter(deal=self.j.deal, kind="revised").count(), 1)

    def test_presentation_requires_verified_outbound_evidence(self):
        quote = self.prepare()
        code, quote = presentation.present_quote(quote.pk, transport=self.j.transport, now=self.t)
        self.assertEqual((code, quote.status), ("OK", "presented"))
        msg = quote.presented_message
        self.assertEqual(msg.body, presentation.offer_text(quote))
        self.assertIn("CONFIRM %s" % quote.reference, msg.body)
        self.assertIn("INR 53,750.00", msg.body)
        self.assertEqual(presentation.present_quote(quote.pk, transport=self.j.transport, now=self.t)[0], "OK")
        self.assertEqual(SimulatedMessage.objects.filter(body=msg.body).count(), 1)  # idempotent send

    def test_unverified_send_leaves_the_quote_prepared(self):
        # Corrected setup (integrity cycle, F23): a provider rejection now opens a retailer review, which
        # stops automation on that deal, so each behaviour uses its own journey. Assertions unchanged.
        from recovery.providers.simulated import SimulatedTransport

        for behaviour in ("reject", "timeout_not_received"):
            with self.subTest(send=behaviour):
                j = Journey()
                _c, data = j.find()
                quote = quoting.create_revised_quote(j.deal.pk, candidate_ref=data["candidates"][0]["candidate_ref"],
                                                     now=j.t)[1]
                code, quote = presentation.present_quote(quote.pk, transport=SimulatedTransport(send=behaviour),
                                                         now=j.t)
                self.assertEqual((code, quote.status, quote.presented_message_id), ("OFFER_NOT_PRESENTED", "prepared",
                                                                                   None))

    def test_new_version_supersedes_the_previous_unaccepted_one(self):
        first = self.prepare()
        presentation.present_quote(first.pk, transport=self.j.transport, now=self.t)
        _code, data = self.j.find(budget_paise=70_000 * RUPEE, verified=True)
        second = quoting.create_revised_quote(self.j.deal.pk, candidate_ref=data["candidates"][1]["candidate_ref"],
                                              now=self.t)[1]
        first.refresh_from_db()
        self.assertEqual((first.status, second.status, second.version), ("superseded", "prepared", 3))
        with self.assertRaises(ApiRefused) as ctx:
            presentation.present_quote(first.pk, transport=self.j.transport, now=self.t)
        self.assertEqual(ctx.exception.code, "OFFER_EXPIRED_OR_SUPERSEDED")
        with self.assertRaises(ApiRefused) as ctx:  # the superseded version's candidate cannot be reused
            quoting.create_revised_quote(self.j.deal.pk, candidate_ref=self.cand_ref, now=self.t)
        self.assertEqual(ctx.exception.code, "OFFER_EXPIRED_OR_SUPERSEDED")

    def test_expired_quote_cannot_be_presented(self):
        quote = self.prepare()
        with self.assertRaises(ApiRefused) as ctx:
            presentation.present_quote(quote.pk, transport=self.j.transport, now=quote.expires_at)  # exclusive
        self.assertEqual(ctx.exception.code, "OFFER_EXPIRED_OR_SUPERSEDED")
        quote.refresh_from_db()
        self.assertEqual(quote.status, "prepared")

    def test_candidate_goes_stale_when_data_changes(self):
        Product.objects.filter(sku="CPU-B1").update(net_unit_price_paise=1_700_000)
        with self.assertRaises(ApiRefused) as ctx:
            self.prepare()
        self.assertEqual((ctx.exception.status, ctx.exception.code), (409, "STALE_CANDIDATE"))
        self.assertFalse(Quote.objects.filter(deal=self.j.deal, kind="revised").exists())
        # a fresh search sees the new price and, with the 54,000 budget, finds nothing feasible
        self.assertEqual(self.j.find()[0], "NO_FEASIBLE_OFFER")

    def test_candidate_goes_stale_on_a_price_change_even_if_still_affordable(self):
        Product.objects.filter(sku="CPU-B1").update(net_unit_price_paise=1_484_051)  # +1,000 paise, still < budget
        with self.assertRaises(ApiRefused) as ctx:
            self.prepare()
        self.assertEqual((ctx.exception.status, ctx.exception.code), (409, "STALE_CANDIDATE"))
        self.assertFalse(Quote.objects.filter(deal=self.j.deal, kind="revised").exists())
        code, data = self.j.find()  # a fresh search prices the offer at the current catalogue
        self.assertEqual((code, data["candidates"][0]["total_payable_paise"]), ("OK", TOTAL["B"] + 1_180))

    def test_suppressed_customer_gets_no_offers_even_without_an_open_deal_closure(self):
        # a deal created after the opt-out is still open (record_opt_out closed only the earlier ones)
        Customer.objects.filter(pk=self.j.cid).update(opted_out_at=M2_NOW)
        with self.assertRaises(ApiRefused) as ctx:
            self.prepare()
        self.assertEqual((ctx.exception.status, ctx.exception.code), (409, "OPTED_OUT"))
        self.assertEqual(Deal.objects.get(pk=self.j.deal.pk).status, DealStatus.RECOVERY_ACTIVE)

    def test_candidate_goes_stale_when_requirements_change(self):
        self.j.find(budget_paise=70_000 * RUPEE, verified=True)  # a new requirements revision
        with self.assertRaises(ApiRefused) as ctx:
            self.prepare()
        self.assertEqual(ctx.exception.code, "STALE_CANDIDATE")

    def test_cross_deal_and_forged_candidates_are_refused(self):
        other = Journey()
        with self.assertRaises(ApiRefused) as ctx:
            quoting.create_revised_quote(other.deal.pk, candidate_ref=self.cand_ref, now=self.t)
        self.assertEqual(ctx.exception.status, 403)
        event = other.say("hello")
        with self.assertRaises(ApiRefused) as ctx:  # another deal's customer event is not a source
            quoting.find_alternatives(self.j.deal.pk, requirements=dict(DEMO_REQ), source_event_ref=event.reference,
                                      now=self.t)
        self.assertEqual(ctx.exception.status, 403)
        agent = self.j.say("budget 54000", author="agent")
        with self.assertRaises(ApiRefused):
            quoting.find_alternatives(self.j.deal.pk, requirements=dict(DEMO_REQ), source_event_ref=agent.reference,
                                      now=self.t)

    def test_no_offers_for_opted_out_escalated_or_closed_deals(self):
        deal = self.j.deal
        escalation.escalate(deal.pk, reason="other", source="staff", now=self.t)
        for call in (lambda: self.prepare(),
                     lambda: quoting.find_alternatives(deal.pk, requirements=dict(DEMO_REQ),
                                                       source_event_ref=self.j.say("x").reference, now=self.t)):
            with self.assertRaises(ApiRefused) as ctx:
                call()
            self.assertEqual(ctx.exception.code, "ESCALATED")

    def test_stop_evidence_blocks_new_offers(self):
        self.j.say("STOP", now=self.t)
        with self.assertRaises(ApiRefused) as ctx:
            self.prepare()
        self.assertEqual(ctx.exception.code, "OPTED_OUT")

    def test_live_revised_quote_keeps_an_otherwise_expiring_deal_alive(self):
        j = Journey()
        original = Quote.objects.get(deal=j.deal, kind="original")
        now = original.expires_at - timedelta(hours=1)  # the revised quote outlives the original
        quote = j.offer(now=now)
        late = original.expires_at + timedelta(minutes=1)
        self.assertLess(late, quote.expires_at)
        self.assertNotIn(j.deal.pk, dispatch.expire_active(late))  # (the setUp deal has no revised quote)
        self.assertEqual(Deal.objects.get(pk=j.deal.pk).status, DealStatus.RECOVERY_ACTIVE)
        self.assertIn(j.deal.pk, dispatch.expire_active(quote.expires_at))  # expiry is exclusive

"""Stage 5 optimization correctness: behavioral RED -> GREEN tests against real
PostgreSQL covering:
  - Mechanism A (Prior ID 7): consistent locked search snapshot (catalogue +
    verified configurations + products + inventory); no mixed reads across
    concurrent receipt + verification.
  - Mechanism B (Prior ID 8): search deadline enforced across lock waits,
    early-return branches, enumeration, and persistence.
  - Mechanism C (Prior ID 11): truthful comparison verdicts when any scope is
    incomplete or undetermined.
"""
import threading
import time
from datetime import timedelta
from unittest import mock

from django.conf import settings
from django.db import connection, connections, transaction
from django.test import TestCase, TransactionTestCase, override_settings

from recovery.models import (
    CompatibilityConfiguration, ConfigStatus, ConfigurationItem, Customer, Deal, DeliveryZone, EscalationCase,
    Inventory, Product, QuoteCandidate, QuoteRequirements, Role,
)
from recovery.services import _hooks, comparison, dispatch, inventory, quoting, verification
from recovery.tests.helpers import mark_verified_for_test
from recovery.tests.m34_support import DEMO_REQ, Journey, RUPEE, SIM, TOTAL, config_key, stock
from recovery.tests.test_m2_concurrency import Gate, Runner, wait_for_lock_waiter
from recovery.tests.test_release_closure import refused


def _backend_pid():
    with connection.cursor() as cur:
        cur.execute("SELECT pg_backend_pid()")
        return cur.fetchone()[0]


def _make_unverified_config_with_zero_stock_cpu():
    """Create a fresh unverified configuration C-NEW using a brand-new SKU
    CPU-NEW whose initial stock is 0 and delivered total is INR 52,500
    (cheaper than INR 54,000, 16 GB RAM, valid margin)."""
    cpu_new = Product.objects.create(
        sku="CPU-NEW",
        name="SYNTHETIC New Value Processor",
        role=Role.CPU,
        family="B",
        net_unit_price_paise=1_377_119,  # ~16,250 INR tax-incl (1,250 cheaper than CPU-B1 -> 52,500 delivered)
        net_unit_cost_paise=1_050_000,
        tax_bps=1800,
        active=True,
        delivery_eligible=True,
        is_optional=False,
        is_synthetic=True,
        manufacturer="SYNTHETIC",
        hardware_model="SYN-CPU-NEW",
        part_number="SYN-PN-CPU-NEW",
        attributes={"socket": "AM5", "integrated_graphics": True, "cooler_included": True},
    )
    Inventory.objects.create(product=cpu_new, on_hand=0, reserved=0)
    skus = ("CPU-NEW", "MB-B1", "RAM-16", "SSD-512", "PSU-1", "CASE-1")
    key = CompatibilityConfiguration.build_canonical_key([(s, 1) for s in skus])
    cfg = CompatibilityConfiguration.objects.create(
        canonical_key=key, label="B-NEW-VALUE", family="B", status=ConfigStatus.UNVERIFIED,
    )
    for sku in skus:
        ConfigurationItem.objects.create(configuration=cfg, product=Product.objects.get(sku=sku), quantity=1)
    return cpu_new, cfg


def _confirm_demo_brief(j, **override):
    """Propose and confirm requirements via the supported customer-authority
    path, then return a fresh customer message for subsequent searches."""
    req = dict(DEMO_REQ, **override)
    req = {k: v for k, v in req.items() if v is not None}
    code, data = j.find(**override)
    assert code == "OK", (code, data)
    return req


@override_settings(INTEGRATION_SIMULATOR_SECRET=SIM)
class ConsistentSearchDomain(TransactionTestCase):
    def test_a1_receipt_then_verify_between_stock_and_domain_reads_never_rejects_new_config_as_out_of_stock(self):
        j = Journey()
        req = _confirm_demo_brief(j)
        _cpu_new, cfg_new = _make_unverified_config_with_zero_stock_cpu()
        event = j.say("please search again", j.t + timedelta(seconds=30))

        pids = {}
        real_search = quoting.search

        def interleave_receipt_and_verify(ctx, deadline=None):
            pids["search"] = _backend_pid()
            errors = []

            def worker():
                try:
                    pids["staff"] = _backend_pid()
                    # Staff receives stock FIRST, then verifies C-NEW on a separate PG connection.
                    # At no point in time was C-NEW both verified and out of stock.
                    inventory.record_stock_receipt("CPU-NEW", 5, actor="staff-a", reason="TEST-ONLY shipment")
                    cfg_fresh = CompatibilityConfiguration.objects.get(pk=cfg_new.pk)
                    mark_verified_for_test(cfg_fresh)
                except Exception as exc:  # noqa: BLE001
                    errors.append(exc)
                finally:
                    connections.close_all()

            t = threading.Thread(target=worker)
            t.start()
            t.join(timeout=15)
            self.assertFalse(t.is_alive(), "concurrent staff receipt/verify timed out")
            self.assertEqual(errors, [], "concurrent staff receipt/verify raised: %r" % (errors,))
            return real_search(ctx, deadline)

        with mock.patch("recovery.services.quoting.search", side_effect=interleave_receipt_and_verify):
            code, data = quoting.find_alternatives(
                j.deal.pk, requirements=req, source_event_ref=event.reference,
                now=j.t + timedelta(seconds=31), transport=j.transport,
            )

        self.assertNotEqual(pids["search"], pids["staff"], "must exercise two distinct PostgreSQL connections")
        self.assertEqual(code, "OK")
        rejected_new = [r for r in data["rejected"] if r["configuration"] == "B-NEW-VALUE"]
        self.assertEqual(
            rejected_new, [],
            "impossible mixed snapshot: newly verified B-NEW-VALUE was rejected as %r despite having stock "
            "throughout its verified lifetime" % (rejected_new,),
        )
        # Either the pre-verification snapshot (53,750) or coherent post-verification snapshot (52,500) is valid.
        self.assertIn(data["candidates"][0]["total_payable_paise"], (TOTAL["B"], 52_500 * RUPEE))

    def test_a1_search_holds_for_share_on_inventory_rows_in_postgres(self):
        j = Journey()
        req = _confirm_demo_brief(j)
        event = j.say("show options", j.t + timedelta(seconds=30))
        cpu_b1_id = Product.objects.get(sku="CPU-B1").pk

        entered_search = threading.Event()
        release_search = threading.Event()
        real_search = quoting.search

        def hold_snapshot(ctx, deadline=None):
            entered_search.set()
            self.assertTrue(release_search.wait(10), "timed out waiting to release search")
            return real_search(ctx, deadline)

        def run_search():
            with mock.patch("recovery.services.quoting.search", side_effect=hold_snapshot):
                return quoting.find_alternatives(
                    j.deal.pk, requirements=req, source_event_ref=event.reference,
                    now=j.t + timedelta(seconds=31), transport=j.transport,
                )

        def lock_inventory_only():
            # Directly acquire FOR UPDATE on recovery_inventory (without touching recovery_product)
            # to prove search itself holds FOR SHARE on recovery_inventory.
            with transaction.atomic():
                return Inventory.objects.select_for_update().get(product_id=cpu_b1_id).on_hand

        run = Runner()
        run.start("search", run_search)
        self.assertTrue(entered_search.wait(10), "search never reached evaluation")
        run.start("inv_writer", lock_inventory_only)
        wait_for_lock_waiter(timeout=1.5)
        release_search.set()
        run.join()

        self.assertEqual(run.errors, {})
        self.assertNotEqual(run.pids["search"], run.pids["inv_writer"])
        self.assertEqual(run.results["search"][0], "OK")
        self.assertEqual(run.results["search"][1]["candidates"][0]["total_payable_paise"], TOTAL["B"])

    def test_a2_revoked_configuration_is_refused_during_recompute(self):
        j = Journey()
        code, data = j.find()
        self.assertEqual(code, "OK")
        cand_ref = data["candidates"][0]["candidate_ref"]
        cfg_b = CompatibilityConfiguration.objects.get(canonical_key=config_key("B"))
        verification.revoke_configuration(
            cfg_b.pk, expected_revision=cfg_b.evidence_revision, actor="staff-a", reason="TEST-ONLY revoke",
        )
        exc = refused(lambda: quoting.create_revised_quote(j.deal.pk, candidate_ref=cand_ref, now=j.t + timedelta(seconds=10)))
        self.assertEqual(exc.code, "STALE_CANDIDATE")

    def test_control_a3_approved_53750_scenario_through_http_api(self):
        j = Journey(real_clock=True)
        # Approved scenario: max INR 54,000 including delivery, customer owns monitor, 16 GB RAM min.
        req = {
            "fulfilment": "delivery", "destination_pin": "999001", "budget_paise": 54_000 * RUPEE,
            "budget_includes_delivery": True, "min_ram_gb": 16, "owned_roles": ["monitor"],
        }
        e1 = j.say("My max budget is 54000 delivered, I already own a monitor, need 16 GB RAM")
        r1 = j.api("find_alternatives", {"requirements": req, "source_event_ref": e1.reference})
        self.assertEqual(r1.status_code, 200)
        b1 = r1.json()
        self.assertEqual(b1["code"], "REQUIREMENTS_UNCONFIRMED")
        self.assertTrue(b1["data"]["presented"])

        e2 = j.say("CONFIRM %s" % b1["data"]["brief_ref"])
        r2 = j.api("find_alternatives", {"source_event_ref": e2.reference})
        self.assertEqual(r2.status_code, 200)
        b2 = r2.json()
        self.assertEqual(b2["code"], "OK")
        self.assertTrue(b2["data"]["complete"])
        self.assertTrue(b2["data"]["proven_minimum"])
        self.assertEqual(len(b2["data"]["candidates"]), 1)
        self.assertEqual(b2["data"]["candidates"][0]["total_payable_paise"], TOTAL["B"])  # 53,750
        self.assertEqual(b2["data"]["candidates"][0]["delivery_payable_paise"], 250 * RUPEE)
        by_cfg = {r["configuration"]: r for r in b2["data"]["rejected"]}
        lbl = {k: CompatibilityConfiguration.objects.get(canonical_key=config_key(k)).label for k in ("A", "A512", "B8")}
        self.assertEqual(by_cfg[lbl["A"]]["total_payable_paise"], TOTAL["A"])             # 57,750
        self.assertEqual(by_cfg[lbl["A512"]]["total_payable_paise"], TOTAL["A512"])       # 55,250
        self.assertEqual(by_cfg[lbl["B8"]]["total_payable_paise"], TOTAL["B8"])           # 49,250
        self.assertTrue(any("ram_below_minimum" in reason for reason in by_cfg[lbl["B8"]]["reasons"]))


class BoundedSearchExecution(TransactionTestCase):
    def test_b1_lock_wait_exhausting_deadline_before_empty_configs_returns_search_incomplete(self):
        j = Journey(verify=("B",))
        req = _confirm_demo_brief(j)
        event = j.say("search again", j.t + timedelta(seconds=30))
        cfg_b = CompatibilityConfiguration.objects.get(canonical_key=config_key("B"))
        before_cands = QuoteCandidate.objects.filter(deal=j.deal).count()

        gate, run = Gate("revoker"), Runner()

        def revoke_only_config():
            return verification.revoke_configuration(
                cfg_b.pk, expected_revision=cfg_b.evidence_revision, actor="staff-a", reason="TEST-ONLY revoke",
            )

        def run_search():
            with override_settings(RECOVERY=dict(settings.RECOVERY, SEARCH_MAX_SECONDS=0.15)):
                return quoting.find_alternatives(
                    j.deal.pk, requirements=req, source_event_ref=event.reference,
                    now=j.t + timedelta(seconds=31), transport=j.transport,
                )

        with _hooks.installed(**{"verification.locked": gate}):
            run.start("revoker", revoke_only_config)
            self.assertTrue(gate.reached.wait(10), "revoker never acquired configuration lock")
            run.start("search", run_search)
            wait_for_lock_waiter(timeout=5)
            time.sleep(0.25)  # exceed SEARCH_MAX_SECONDS while blocked on configuration FOR SHARE lock
            gate.release.set()
            run.join()

        self.assertEqual(run.errors, {})
        self.assertNotEqual(run.pids["revoker"], run.pids["search"])
        code, data = run.results["search"]
        self.assertEqual(code, "SEARCH_INCOMPLETE", "empty-domain early return bypassed search deadline: %r" % (data,))
        self.assertFalse(data["complete"])
        self.assertFalse(data["proven_minimum"])
        self.assertEqual(data["candidates"], [])
        self.assertIsNotNone(data["case_reference"])
        self.assertEqual(EscalationCase.objects.get(deal=j.deal).reason, "other")
        self.assertEqual(QuoteCandidate.objects.filter(deal=j.deal).count(), before_cands)

    def test_b1_lock_wait_exhausting_deadline_before_disabled_zone_returns_search_incomplete(self):
        j = Journey()
        req = _confirm_demo_brief(j)
        event = j.say("search again", j.t + timedelta(seconds=30))
        zone_pk = DeliveryZone.objects.get(pin_code="999001").pk
        before_cands = QuoteCandidate.objects.filter(deal=j.deal).count()

        locked = threading.Event()
        release = threading.Event()

        def disable_zone_slowly():
            with transaction.atomic():
                z = DeliveryZone.objects.select_for_update().get(pk=zone_pk)
                locked.set()
                self.assertTrue(release.wait(10))
                z.enabled = False
                z.save(update_fields=["enabled"])

        def run_search():
            with override_settings(RECOVERY=dict(settings.RECOVERY, SEARCH_MAX_SECONDS=0.15)):
                return quoting.find_alternatives(
                    j.deal.pk, requirements=req, source_event_ref=event.reference,
                    now=j.t + timedelta(seconds=31), transport=j.transport,
                )

        run = Runner()
        run.start("zone_edit", disable_zone_slowly)
        self.assertTrue(locked.wait(10), "zone_edit never acquired zone lock")
        run.start("search", run_search)
        wait_for_lock_waiter(timeout=5)
        time.sleep(0.25)  # exceed SEARCH_MAX_SECONDS while blocked on DeliveryZone FOR SHARE lock
        release.set()
        run.join()

        self.assertEqual(run.errors, {})
        self.assertNotEqual(run.pids["zone_edit"], run.pids["search"])
        code, data = run.results["search"]
        self.assertEqual(code, "SEARCH_INCOMPLETE", "disabled-zone early return bypassed search deadline: %r" % (data,))
        self.assertFalse(data["complete"])
        self.assertFalse(data["proven_minimum"])
        self.assertEqual(data["candidates"], [])
        self.assertIsNotNone(data["case_reference"])
        self.assertEqual(EscalationCase.objects.get(deal=j.deal).reason, "other")
        self.assertEqual(QuoteCandidate.objects.filter(deal=j.deal).count(), before_cands)

    def test_b1_lock_wait_on_customer_deal_counts_against_search_deadline(self):
        j = Journey()
        req = _confirm_demo_brief(j)
        event = j.say("search again", j.t + timedelta(seconds=30))
        before_cands = QuoteCandidate.objects.filter(deal=j.deal).count()

        locked = threading.Event()
        release = threading.Event()

        def hold_customer_lock():
            with transaction.atomic():
                Customer.objects.select_for_update().get(pk=j.cid)
                locked.set()
                self.assertTrue(release.wait(10))

        def run_search():
            with override_settings(RECOVERY=dict(settings.RECOVERY, SEARCH_MAX_SECONDS=0.15)):
                return quoting.find_alternatives(
                    j.deal.pk, requirements=req, source_event_ref=event.reference,
                    now=j.t + timedelta(seconds=31), transport=j.transport,
                )

        run = Runner()
        run.start("holder", hold_customer_lock)
        self.assertTrue(locked.wait(10))
        run.start("search", run_search)
        wait_for_lock_waiter(timeout=5)
        time.sleep(0.25)  # exceed SEARCH_MAX_SECONDS while waiting on Customer lock
        release.set()
        run.join()

        self.assertEqual(run.errors, {})
        self.assertNotEqual(run.pids["holder"], run.pids["search"])
        code, data = run.results["search"]
        self.assertEqual(code, "SEARCH_INCOMPLETE", "Customer lock wait bypassed search deadline: %r" % (data,))
        self.assertFalse(data["complete"])
        self.assertFalse(data["proven_minimum"])
        self.assertEqual(data["candidates"], [])
        self.assertIsNotNone(data["case_reference"])
        self.assertEqual(QuoteCandidate.objects.filter(deal=j.deal).count(), before_cands)

    def test_b2_deadline_exhausted_during_enumeration_and_persistence_preserves_existing_candidates(self):
        j = Journey()
        code, first = j.find()
        self.assertEqual(code, "OK")
        existing_ref = first["candidates"][0]["candidate_ref"]
        self.assertEqual(QuoteCandidate.objects.filter(deal=j.deal).count(), 1)

        # Confirm a new valid budget (56,000) so a second search would persist a new candidate row.
        tight_req = dict(DEMO_REQ, budget_paise=56_000 * RUPEE)
        p_event = j.say("Actually up to 56000 is fine", j.t + timedelta(seconds=20))
        p_code, p_data = quoting.find_alternatives(
            j.deal.pk, requirements=tight_req, source_event_ref=p_event.reference,
            now=j.t + timedelta(seconds=21), transport=j.transport,
        )
        self.assertEqual(p_code, "REQUIREMENT_CHANGE_UNVERIFIED")
        c_event = j.say("CONFIRM %s" % p_data["brief_ref"], j.t + timedelta(seconds=25))

        # Exhaust deadline during enumeration right AFTER evaluating the first eligible combination.
        clock = [0.0]
        real_evaluate = quoting.evaluate

        def slow_after_eligible(ctx, cfg, dropped):
            cand, reasons, total = real_evaluate(ctx, cfg, dropped)
            if cand is not None:
                clock[0] = 100.0
            return cand, reasons, total

        with override_settings(RECOVERY=dict(settings.RECOVERY, SEARCH_MAX_SECONDS=2.0)), \
                mock.patch("recovery.services.quoting.time.monotonic", lambda: clock[0]), \
                mock.patch("recovery.services.quoting.evaluate", side_effect=slow_after_eligible):
            code2, data2 = quoting.find_alternatives(
                j.deal.pk, requirements=tight_req, source_event_ref=c_event.reference,
                now=j.t + timedelta(seconds=26), transport=j.transport,
            )

        self.assertEqual(code2, "SEARCH_INCOMPLETE")
        self.assertFalse(data2["complete"])
        self.assertFalse(data2["proven_minimum"])
        self.assertEqual(data2["candidates"], [])
        self.assertGreaterEqual(data2["feasible_found"], 1,
                                "must distinguish incomplete search with eligible results from none")
        self.assertIsNotNone(data2["case_reference"])
        # Existing valid candidate from the earlier completed search is preserved; zero new rows persisted.
        self.assertEqual(list(QuoteCandidate.objects.filter(deal=j.deal).values_list("reference", flat=True)),
                         [existing_ref])

        # Also verify persistence-phase exhaustion rolls back a NEW candidate while preserving the existing one.
        EscalationCase.objects.filter(deal=j.deal).delete()
        Deal.objects.filter(pk=j.deal.pk).update(status="recovery_active")
        r_event = j.say("try again", j.t + timedelta(seconds=40))
        clock[0] = 0.0
        real_get_or_create = QuoteCandidate.objects.get_or_create

        def slow_persist(*args, **kwargs):
            row, created = real_get_or_create(*args, **kwargs)
            self.assertTrue(created, "test must exercise rollback of a genuinely new candidate row")
            clock[0] = 100.0
            return row, created

        with override_settings(RECOVERY=dict(settings.RECOVERY, SEARCH_MAX_SECONDS=2.0)), \
                mock.patch("recovery.services.quoting.time.monotonic", lambda: clock[0]), \
                mock.patch.object(QuoteCandidate.objects, "get_or_create", side_effect=slow_persist):
            code3, data3 = quoting.find_alternatives(
                j.deal.pk, requirements=tight_req, source_event_ref=r_event.reference,
                now=j.t + timedelta(seconds=41), transport=j.transport,
            )

        self.assertEqual(code3, "SEARCH_INCOMPLETE")
        self.assertFalse(data3["complete"])
        self.assertEqual(data3["candidates"], [])
        self.assertEqual(list(QuoteCandidate.objects.filter(deal=j.deal).values_list("reference", flat=True)),
                         [existing_ref])

        # Direct empty-domain search with already-expired deadline must return SEARCH_INCOMPLETE, not UNSUPPORTED_DATA.
        empty_ctx = {"configs": [], "optional": [], "scope": "expanded", "original": quoting.Original.of_deal(j.deal),
                     "original_core": []}
        expired = quoting.search(empty_ctx, deadline=time.monotonic() - 1.0)
        self.assertEqual((expired["code"], expired["complete"], expired["feasible_found"]),
                         ("SEARCH_INCOMPLETE", False, 0))

    def test_b3_controls_complete_infeasible_and_opted_out_after_lock_wait(self):
        # Control 1: complete search with no eligible candidate -> NO_FEASIBLE_OFFER, complete=True, feasible_found=0.
        j1 = Journey()
        code, data = j1.find(budget_paise=10_000 * RUPEE)
        self.assertEqual(code, "NO_FEASIBLE_OFFER")
        self.assertTrue(data["complete"])
        self.assertFalse(data["proven_minimum"])
        self.assertEqual((data["candidates"], data["feasible_found"]), ([], 0))

        # Control 2: customer STOP / opt-out during a long Customer lock wait is NEVER masked by SEARCH_INCOMPLETE.
        j2 = Journey()
        req = _confirm_demo_brief(j2)
        event = j2.say("search again", j2.t + timedelta(seconds=30))
        locked = threading.Event()
        release = threading.Event()

        def opt_out_slowly():
            with transaction.atomic():
                Customer.objects.select_for_update().get(pk=j2.cid)
                locked.set()
                self.assertTrue(release.wait(10))
                dispatch.record_opt_out(j2.cid, source="customer_message", evidence_ref="STOP-RACE",
                                        now=j2.t + timedelta(seconds=31))

        def run_search():
            with override_settings(RECOVERY=dict(settings.RECOVERY, SEARCH_MAX_SECONDS=0.15)):
                return refused(lambda: quoting.find_alternatives(
                    j2.deal.pk, requirements=req, source_event_ref=event.reference,
                    now=j2.t + timedelta(seconds=32), transport=j2.transport,
                ))

        run = Runner()
        run.start("optout", opt_out_slowly)
        self.assertTrue(locked.wait(10))
        run.start("search", run_search)
        wait_for_lock_waiter(timeout=5)
        time.sleep(0.25)
        release.set()
        run.join()

        self.assertEqual(run.errors, {})
        self.assertEqual(run.results["search"].code, "OPTED_OUT")


class TruthfulComparison(TestCase):
    def test_c1_incomplete_bounded_pickup_does_not_claim_incremental_recovery(self):
        Journey()
        real_search = quoting.search

        def incomplete_bounded(ctx, deadline=None):
            if ctx["scope"] == "bounded":
                return real_search(ctx, deadline=time.monotonic() - 1.0)
            return real_search(ctx, deadline=deadline)

        with mock.patch("recovery.services.quoting.search", side_effect=incomplete_bounded):
            report = comparison.compare()

        comb = report["combined"]
        self.assertEqual(comb["bounded_pickup"]["code"], "SEARCH_INCOMPLETE")
        self.assertEqual(comb["expanded"]["code"], "OK")
        self.assertTrue(
            comb["incremental_recovery"].startswith("inconclusive"),
            "incomplete bounded pickup falsely claimed definitive recovery: %r" % (comb["incremental_recovery"],),
        )
        self.assertFalse(comb["conclusive"])
        self.assertEqual(comb["verdict"], "inconclusive")

        cat = report["catalogue_only"]
        self.assertEqual(cat["bounded"]["code"], "SEARCH_INCOMPLETE")
        self.assertFalse(cat["bounded"]["complete"])
        self.assertFalse(cat["bounded"]["proven"])
        self.assertFalse(cat["conclusive"])
        self.assertEqual(cat["verdict"], "inconclusive")
        self.assertIsNone(cat["expanded_saves_paise"])

    def test_c1_incomplete_expanded_with_and_without_eligible_results_is_inconclusive(self):
        Journey()
        # Case 1: incomplete with zero eligible combinations scanned (limit=0).
        with override_settings(RECOVERY=dict(settings.RECOVERY, SEARCH_MAX_COMBINATIONS=0)):
            r0 = comparison.compare()
        self.assertTrue(
            r0["combined"]["incremental_recovery"].startswith("inconclusive"),
            "incomplete expanded falsely claimed no incremental recovery: %r" % (r0["combined"]["incremental_recovery"],),
        )
        for section in ("catalogue_only", "delivery_only", "combined"):
            self.assertFalse(r0[section]["conclusive"], "%s must be inconclusive at limit=0" % section)
            self.assertEqual(r0[section]["verdict"], "inconclusive")
        self.assertIsNone(r0["catalogue_only"]["expanded_saves_paise"])
        self.assertIsNone(r0["delivery_only"]["delivery_adds_paise"])
        self.assertEqual(r0["combined"]["expanded"]["code"], "SEARCH_INCOMPLETE")
        self.assertEqual((r0["combined"]["expanded"]["complete"], r0["combined"]["expanded"]["proven"]), (False, False))
        self.assertIsNone(r0["combined"]["expanded"]["best"])
        self.assertEqual(r0["combined"]["expanded"]["feasible_found"], 0)

        # Case 2: incomplete AFTER finding at least one eligible combination in expanded scope.
        real_evaluate = quoting.evaluate
        real_search = quoting.search

        def cutoff_after_eligible(ctx, deadline=None):
            if ctx["scope"] != "expanded":
                return real_search(ctx, deadline=deadline)
            clock = [0.0]

            def slow_eval(c, cfg, dropped):
                cand, reasons, total = real_evaluate(c, cfg, dropped)
                if cand is not None:
                    clock[0] = 100.0
                return cand, reasons, total

            with mock.patch("recovery.services.quoting.time.monotonic", lambda: clock[0]), \
                    mock.patch("recovery.services.quoting.evaluate", side_effect=slow_eval):
                return real_search(ctx, deadline=2.0)

        with mock.patch("recovery.services.quoting.search", side_effect=cutoff_after_eligible):
            r1 = comparison.compare()

        exp = r1["combined"]["expanded"]
        self.assertEqual(exp["code"], "SEARCH_INCOMPLETE")
        self.assertFalse(exp["complete"])
        self.assertFalse(exp["proven"])
        self.assertIsNone(exp["best"])
        self.assertGreaterEqual(exp["feasible_found"], 1)
        self.assertFalse(r1["combined"]["conclusive"])
        self.assertEqual(r1["combined"]["verdict"], "inconclusive")
        self.assertTrue(r1["combined"]["incremental_recovery"].startswith("inconclusive"))

    def test_c2_undetermined_missing_evidence_prevents_definitive_claims(self):
        Journey()
        # 1) Missing inventory on CPU-A1 makes Family A combinations under budget (58k pickup) undetermined.
        Inventory.objects.filter(product__sku="CPU-A1").delete()
        report_a = comparison.compare()
        cat = report_a["catalogue_only"]
        self.assertEqual(cat["bounded"]["code"], "UNSUPPORTED_DATA")
        self.assertFalse(cat["bounded"]["proven"])
        self.assertFalse(cat["expanded"]["proven"], "expanded has undetermined Family A combos, so min is not proven")
        self.assertFalse(cat["conclusive"])
        self.assertEqual(cat["verdict"], "inconclusive")
        self.assertIsNone(cat["expanded_saves_paise"])

        # 2) Missing inventory on CPU-B1 makes expanded 54k combined search undetermined (UNSUPPORTED_DATA).
        Inventory.objects.filter(product__sku="CPU-B1").delete()
        report_b = comparison.compare()
        comb = report_b["combined"]
        self.assertEqual(comb["expanded"]["code"], "UNSUPPORTED_DATA")
        self.assertFalse(comb["expanded"]["proven"])
        self.assertFalse(comb["conclusive"])
        self.assertEqual(comb["verdict"], "inconclusive")
        self.assertTrue(
            comb["incremental_recovery"].startswith("inconclusive"),
            "undetermined expanded search falsely claimed no incremental recovery: %r" % (comb["incremental_recovery"],),
        )

    def test_c3_control_complete_proven_comparison_preserves_approved_claims(self):
        Journey()
        report = comparison.compare()
        for section in ("catalogue_only", "delivery_only", "combined"):
            self.assertTrue(report[section]["conclusive"])
            self.assertEqual(report[section]["verdict"], "conclusive")
        self.assertEqual(report["catalogue_only"]["expanded_saves_paise"], 1_500 * RUPEE)
        self.assertEqual(report["delivery_only"]["delivery_adds_paise"], 250 * RUPEE)
        comb = report["combined"]
        self.assertEqual(comb["bounded"]["code"], "DELIVERY_UNSUPPORTED")
        self.assertTrue(comb["bounded"]["proven"])
        self.assertEqual(comb["bounded_pickup"]["code"], "NO_FEASIBLE_OFFER")
        self.assertEqual((comb["bounded_pickup"]["complete"], comb["bounded_pickup"]["proven"],
                          comb["bounded_pickup"]["feasible_found"]), (True, True, 0))
        self.assertEqual(comb["expanded"]["best"]["total_payable_paise"], TOTAL["B"])
        self.assertTrue(comb["expanded"]["proven"])
        self.assertTrue(comb["incremental_recovery"].startswith("expanded scope yields an offer"))

"""Bounded-versus-expanded comparison on identical frozen inputs (F22;
design P4.4 and M4 "Expansion").

Read-only: every run uses the same catalogue rows, starting stock, policy,
delivery zone and requirements inside one REPEATABLE READ snapshot, and
persists nothing. Scopes:
  * bounded:   the original family, same-role substitutions, store pickup;
  * expanded:  every verified family, multi-role restructuring, delivery;
  * original_configuration: only the original core (isolates delivery).
Three comparisons:
  * catalogue-only: the pickup brief through bounded and expanded (same
    fulfilment, so only the catalogue domain differs);
  * delivery-only: the original configuration, pickup versus delivery;
  * combined: the delivered 54,000 brief through both scopes; the
    incremental recovery is recorded as found, including zero.
"""
import time

from django.conf import settings
from django.db import connection, transaction

from ..models import Product, Scenario
from . import quoting


def _brief(key):
    brief = Scenario.objects.get(key=key).brief
    pairs = [(Product.objects.get(sku=l["sku"]), l["qty"]) for l in brief["original_lines"]]
    return brief, quoting.Original.of_brief(pairs)


def _req(**kw):
    data, missing = quoting.normalize_requirements(kw)
    assert not missing, missing
    return data


def _best(original, req, scope, deadline=None):
    deadline = deadline if deadline is not None else time.monotonic() + settings.RECOVERY["SEARCH_MAX_SECONDS"]
    ctx, problem = quoting.context(original, req, scope=scope, deadline=deadline)
    if problem is not None:
        code = problem[0]
        # DELIVERY_UNSUPPORTED is a proven scope/zone restriction; SEARCH_INCOMPLETE,
        # UNSUPPORTED_DATA, and NEED_CLARIFICATION lack proof.
        return {
            "scope": scope, "code": code, "reason": problem[1], "combinations": 0,
            "complete": code != "SEARCH_INCOMPLETE", "undetermined": 0, "feasible": 0,
            "feasible_found": 0, "proven": code == "DELIVERY_UNSUPPORTED", "best": None,
        }
    found = quoting.search(ctx, deadline=deadline)
    best = found["candidates"][0] if found["candidates"] else None
    proven = bool(found["complete"] and found["undetermined"] == 0 and found["code"] in ("OK", "NO_FEASIBLE_OFFER"))
    return {
        "scope": scope, "code": found["code"], "combinations": found["combinations"],
        "complete": found["complete"], "undetermined": found["undetermined"],
        "feasible": len(found["candidates"]), "feasible_found": found["feasible_found"],
        "proven": proven,
        "best": None if best is None else {
            "configuration": best["cfg"].label, "lines": best["canonical_key"],
            "total_payable_paise": best["total"],
            "delivery_payable_paise": best["explanation"]["delivery_payable_paise"],
        },
    }


def _difference(a, b):
    if not (a.get("proven") and b.get("proven")) or a["best"] is None or b["best"] is None:
        return None
    return a["best"]["total_payable_paise"] - b["best"]["total_payable_paise"]


def compare():
    outermost = not connection.in_atomic_block
    with transaction.atomic():
        if outermost:  # inside a caller's transaction (tests) the caller's snapshot applies
            with connection.cursor() as cur:
                cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")  # one frozen snapshot for every run
        brief, original = _brief("secondary_pickup_58000")
        pickup = _req(fulfilment="pickup", budget_paise=brief["budget_paise"],
                      min_ram_gb=brief["requirements"]["ram_min_gb"], permitted_removals=brief["permitted_removals"])
        bounded, expanded = _best(original, pickup, "bounded"), _best(original, pickup, "expanded")
        cat_conclusive = bool(bounded["proven"] and expanded["proven"])
        catalogue_only = {
            "brief": "secondary_pickup_58000", "fulfilment": "pickup", "bounded": bounded,
            "expanded": expanded, "conclusive": cat_conclusive,
            "verdict": "conclusive" if cat_conclusive else "inconclusive",
            "expanded_saves_paise": _difference(bounded, expanded),
        }

        brief, original = _brief("primary_delivered_54000")
        same = dict(min_ram_gb=16, remove_items=brief["permitted_removals"])
        at_pickup = _best(original, _req(fulfilment="pickup", **same), "original_configuration")
        delivered = _best(original, _req(fulfilment="delivery", destination_pin=brief["destination_pin"], **same),
                          "original_configuration")
        del_conclusive = bool(at_pickup["proven"] and delivered["proven"])
        delivery_only = {
            "configuration": "original core without the removed accessory", "pickup": at_pickup,
            "delivery": delivered, "conclusive": del_conclusive,
            "verdict": "conclusive" if del_conclusive else "inconclusive",
            "delivery_adds_paise": _difference(delivered, at_pickup),
        }

        combined_req = _req(fulfilment="delivery", destination_pin=brief["destination_pin"],
                            budget_paise=brief["budget_paise"], budget_includes_delivery=True,
                            min_ram_gb=16, owned_roles=["monitor"])
        bounded = _best(original, combined_req, "bounded")
        bounded_pickup = _best(original, dict(combined_req, fulfilment="pickup", destination_pin=""), "bounded")
        expanded = _best(original, combined_req, "expanded")
        comb_conclusive = bool(bounded["proven"] and bounded_pickup["proven"] and expanded["proven"])
        if not comb_conclusive:
            inc = "inconclusive (bounded: %s / pickup %s / expanded: %s)" % (
                bounded["code"], bounded_pickup["code"], expanded["code"],
            )
        elif expanded["best"] is not None and bounded["best"] is None and bounded_pickup["best"] is None:
            inc = "expanded scope yields an offer the bounded scope cannot (bounded: %s / pickup %s)" % (
                bounded["code"], bounded_pickup["code"],
            )
        elif expanded["best"] is None:
            inc = "no incremental recovery"
        else:
            inc = "both scopes yield an offer; difference %s paise" % _difference(
                bounded_pickup if bounded["best"] is None else bounded, expanded,
            )
        combined = {
            "brief": "primary_delivered_54000", "bounded": bounded, "bounded_pickup": bounded_pickup,
            "expanded": expanded, "conclusive": comb_conclusive,
            "verdict": "conclusive" if comb_conclusive else "inconclusive",
            "incremental_recovery": inc,
        }
    return {"simulated_catalogue": True, "catalogue_only": catalogue_only, "delivery_only": delivery_only,
            "combined": combined}

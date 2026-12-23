"""Deterministic loader for the synthetic M1-L fixtures.

Rules enforced here (before any write):
- fixtures may not claim ``verified`` compatibility: verification evidence is a
  retailer action and is never fabricated by the seed;
- every configuration must cover all core roles with existing, non-optional
  products;
- loading is idempotent and preserves real verification evidence already
  recorded on a configuration.
"""
import hashlib
import json
from pathlib import Path

from django.conf import settings
from django.db import connection, transaction

from . import db_guard

from .models import (
    COVERAGE_AREAS,
    MANDATORY_CORE_ROLES,
    BusinessPolicy,
    CompatibilityConfiguration,
    ConfigStatus,
    ConfigurationItem,
    DeliveryZone,
    Inventory,
    Product,
    QuoteLine,
    Scenario,
)
from .services._hooks import checkpoint  # test-only synchronization points

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"
SEEDABLE_STATUSES = {ConfigStatus.UNVERIFIED, ConfigStatus.UNSUPPORTED}


class SeedError(Exception):
    pass


def _read(directory, name):
    return json.loads((Path(directory) / name).read_text())


def _validate(catalogue, compatibility, delivery, scenarios):
    skus = {}
    for p in catalogue["products"]:
        if p["sku"] in skus:
            raise SeedError("duplicate SKU %s" % p["sku"])
        if not p.get("is_synthetic"):
            raise SeedError("seed products must be marked synthetic: %s" % p["sku"])
        if not str(p.get("manufacturer", "SYNTHETIC")).upper().startswith("SYNTHETIC"):
            raise SeedError("seed products must carry SYNTHETIC provenance: %s" % p["sku"])
        skus[p["sku"]] = p
    if tuple(compatibility.get("required_coverage_areas", ())) != COVERAGE_AREAS:
        raise SeedError("fixture coverage areas do not match the model's COVERAGE_AREAS")
    if tuple(compatibility.get("core_roles", ())) != MANDATORY_CORE_ROLES:
        raise SeedError("fixture core_roles do not match the model's MANDATORY_CORE_ROLES")
    core = set(compatibility["core_roles"])
    codes = set()
    for cfg in compatibility["configurations"]:
        if cfg["code"] in codes:
            raise SeedError("duplicate configuration code %s" % cfg["code"])
        codes.add(cfg["code"])
        if cfg["status"] not in SEEDABLE_STATUSES:
            raise SeedError(
                "configuration %s: seed may not set status %r; verification "
                "evidence is a retailer action" % (cfg["code"], cfg["status"])
            )
        roles = set()
        for item in cfg["items"]:
            prod = skus.get(item["sku"])
            if prod is None:
                raise SeedError("configuration %s: unknown SKU %s" % (cfg["code"], item["sku"]))
            if prod["is_optional"]:
                raise SeedError("configuration %s: optional product %s in core" % (cfg["code"], item["sku"]))
            roles.add(prod["role"])
        missing = core - roles
        if missing:
            raise SeedError("configuration %s lacks core roles: %s" % (cfg["code"], sorted(missing)))
    for sc in scenarios["scenarios"]:
        for line in sc["brief"]["original_lines"]:
            if line["sku"] not in skus:
                raise SeedError("scenario %s: unknown SKU %s" % (sc["key"], line["sku"]))
    for z in delivery["zones"]:
        if z["enabled"] and not z["retailer_backed"]:
            raise SeedError("zone %s enabled without retailer backing" % z["pin_code"])


@transaction.atomic
def load_all(directory=None):
    directory = directory or FIXTURES_DIR
    catalogue = _read(directory, "catalogue.json")
    compatibility = _read(directory, "compatibility.json")
    delivery = _read(directory, "delivery.json")
    scenarios = _read(directory, "scenarios.json")
    _validate(catalogue, compatibility, delivery, scenarios)

    # Inventory ownership (integrity cycle, I1): stock reserved for confirmed
    # orders belongs to the reservation services. A reseed would reset
    # on_hand and reserved, so it is refused while any unit is held.
    held = sorted(Inventory.objects.filter(reserved__gt=0).values_list("product__sku", flat=True))
    if held:
        raise SeedError("stock is reserved for confirmed orders (%s); release the reservations before reseeding"
                        % ", ".join(held))

    pol = catalogue["policy"]
    BusinessPolicy.objects.update_or_create(
        key=pol["key"],
        defaults={"revision": pol["revision"], "min_gross_margin_bps": pol["min_gross_margin_bps"]},
    )

    products = {}
    for p in catalogue["products"]:
        obj, _ = Product.objects.update_or_create(
            sku=p["sku"],
            defaults={
                "name": p["name"], "role": p["role"], "family": p["family"],
                "attributes": p["attributes"], "is_synthetic": p["is_synthetic"],
                # Synthetic hardware provenance (fixture values, else derived from the SKU).
                "manufacturer": p.get("manufacturer", "SYNTHETIC"),
                "hardware_model": p.get("hardware_model", "SYN-%s" % p["sku"]),
                "part_number": p.get("part_number", "SYN-PN-%s" % p["sku"]),
                "is_optional": p["is_optional"], "active": True, "delivery_eligible": True,
                "net_unit_price_paise": p["net_unit_price_paise"], "tax_bps": p["tax_bps"],
                "net_unit_cost_paise": p["net_unit_cost_paise"],
            },
        )
        products[p["sku"]] = obj
        # Reseed resets stock to the fixture value (demo data only; refused
        # above while any unit is reserved, so ``reserved`` is already 0).
        Inventory.objects.update_or_create(
            product=obj, defaults={"on_hand": p["on_hand"], "reserved": 0}
        )

    for cfg in compatibility["configurations"]:
        key = CompatibilityConfiguration.build_canonical_key(
            [(i["sku"], i["qty"]) for i in cfg["items"]]
        )
        existing = CompatibilityConfiguration.objects.filter(canonical_key=key).first()
        if existing is not None and existing.status == ConfigStatus.VERIFIED:
            record = existing  # keep real evidence untouched
        elif existing is not None:
            existing.label, existing.family = cfg["label"], cfg["family"]
            existing.status, existing.notes = cfg["status"], cfg["notes"]
            existing.save()
            record = existing
        else:
            record = CompatibilityConfiguration.objects.create(
                canonical_key=key, label=cfg["label"], family=cfg["family"],
                status=cfg["status"], notes=cfg["notes"],
            )
        if record.status == ConfigStatus.VERIFIED:
            continue  # items are frozen and already equal the bound key
        for i in cfg["items"]:
            ConfigurationItem.objects.update_or_create(
                configuration=record, product=products[i["sku"]], defaults={"quantity": i["qty"]}
            )

    for z in delivery["zones"]:
        DeliveryZone.objects.update_or_create(
            pin_code=z["pin_code"],
            defaults={k: z[k] for k in (
                "enabled", "net_fee_paise", "tax_bps", "net_cost_paise",
                "lead_time_terms", "retailer_backed", "revision")},
        )

    for sc in scenarios["scenarios"]:
        Scenario.objects.update_or_create(
            key=sc["key"], defaults={"label": sc["label"], "brief": sc["brief"]}
        )


def _assert_reset_target_allowed():
    """Destructive resets authorize their own target (M1-G6), whoever calls
    them: the verified connection must match the expected cluster identity,
    and be either the demo database (env demo, durable purpose demo) or the
    disposable test database. Raised before any write."""
    identity = db_guard.fetch_identity(connection)
    database = identity.get("database")
    allowed, problems = False, []
    # Cluster, host, data directory, version, port, role and session-override
    # checks come from db_guard, evaluated against the rule that matched.
    if database == db_guard.DISPOSABLE_TEST_DB_NAME:
        expected = dict(settings.DEALRESCUE_EXPECTED, env="test", db_name=database, test_db_name=database,
                        allow_maintenance_db=False)
        problems = db_guard.evaluate_identity(identity, expected)
        allowed = identity.get("purpose") in (None, "test")
    elif settings.DEALRESCUE_ENV == "demo" and database == "dealrescue_demo":
        expected = dict(settings.DEALRESCUE_EXPECTED, env="demo", db_name=database, allow_maintenance_db=False)
        problems = db_guard.evaluate_identity(identity, expected)
        allowed = identity.get("purpose") == "demo"
    if problems or not allowed:
        raise db_guard.DatabaseTargetError(
            "Destructive catalogue reset refused for database %r (purpose %r): only dealrescue_demo "
            "(env demo, purpose demo) or %s may be reset.%s"
            % (identity.get("database"), identity.get("purpose"), db_guard.DISPOSABLE_TEST_DB_NAME,
               (" Identity problems: " + "; ".join(problems)) if problems else ""))
    return identity


def reset_and_reload(force_discard_evidence=False):
    """Demo reset: refuse if verified evidence exists (unless forced) or M2
    quotations reference the catalogue, then delete seed-managed rows and
    reload them."""
    _assert_reset_target_allowed()
    with transaction.atomic():
        # SHARE ROW EXCLUSIVE conflicts with the ROW EXCLUSIVE lock every
        # INSERT/UPDATE/DELETE takes: it waits for an in-progress verification
        # or quotation to commit (so the checks below see it) and blocks new
        # ones until this reset commits or rolls back.
        with connection.cursor() as cur:
            cur.execute("LOCK TABLE recovery_compatibilityconfiguration, recovery_quote, recovery_quoteline "
                        "IN SHARE ROW EXCLUSIVE MODE")
        # Every verified configuration counts, whatever offerable() admits.
        if CompatibilityConfiguration.objects.filter(status=ConfigStatus.VERIFIED).exists() \
                and not force_discard_evidence:
            raise SeedError("Verified compatibility evidence exists; pass --force-discard-evidence to reset.")
        if QuoteLine.objects.exists():
            raise SeedError(
                "M2 records (issued quotations) reference the catalogue; a catalogue reset would orphan them. "
                "Use a plain reseed, or remove M2 demo data first (demo_m2 --reset)."
            )
        checkpoint("reset.checked")
        reset_all()
        load_all()


def reset_all():
    """Delete every seed-managed row, after authorizing the target itself."""
    _assert_reset_target_allowed()
    with transaction.atomic():
        # Explicit revocation first: items of verified configurations are
        # frozen, and evidence is only discarded on the forced demo path.
        CompatibilityConfiguration.objects.filter(status=ConfigStatus.VERIFIED).update(
            status=ConfigStatus.UNVERIFIED
        )
        ConfigurationItem.objects.all().delete()
        CompatibilityConfiguration.objects.all().delete()
        Inventory.objects.all().delete()
        Product.objects.all().delete()
        DeliveryZone.objects.all().delete()
        Scenario.objects.all().delete()
        BusinessPolicy.objects.all().delete()


# (model, ordering, natural key used for each foreign key)
SNAPSHOT_TABLES = {
    "policy": (BusinessPolicy, ("key",), {}),
    "products": (Product, ("sku",), {}),
    "inventory": (Inventory, ("product__sku",), {"product": "sku"}),
    "configs": (CompatibilityConfiguration, ("canonical_key",), {}),
    "items": (ConfigurationItem, ("configuration__canonical_key", "product__sku"),
              {"configuration": "canonical_key", "product": "sku"}),
    "zones": (DeliveryZone, ("pin_code",), {}),
    "scenarios": (Scenario, ("key",), {}),
}


def _table_rows(model, ordering, natural_keys):
    """Every concrete non-pk field (foreign keys by natural key), so a new or
    changed field can never silently drop out of the digest."""
    names = []
    for field in model._meta.concrete_fields:
        if field.primary_key:
            continue
        names.append("%s__%s" % (field.name, natural_keys[field.name]) if field.is_relation else field.name)
    return {"fields": names, "rows": [list(r) for r in model.objects.order_by(*ordering).values_list(*names)]}


def snapshot():
    """Deterministic content hash of all seed-managed tables (no surrogate ids)."""
    tables = {name: _table_rows(*spec) for name, spec in SNAPSHOT_TABLES.items()}
    blob = json.dumps(tables, sort_keys=True, default=str)
    return {
        "counts": {k: len(v["rows"]) for k, v in tables.items()},
        "sha256": hashlib.sha256(blob.encode()).hexdigest(),
    }

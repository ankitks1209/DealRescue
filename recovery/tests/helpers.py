"""Shared test helpers. Evidence written here is TEST-ONLY and never seeded."""
from django.utils import timezone

from recovery.models import COVERAGE_AREAS, CompatibilityConfiguration, ConfigStatus


def complete_coverage():
    coverage = {
        area: {"status": "evidence", "detail": "TEST-ONLY evidence record for %s" % area}
        for area in COVERAGE_AREAS
    }
    coverage["graphics"] = {
        "status": "not_applicable",
        "detail": "TEST-ONLY justification: integrated graphics, no discrete GPU in this set",
    }
    return coverage


def verification_fields(cfg, **override):
    # A new evidence package: one revision above the stored one (migration
    # 0016 refuses re-verification or evidence changes at the same revision).
    stored = None
    if cfg.pk is not None:
        stored = CompatibilityConfiguration.objects.filter(pk=cfg.pk).values_list(
            "evidence_revision", flat=True).first()
    fields = {
        "status": ConfigStatus.VERIFIED,
        "evidence_reference": "TEST-ONLY-EVIDENCE",
        "evidence_revision": (stored or 0) + 1,
        "verified_by": "test-suite",
        "verified_at": timezone.now(),
        "coverage": complete_coverage(),
        "verified_component_key": cfg.canonical_key,
        # Evidence preparation: bind to the component state as it is now.
        "verified_component_fingerprint": cfg.current_component_fingerprint(),
    }
    fields.update(override)
    return fields


def mark_verified_for_test(cfg, **override):
    """Mark a configuration verified with clearly test-only, complete evidence
    bound to its current canonical key."""
    for name, value in verification_fields(cfg, **override).items():
        setattr(cfg, name, value)
    cfg.save()
    return CompatibilityConfiguration.objects.get(pk=cfg.pk)


CORE_ROLES = ("cpu", "motherboard", "ram", "storage", "psu", "case")


def make_test_product(sku, role, **kw):
    from recovery.models import Product

    data = dict(sku=sku, name="TEST-ONLY " + sku, role=role, net_unit_price_paise=100000,
                tax_bps=1800, net_unit_cost_paise=90000)
    if role == "cpu":
        data["attributes"] = {"integrated_graphics": True, "cooler_included": True}
    data.update(kw)
    # Synthetic hardware provenance unless the caller supplies its own (negative tests).
    data.setdefault("manufacturer", "SYNTHETIC")
    data.setdefault("hardware_model", "SYN-%s" % sku)
    data.setdefault("part_number", "SYN-PN-%s" % sku)
    return Product.objects.create(**data)


def make_core_config(skus_by_role, extra=(), quantities=None, overrides=None):
    """Unverified configuration whose items cover the given roles; the
    canonical key is derived from the items. ``extra`` is a list of
    (sku, role, product_kwargs) tuples; ``overrides`` maps sku -> kwargs."""
    from recovery.models import ConfigurationItem

    quantities = quantities or {}
    overrides = overrides or {}
    products = [make_test_product(sku, role, **overrides.get(sku, {})) for role, sku in skus_by_role.items()]
    products += [make_test_product(sku, role, **kw) for sku, role, kw in extra]
    pairs = [(p.sku, quantities.get(p.sku, 1)) for p in products]
    cfg = CompatibilityConfiguration.objects.create(
        canonical_key=CompatibilityConfiguration.build_canonical_key(pairs),
        label="TEST-ONLY", status=ConfigStatus.UNVERIFIED,
    )
    for p in products:
        ConfigurationItem.objects.create(configuration=cfg, product=p, quantity=quantities.get(p.sku, 1))
    return cfg


# --- M2 helpers (TEST-ONLY synthetic customers and deals) -------------------
import datetime as _dt
import itertools as _it

M2_NOW = _dt.datetime(2026, 12, 18, 6, 0, 0, tzinfo=_dt.timezone.utc)
DAY = _dt.timedelta(hours=24)
SECOND = _dt.timedelta(seconds=1)
_seq = _it.count(1)


def m2_deal(issued_at, consent=True, phone=None, reference=None, opted_out=False):
    """A synthetic customer with a deal whose original quotation is issued at
    ``issued_at`` from the seeded catalogue's primary scenario lines."""
    from recovery import seeding
    from recovery.models import Customer, Product, Scenario
    from recovery.services.deals import create_deal_with_original_quote, register_customer

    if not Product.objects.filter(sku="CPU-A1").exists():
        seeding.load_all()
    n = next(_seq)
    phone = phone or "+9198%08d" % n
    customer = Customer.objects.filter(phone_e164=phone).first() or register_customer(
        phone, display_name="TEST-ONLY customer %d" % n,
        opt_in_evidence="TEST-ONLY consent record" if consent else "",
        now=issued_at - _dt.timedelta(hours=1),
    )
    if opted_out:
        Customer.objects.filter(pk=customer.pk).update(opted_out_at=issued_at)
    brief = Scenario.objects.get(key="primary_delivered_54000").brief
    lines = [(Product.objects.get(sku=line["sku"]), line["qty"]) for line in brief["original_lines"]]
    return create_deal_with_original_quote(customer, reference or "DR-T%05d" % n, lines, now=issued_at)

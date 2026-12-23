"""M1-L models: policy, catalogue, stock, whole-configuration compatibility
evidence, delivery zones and scenario briefs.

Money is integer paise (INR). Net prices exclude tax; tax is stored as integer
basis points; costs are net unit costs. Later milestones evolve this schema.
Database-level constraints enforce the invariants so they hold regardless of
the code path that writes.
"""
import json
import re

from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import F, Q


class Role(models.TextChoices):
    CPU = "cpu", "CPU"
    MOTHERBOARD = "motherboard", "Motherboard"
    RAM = "ram", "RAM kit"
    STORAGE = "storage", "Storage"
    PSU = "psu", "Power supply"
    CASE = "case", "Case"
    GPU = "gpu", "Graphics card"
    COOLING = "cooling", "CPU cooling"
    MONITOR = "monitor", "Monitor"


# Approved design: CPU, motherboard, RAM kit, storage, PSU, case, "GPU if
# required, cooling if required"; monitor and other accessories are optional
# and never part of a verified core.
MANDATORY_CORE_ROLES = ("cpu", "motherboard", "ram", "storage", "psu", "case")
CONDITIONAL_CORE_ROLES = ("gpu", "cooling")
CORE_ROLES_ALLOWED = MANDATORY_CORE_ROLES + CONDITIONAL_CORE_ROLES
# Component product fields frozen while the product is part of a verified core.
FROZEN_COMPONENT_FIELDS = ("sku", "role", "is_optional", "is_synthetic", "manufacturer", "hardware_model",
                           "part_number", "attributes")
# Product fields an issued quotation depends on (migration 0016, G3).
QUOTED_IDENTITY_FIELDS = ("sku", "role")
# Provenance values that mark synthetic or test-only records (case-insensitive prefix).
SYNTHETIC_MARKER_RE = re.compile(r"^\s*(synthetic|test-only)", re.I)
PROVENANCE_FIELDS = ("manufacturer", "hardware_model", "part_number")


def core_role_problems(products):
    """Mandatory/conditional role rules for a core's resolved products.
    Graphics: a gpu is required unless every CPU has integrated_graphics=true.
    Cooling: a cooling item is required unless every CPU has cooler_included=true.
    Missing attributes fail closed. Mirrors migration 0007."""
    problems = []
    roles = {p.role for p in products}
    missing = [r for r in MANDATORY_CORE_ROLES if r not in roles]
    if missing:
        problems.append("missing mandatory core roles: %s" % ", ".join(missing))
    excluded = sorted(p.sku for p in products if p.is_optional or p.role not in CORE_ROLES_ALLOWED)
    if excluded:
        problems.append("optional or accessory products cannot be part of a verified core: %s" % ", ".join(excluded))
    cpus = [p for p in products if p.role == "cpu"]

    def all_cpus(flag):
        return bool(cpus) and all(isinstance(p.attributes, dict) and p.attributes.get(flag) is True for p in cpus)

    if not all_cpus("integrated_graphics") and "gpu" not in roles:
        problems.append("a gpu is required: not every CPU has integrated_graphics=true")
    if not all_cpus("cooler_included") and "cooling" not in roles:
        problems.append("a cooling item is required: not every CPU has cooler_included=true")
    return problems


def provenance_problems(products, evidence_reference="", verified_by=""):
    """Hardware provenance rules for a verified core (mirrors migration 0016):
    every component names its manufacturer, hardware model and part number;
    if any component is real hardware, nothing may carry a SYNTHETIC or
    TEST-ONLY marker (component provenance, evidence reference, verifier)."""
    problems = []
    missing = sorted(p.sku for p in products
                     if any(not str(getattr(p, f, "") or "").strip() for f in PROVENANCE_FIELDS))
    if missing:
        problems.append("hardware provenance (manufacturer, hardware_model, part_number) missing for: %s"
                        % ", ".join(missing))
    if any(not p.is_synthetic for p in products):
        marked = sorted(p.sku for p in products
                        if any(SYNTHETIC_MARKER_RE.match(str(getattr(p, f, "") or "")) for f in PROVENANCE_FIELDS))
        if marked or SYNTHETIC_MARKER_RE.match(evidence_reference or "") or SYNTHETIC_MARKER_RE.match(verified_by or ""):
            problems.append("real hardware (is_synthetic=False) cannot be verified with synthetic or test-only "
                            "provenance or evidence%s" % ((": " + ", ".join(marked)) if marked else ""))
    return problems


class BusinessPolicy(models.Model):
    key = models.CharField(max_length=50, unique=True)
    revision = models.PositiveIntegerField(default=1)
    # Illustrative synthetic floor (800 bps = 8%), not a real retailer default.
    min_gross_margin_bps = models.IntegerField()

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=Q(min_gross_margin_bps__gte=0, min_gross_margin_bps__lte=10000),
                name="policy_margin_bps_range",
            )
        ]


# SKUs may not contain the canonical-key delimiters ':' and '|' (or whitespace
# or non-ASCII), which makes "SKU:qty|SKU:qty" an unambiguous encoding. The
# same pattern is a database CHECK (PostgreSQL '$' does not match before a
# trailing newline; Python needs \Z for that).
SKU_PATTERN_SQL = r"^[A-Za-z0-9][A-Za-z0-9._-]{0,39}$"
SKU_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._-]{0,39}\Z")
MAX_COMPONENT_QTY = 10


def validate_sku(value):
    if not isinstance(value, str) or not SKU_RE.match(value):
        raise ValidationError(
            "SKU must be 1-40 ASCII letters, digits, '.', '_' or '-', starting with a letter or digit."
        )


class Product(models.Model):
    sku = models.CharField(max_length=40, unique=True, validators=[validate_sku])
    name = models.CharField(max_length=120)
    role = models.CharField(max_length=20, choices=Role.choices)
    family = models.CharField(max_length=20, blank=True)
    # Typed attributes. Synthetic labels only; never presented as real specs.
    attributes = models.JSONField(default=dict)
    is_synthetic = models.BooleanField(default=True)
    # Physical hardware identity (migration 0016). Synthetic records carry
    # SYNTHETIC / SYN-<SKU> / SYN-PN-<SKU>; real hardware needs real values.
    manufacturer = models.CharField(max_length=80, blank=True, default="")
    hardware_model = models.CharField(max_length=80, blank=True, default="")
    part_number = models.CharField(max_length=80, blank=True, default="")
    is_optional = models.BooleanField(default=False)
    active = models.BooleanField(default=True)
    delivery_eligible = models.BooleanField(default=True)
    net_unit_price_paise = models.BigIntegerField()
    tax_bps = models.IntegerField()
    net_unit_cost_paise = models.BigIntegerField()

    class Meta:
        constraints = [
            models.CheckConstraint(condition=Q(net_unit_price_paise__gt=0), name="product_price_positive"),
            models.CheckConstraint(condition=Q(net_unit_cost_paise__gte=0), name="product_cost_nonnegative"),
            models.CheckConstraint(
                condition=Q(tax_bps__gte=0, tax_bps__lte=10000), name="product_tax_bps_range"
            ),
            models.CheckConstraint(condition=Q(sku__regex=SKU_PATTERN_SQL), name="product_sku_charset"),
            models.CheckConstraint(condition=Q(role__in=[r.value for r in Role]), name="product_role_valid"),
        ]

    def __str__(self):
        return self.sku

    def clean(self):
        """Mirror of the database guards for Admin/ModelForm (migrations 0009,
        0015, 0016): a quoted product keeps its sku and role and cannot be
        deleted; components of a verified core keep every frozen component
        field. Prices, costs, tax, name and active remain editable."""
        super().clean()
        if self.pk is None:
            return
        stored = Product.objects.filter(pk=self.pk).values(*FROZEN_COMPONENT_FIELDS).first()
        if stored is None:
            return
        changed = [f for f in FROZEN_COMPONENT_FIELDS if f != "attributes" and stored[f] != getattr(self, f)]
        # Attributes are compared by their canonical jsonb text, exactly as
        # the evidence fingerprint and the database guards (migration 0015)
        # compare them: Python equality (like jsonb equality) treats 650 and
        # 650.0 as equal although they fingerprint differently.
        from django.db import DatabaseError, connection, transaction

        try:
            encoded = json.dumps(self.attributes, allow_nan=False)
            # Savepoint: a rejected value must not abort the caller's transaction.
            with transaction.atomic(), connection.cursor() as cur:
                cur.execute("SELECT attributes::text IS DISTINCT FROM %s::jsonb::text FROM recovery_product "
                            "WHERE id = %s", [encoded, self.pk])
                if cur.fetchone()[0]:
                    changed.append("attributes")
        except (TypeError, ValueError, DatabaseError) as exc:
            raise ValidationError({"attributes": "attributes must be a JSON value PostgreSQL can store (%s)"
                                                 % type(exc).__name__})
        quoted = [f for f in QUOTED_IDENTITY_FIELDS if f in changed]
        if quoted and QuoteLine.objects.filter(product_id=self.pk).exists():
            raise ValidationError(
                "%s cannot change: this product is referenced by an issued quotation." % ", ".join(quoted))
        if changed and ConfigurationItem.objects.filter(
                product_id=self.pk, configuration__status=ConfigStatus.VERIFIED).exists():
            raise ValidationError(
                "%s cannot change while this product is part of a verified configuration; "
                "revoke verification first." % ", ".join(changed)
            )


class Inventory(models.Model):
    product = models.OneToOneField(Product, on_delete=models.CASCADE, related_name="inventory")
    on_hand = models.IntegerField()
    reserved = models.IntegerField(default=0)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=Q(on_hand__gte=0), name="inventory_on_hand_nonnegative"),
            models.CheckConstraint(condition=Q(reserved__gte=0), name="inventory_reserved_nonnegative"),
            models.CheckConstraint(condition=Q(reserved__lte=F("on_hand")), name="inventory_reserved_lte_on_hand"),
        ]


class ConfigStatus(models.TextChoices):
    VERIFIED = "verified", "Verified by retailer (evidence attached)"
    UNVERIFIED = "unverified", "Unverified: evidence missing, no offers"
    UNSUPPORTED = "unsupported", "Unsupported: known not offerable"


# Every verified configuration records each area either as evidence or as an
# explicitly justified "not_applicable":
#   {"<area>": {"status": "evidence" | "not_applicable", "detail": "<text>"}}
COVERAGE_AREAS = ("bios", "memory", "storage", "physical", "thermal", "power", "graphics")
COVERAGE_STATUSES = ("evidence", "not_applicable")


def coverage_problems(coverage):
    if not isinstance(coverage, dict):
        return ["coverage must be an object keyed by area"]
    problems = []
    unknown = sorted(set(coverage) - set(COVERAGE_AREAS))
    if unknown:
        problems.append("unknown coverage areas: %s" % ", ".join(unknown))
    for area in COVERAGE_AREAS:
        entry = coverage.get(area)
        ok = (
            isinstance(entry, dict)
            and entry.get("status") in COVERAGE_STATUSES
            and isinstance(entry.get("detail"), str)
            and entry["detail"].strip() != ""
        )
        if not ok:
            problems.append(
                "coverage area %r needs {'status': 'evidence'|'not_applicable', "
                "'detail': non-empty evidence or justification}" % area
            )
    return problems


class ConfigurationQuerySet(models.QuerySet):
    def offerable(self, allow_synthetic=None):
        """Only retailer-verified whole configurations may feed customer offers.
        Synthetic components are admitted only while live mode is disabled
        (simulation), unless the caller decides explicitly."""
        from django.conf import settings

        if allow_synthetic is None:
            allow_synthetic = not settings.LIVE_MODE_ENABLED
        qs = self.filter(status=ConfigStatus.VERIFIED)
        if not allow_synthetic:
            qs = qs.exclude(items__product__is_synthetic=True)
        return qs


class CompatibilityConfiguration(models.Model):
    """An exact canonical combination of core SKUs/quantities. This is a safety
    filter and evidence record, not a pre-priced offer."""

    canonical_key = models.CharField(max_length=400, unique=True)
    label = models.CharField(max_length=120)
    family = models.CharField(max_length=20, blank=True)
    status = models.CharField(max_length=12, choices=ConfigStatus.choices)
    evidence_reference = models.CharField(max_length=200, blank=True)
    evidence_revision = models.PositiveIntegerField(null=True, blank=True)
    verified_by = models.CharField(max_length=120, blank=True)
    verified_at = models.DateTimeField(null=True, blank=True)
    # Coverage areas: bios, memory, storage, physical, thermal, power, graphics
    # (each recorded as evidence text or an explicit "not applicable: reason").
    coverage = models.JSONField(default=dict, blank=True)
    # The exact canonical SKU/quantity set the evidence attests to.
    verified_component_key = models.CharField(max_length=400, blank=True)
    # Fingerprint of the compatibility-relevant component state the evidence
    # was prepared against (supplied by the verifier, never regenerated).
    verified_component_fingerprint = models.CharField(max_length=64, blank=True)
    notes = models.TextField(blank=True)

    objects = ConfigurationQuerySet.as_manager()

    class Meta:
        # Every term below is NULL-safe (a CHECK that evaluates to NULL passes,
        # so nested JSON lookups are deliberately NOT expressed here). Per-area
        # coverage structure, unknown areas and the binding to the actual items
        # are enforced by database triggers (migration 0004) and mirrored in
        # clean() for Admin/ModelForm validation.
        constraints = [
            models.CheckConstraint(
                condition=Q(status__in=["verified", "unverified", "unsupported"]),
                name="config_status_valid",
            ),
            models.CheckConstraint(
                condition=~Q(status="verified")
                | (
                    Q(evidence_reference__regex=r"\S")
                    & Q(evidence_revision__isnull=False)
                    & Q(evidence_revision__gte=1)
                    & Q(verified_by__regex=r"\S")
                    & Q(verified_at__isnull=False)
                    & Q(coverage__has_keys=list(COVERAGE_AREAS))
                    & Q(verified_component_key=F("canonical_key"))
                    & Q(verified_component_fingerprint__regex=r"^[0-9a-f]{64}$")
                ),
                name="config_verified_requires_evidence",
            ),
            models.CheckConstraint(
                condition=~Q(status="unsupported") | ~Q(notes=""),
                name="config_unsupported_requires_reason",
            ),
        ]

    @staticmethod
    def build_canonical_key(pairs):
        """'SKU:qty|SKU:qty' sorted by SKU code point. Unambiguous because SKUs
        cannot contain ':' or '|', quantities are plain integers 1-10 and each
        SKU appears once."""
        pairs = list(pairs)
        seen = set()
        for sku, qty in pairs:
            if not isinstance(sku, str) or not SKU_RE.match(sku):
                raise ValueError("invalid component SKU %r" % (sku,))
            if type(qty) is not int or not 1 <= qty <= MAX_COMPONENT_QTY:
                raise ValueError("invalid quantity %r for %s" % (qty, sku))
            if sku in seen:
                raise ValueError("duplicate component SKU %s" % sku)
            seen.add(sku)
        return "|".join("%s:%d" % (sku, qty) for sku, qty in sorted(pairs))

    def component_items(self):
        """(resolved [(product, qty)], unresolved product ids) for every item.
        Deliberately not select_related: an INNER JOIN would silently drop
        items whose deferred foreign key is not yet resolved."""
        if self.pk is None:
            return [], []
        rows = list(ConfigurationItem.objects.filter(configuration_id=self.pk).values_list("product_id", "quantity"))
        products = Product.objects.in_bulk([pid for pid, _ in rows])
        resolved = [(products[pid], qty) for pid, qty in rows if pid in products]
        unresolved = [pid for pid, _ in rows if pid not in products]
        return resolved, unresolved

    def current_component_fingerprint(self):
        """SHA-256 of the compatibility-relevant state of the complete item set
        (product id, sku, quantity, role, optional flag, attributes), computed
        by the database function the verification trigger uses, so the
        application and the database can never disagree. None if there are no
        items or any item is unresolved. Prices, costs, tax, names, the active
        flag and stock are deliberately excluded."""
        if self.pk is None:
            return None
        from django.db import connection

        with connection.cursor() as cur:
            cur.execute("SELECT dealrescue_component_fingerprint(%s)", [self.pk])
            return cur.fetchone()[0]

    def derived_component_key(self):
        """Canonical key computed from the complete actual item set, or None
        if there are no items or any item is unresolved."""
        resolved, unresolved = self.component_items()
        if unresolved or not resolved:
            return None
        return self.build_canonical_key([(p.sku, q) for p, q in resolved])

    def verification_problems(self):
        """Python mirror of the database verification rules (for forms/Admin)."""
        if self.status != ConfigStatus.VERIFIED:
            return []
        problems = coverage_problems(self.coverage)
        if not self.verified_component_key or self.verified_component_key != self.canonical_key:
            problems.append("verified_component_key must equal the canonical key the evidence attests to")
        current = self.current_component_fingerprint()
        if not re.fullmatch(r"[0-9a-f]{64}", self.verified_component_fingerprint or ""):
            problems.append("verified_component_fingerprint (from evidence preparation) is required")
        elif current is not None and self.verified_component_fingerprint != current:
            problems.append("evidence was prepared against a different component state; prepare it again")
        resolved, unresolved = self.component_items()
        if unresolved:
            problems.append("unresolved component references (product ids %s)" % unresolved)
        elif resolved:
            problems.extend(core_role_problems([p for p, _ in resolved]))
            problems.extend(provenance_problems([p for p, _ in resolved], self.evidence_reference, self.verified_by))
        derived = self.derived_component_key()
        if derived is None and not unresolved:
            problems.append("add the configuration's items before verifying it")
        elif derived != self.canonical_key:
            problems.append("canonical key %r does not match the actual items %r" % (self.canonical_key, derived))
        return problems

    EVIDENCE_FIELDS = ("evidence_reference", "verified_by", "verified_at", "coverage", "verified_component_key",
                       "verified_component_fingerprint")

    def revision_problems(self):
        """Mirror of the 0016 revision rule against the stored row: the
        revision never decreases; re-verification or an evidence change needs
        a higher revision (a stale form cannot restore or overwrite evidence)."""
        if self.pk is None:
            return []
        stored = CompatibilityConfiguration.objects.filter(pk=self.pk).values(
            "status", "evidence_revision", *self.EVIDENCE_FIELDS).first()
        if stored is None or stored["evidence_revision"] is None:
            return []
        new, old = self.evidence_revision, stored["evidence_revision"]
        if new is None or new < old:
            return ["evidence_revision cannot decrease (%s -> %s)" % (old, new)]
        changed = stored["status"] != ConfigStatus.VERIFIED or any(
            stored[f] != getattr(self, f) for f in self.EVIDENCE_FIELDS)
        if self.status == ConfigStatus.VERIFIED and new <= old and changed:
            return ["re-verifying or updating evidence requires incrementing evidence_revision (still %s)" % new]
        return []

    def clean(self):
        super().clean()
        problems = self.revision_problems() + self.verification_problems()
        if problems:
            raise ValidationError(problems)

    def __str__(self):
        return "%s [%s]" % (self.label, self.status)


class ConfigurationItem(models.Model):
    configuration = models.ForeignKey(
        CompatibilityConfiguration, on_delete=models.CASCADE, related_name="items"
    )
    product = models.ForeignKey(Product, on_delete=models.PROTECT)
    quantity = models.IntegerField(default=1)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=Q(quantity__gte=1, quantity__lte=10), name="config_item_qty_range"),
            models.UniqueConstraint(fields=["configuration", "product"], name="config_item_unique_product"),
        ]

    def clean(self):
        """Items of a verified configuration are frozen (also enforced by a
        database trigger). An unchanged existing item is not a change."""
        super().clean()
        if self.pk is not None:
            stored = ConfigurationItem.objects.filter(pk=self.pk).values_list(
                "configuration_id", "product_id", "quantity").first()
            if stored == (self.configuration_id, self.product_id, self.quantity):
                return
            if stored and CompatibilityConfiguration.objects.filter(
                    pk=stored[0], status=ConfigStatus.VERIFIED).exists():
                raise ValidationError("items of a verified configuration cannot change; revoke verification first")
        if self.configuration_id and CompatibilityConfiguration.objects.filter(
                pk=self.configuration_id, status=ConfigStatus.VERIFIED).exists():
            raise ValidationError("items of a verified configuration cannot change; revoke verification first")


class DeliveryZone(models.Model):
    """Fixed, costed, retailer-backed local delivery service (not an SKU)."""

    pin_code = models.CharField(max_length=6, unique=True)
    enabled = models.BooleanField(default=False)
    net_fee_paise = models.BigIntegerField()
    tax_bps = models.IntegerField()
    net_cost_paise = models.BigIntegerField()
    lead_time_terms = models.CharField(max_length=200)
    retailer_backed = models.BooleanField(default=False)
    revision = models.PositiveIntegerField(default=1)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=Q(pin_code__regex=r"^[0-9]{6}$"), name="zone_pin_six_digits"),
            models.CheckConstraint(condition=Q(net_fee_paise__gte=0), name="zone_fee_nonnegative"),
            models.CheckConstraint(condition=Q(net_cost_paise__gte=0), name="zone_cost_nonnegative"),
            models.CheckConstraint(condition=Q(tax_bps__gte=0, tax_bps__lte=10000), name="zone_tax_bps_range"),
            models.CheckConstraint(
                condition=~Q(enabled=True) | Q(retailer_backed=True),
                name="zone_enabled_requires_retailer_backing",
            ),
        ]


class Scenario(models.Model):
    """A deterministic synthetic brief. Holds inputs only; expected totals are
    never stored here (they are derived from catalogue records)."""

    key = models.CharField(max_length=60, unique=True)
    label = models.CharField(max_length=160)
    brief = models.JSONField(default=dict)


# ---------------------------------------------------------------------------
# M2: customers, consent, deals, original quotations, recovery attempts,
# escalation cases, business events, simulated transport records.
# Lock order shared by every service: RecoveryControl -> Customer -> Deal ->
# RecoveryAttempt -> EscalationCase.
# ---------------------------------------------------------------------------
PHONE_E164_SQL = r"^\+[1-9][0-9]{7,14}$"
_INDIA_MOBILE = re.compile(r"[6-9][0-9]{9}")


def normalize_phone(raw):
    """Normalize to E.164. Indian mobile numbers may be given without the
    country code (10 digits, or 0 + 10 digits); other numbers need +<cc>."""
    if not isinstance(raw, str):
        raise ValueError("phone must be a string")
    s = re.sub(r"[ \-().]", "", raw.strip())
    if s.startswith("00"):
        s = "+" + s[2:]
    if _INDIA_MOBILE.fullmatch(s):
        s = "+91" + s
    elif re.fullmatch(r"0[6-9][0-9]{9}", s):
        s = "+91" + s[1:]
    elif re.fullmatch(r"91[6-9][0-9]{9}", s):
        s = "+" + s
    if s.startswith("+91") and not re.fullmatch(r"\+91[6-9][0-9]{9}", s):
        raise ValueError("invalid Indian mobile number")
    if not re.fullmatch(r"\+[1-9][0-9]{7,14}", s):
        raise ValueError("phone is not a valid E.164 number")
    return s


class Customer(models.Model):
    phone_e164 = models.CharField(max_length=16, unique=True)
    display_name = models.CharField(max_length=80, blank=True)
    is_synthetic = models.BooleanField(default=True)
    opted_in_at = models.DateTimeField(null=True, blank=True)
    opt_in_evidence = models.CharField(max_length=200, blank=True)
    opted_out_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=Q(phone_e164__regex=PHONE_E164_SQL), name="customer_phone_e164"),
            models.CheckConstraint(
                condition=Q(opted_in_at__isnull=True) | Q(opt_in_evidence__regex=r"\S"),
                name="customer_opt_in_requires_evidence",
            ),
        ]

    @property
    def has_outreach_consent(self):
        return self.opted_in_at is not None and self.opted_out_at is None

    @property
    def masked_phone(self):
        return "%s••••%s" % (self.phone_e164[:3], self.phone_e164[-4:])

    def __str__(self):
        return self.masked_phone


class ConsentRecord(models.Model):
    class Kind(models.TextChoices):
        OPT_IN = "opt_in"
        OPT_OUT = "opt_out"

    customer = models.ForeignKey(Customer, on_delete=models.CASCADE, related_name="consent_records")
    kind = models.CharField(max_length=10, choices=Kind.choices)
    source = models.CharField(max_length=30)  # staff | customer_event | seed
    evidence_ref = models.CharField(max_length=200)
    actor = models.CharField(max_length=120, blank=True)
    recorded_at = models.DateTimeField()
    # Renewal evidence identity (migration 0019): a stable key per customer
    # for the renewal evidence, and the latest consent record id the
    # evidence was obtained under. Empty for initial consent and opt-outs.
    evidence_key = models.CharField(max_length=48, blank=True, default="")
    evidence_basis = models.BigIntegerField(null=True, blank=True)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=Q(kind__in=["opt_in", "opt_out"]), name="consent_kind_valid"),
            models.CheckConstraint(condition=Q(evidence_ref__regex=r"\S"), name="consent_evidence_required"),
            models.UniqueConstraint(fields=["customer", "kind", "evidence_key"], condition=~Q(evidence_key=""),
                                    name="consent_evidence_key_unique"),
            models.CheckConstraint(condition=Q(evidence_key="") | Q(evidence_basis__isnull=False),
                                   name="consent_keyed_evidence_has_basis"),
        ]


class DealStatus(models.TextChoices):
    ISSUED = "issued", "Issued (no recovery yet)"
    RECOVERY_ACTIVE = "recovery_active", "Recovery active"
    ESCALATED = "escalated", "Escalated to retailer"
    DECLINED = "declined", "Declined by customer"
    OPTED_OUT = "opted_out", "Customer opted out"
    EXPIRED = "expired", "Quotation expired"
    CONFIRMED = "confirmed", "Order confirmed"


STOPPED_DEAL_STATUSES = ("escalated", "declined", "opted_out", "expired", "confirmed")


class Deal(models.Model):
    reference = models.CharField(max_length=24, unique=True)
    customer = models.ForeignKey(Customer, on_delete=models.PROTECT, related_name="deals")
    status = models.CharField(max_length=20, choices=DealStatus.choices, default=DealStatus.ISSUED)
    # Idle clock: starts at issuance, reset by verified customer activity or
    # retailer-recorded contact.
    last_activity_at = models.DateTimeField()
    recovery_started_at = models.DateTimeField(null=True, blank=True)
    closed_at = models.DateTimeField(null=True, blank=True)
    is_synthetic = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=Q(status__in=[s.value for s in DealStatus]), name="deal_status_valid"),
            models.UniqueConstraint(
                fields=["customer"], condition=Q(status="recovery_active"),
                name="deal_one_active_recovery_per_customer",
            ),
        ]

    def __str__(self):
        return self.reference

    @property
    def original_quote(self):
        return self.quotes.filter(kind=Quote.Kind.ORIGINAL).first()


class QuoteRequirements(models.Model):
    """Normalized customer requirements for a deal (M3), versioned on every
    meaningful change. ``data`` is the validated structure; the source is a
    customer-authored simulated inbound message of the deal's conversation.
    The content is a model-supplied hint tied to that event, not parsed
    customer text."""

    deal = models.ForeignKey(Deal, on_delete=models.CASCADE, related_name="requirement_sets")
    revision = models.PositiveIntegerField()
    data = models.JSONField()
    # DO_NOTHING: the database foreign key still refuses deleting a referenced
    # message (IntegrityError); Django's collector is not made to scan it.
    source_event = models.ForeignKey("SimulatedInboundMessage", null=True, blank=True, on_delete=models.DO_NOTHING,
                                     related_name="+")
    live_source_event = models.ForeignKey("ProviderInboundMessage", null=True, blank=True, on_delete=models.DO_NOTHING,
                                          related_name="+")
    created_at = models.DateTimeField()
    # agent_hint: model-supplied values tied to a customer event (may only set
    # or tighten hard requirements); staff_verified: a retailer recorded the
    # customer's instruction (may also relax them). Integrity cycle, I3.
    source = models.CharField(max_length=20, default="agent_hint")
    authorized_by = models.CharField(max_length=120, blank=True, default="")
    # Customer-confirmed brief (release closure, §1): every set is a proposal
    # until the customer replies exactly "CONFIRM <reference>" to its verified
    # presentation. Only confirmed sets authorize optimization and offers.
    status = models.CharField(max_length=10, default="proposed")
    reference = models.CharField(max_length=32, null=True, blank=True, unique=True)
    presentation_attempted_at = models.DateTimeField(null=True, blank=True)
    presented_message = models.ForeignKey("SimulatedMessage", null=True, blank=True, on_delete=models.PROTECT,
                                          related_name="+")
    live_presented_message = models.ForeignKey("ProviderOutboundMessage", null=True, blank=True,
                                               on_delete=models.PROTECT, related_name="+")
    presented_at = models.DateTimeField(null=True, blank=True)
    presentation_watermark = models.BigIntegerField(null=True, blank=True)
    confirmed_event = models.ForeignKey("SimulatedInboundMessage", null=True, blank=True, on_delete=models.DO_NOTHING,
                                        related_name="+")
    live_confirmed_event = models.ForeignKey("ProviderInboundMessage", null=True, blank=True,
                                             on_delete=models.DO_NOTHING, related_name="+")
    confirmed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["deal", "revision"], name="requirements_unique_revision"),
            models.CheckConstraint(condition=Q(status__in=["proposed", "confirmed"]), name="requirements_status_valid"),
            models.CheckConstraint(
                condition=(Q(source_event__isnull=False, live_source_event__isnull=True)
                           | Q(source_event__isnull=True, live_source_event__isnull=False)),
                name="requirements_source_event_exclusive"),
            models.CheckConstraint(
                condition=~Q(status="confirmed") | (
                    Q(confirmed_at__isnull=False, reference__isnull=False, presentation_watermark__isnull=False)
                    & ((Q(confirmed_event__isnull=False, presented_message__isnull=False,
                          live_confirmed_event__isnull=True, live_presented_message__isnull=True))
                       | (Q(live_confirmed_event__isnull=False, live_presented_message__isnull=False,
                            confirmed_event__isnull=True, presented_message__isnull=True)))),
                name="requirements_confirmed_has_evidence"),
            models.CheckConstraint(condition=Q(source="agent_hint") | (Q(source="staff_verified")
                                                                        & Q(authorized_by__regex=r"\S")),
                                   name="requirements_source_valid"),
        ]


class QuoteCandidate(models.Model):
    """Immutable optimization result, scoped to a deal, a requirements
    revision and the exact SKU/quantity/fulfilment choice. Not an offer."""

    reference = models.CharField(max_length=32, unique=True)
    deal = models.ForeignKey(Deal, on_delete=models.CASCADE, related_name="candidates")
    requirements = models.ForeignKey(QuoteRequirements, on_delete=models.PROTECT, related_name="candidates")
    rank = models.PositiveSmallIntegerField()
    configuration = models.ForeignKey(CompatibilityConfiguration, on_delete=models.PROTECT, related_name="+")
    canonical_key = models.CharField(max_length=400)  # all offered lines, retained accessories included
    fulfilment = models.CharField(max_length=10)
    destination_pin = models.CharField(max_length=6, blank=True, default="")
    total_payable_paise = models.BigIntegerField()
    explanation = models.JSONField(default=dict)  # public: changes, savings, budget fit, trade-offs
    created_at = models.DateTimeField()
    # Binding (integrity cycle, I10): sha256 over every input the decision used
    # (line prices/tax/cost/active/delivery flag, stock-independent), policy,
    # delivery zone and address, configuration evidence and approved discounts.
    data_fingerprint = models.CharField(max_length=64, default="")
    scope = models.CharField(max_length=10, default="expanded")
    delivery_address = models.ForeignKey("DeliveryAddress", null=True, blank=True, on_delete=models.PROTECT,
                                         related_name="+")

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["deal", "requirements", "canonical_key", "fulfilment", "destination_pin",
                                            "data_fingerprint"],
                                    name="candidate_unique_choice_v2"),
            models.CheckConstraint(condition=Q(total_payable_paise__gt=0), name="candidate_total_positive"),
        ]


class Quote(models.Model):
    """Issued quotation. The original (M2) and revised versions (M3). Financial
    fields are snapshots and are never edited; only ``status`` and the
    presentation evidence change, under the deal's locks."""

    class Kind(models.TextChoices):
        ORIGINAL = "original"
        REVISED = "revised"

    class Status(models.TextChoices):
        ISSUED = "issued", "Issued (original)"
        PREPARED = "prepared", "Prepared, not presented"
        PRESENTED = "presented", "Presented to the customer"
        SUPERSEDED = "superseded", "Superseded"
        ACCEPTED = "accepted", "Accepted (order confirmed)"

    deal = models.ForeignKey(Deal, on_delete=models.CASCADE, related_name="quotes")
    reference = models.CharField(max_length=32, unique=True)
    version = models.PositiveIntegerField(default=1)
    kind = models.CharField(max_length=10, choices=Kind.choices, default=Kind.ORIGINAL)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.ISSUED)
    issued_at = models.DateTimeField()
    expires_at = models.DateTimeField()
    total_payable_paise = models.BigIntegerField()  # merchandise plus delivery, all taxes included
    # Fulfilment terms (revised quotes). Delivery is a costed service line, not an SKU.
    fulfilment = models.CharField(max_length=10, blank=True, default="")
    destination_pin = models.CharField(max_length=6, blank=True, default="")
    delivery_net_paise = models.BigIntegerField(default=0)
    delivery_tax_bps = models.IntegerField(default=0)
    delivery_tax_paise = models.BigIntegerField(default=0)
    delivery_net_cost_paise = models.BigIntegerField(default=0)  # private; never exposed
    delivery_terms = models.CharField(max_length=200, blank=True, default="")
    requirements = models.ForeignKey(QuoteRequirements, null=True, blank=True, on_delete=models.PROTECT,
                                     related_name="quotes")
    candidate = models.OneToOneField(QuoteCandidate, null=True, blank=True, on_delete=models.PROTECT,
                                     related_name="quote")
    # Presentation evidence: the outbound message that carried the exact terms.
    presented_at = models.DateTimeField(null=True, blank=True)
    presented_message = models.ForeignKey("SimulatedMessage", null=True, blank=True, on_delete=models.PROTECT,
                                          related_name="+")
    live_presented_message = models.ForeignKey("ProviderOutboundMessage", null=True, blank=True,
                                               on_delete=models.PROTECT, related_name="+")
    # Bounded presentation protocol (integrity cycle, I7): '' none yet;
    # sending (tx before the network call); uncertain (outcome unknown, only
    # lookups, never a resend); failed (provider rejected; retailer case);
    # presented. Stable attempt key = provider idempotency key.
    presentation_state = models.CharField(max_length=10, blank=True, default="")
    presentation_key = models.UUIDField(null=True, blank=True, unique=True)
    presentation_attempted_at = models.DateTimeField(null=True, blank=True)
    presentation_lookups = models.PositiveSmallIntegerField(default=0)
    presentation_last_lookup_at = models.DateTimeField(null=True, blank=True)
    # Highest inbound message id of the deal's conversation when the
    # presentation was recorded (under the customer lock that intake also
    # takes): an acceptance must be a later message (release closure, §3b).
    presentation_watermark = models.BigIntegerField(null=True, blank=True)
    # A staff-authorized discounted replacement names the version it replaces.
    replaces = models.ForeignKey("self", null=True, blank=True, on_delete=models.PROTECT, related_name="+")
    data_fingerprint = models.CharField(max_length=64, blank=True, default="")
    delivery_address = models.ForeignKey("DeliveryAddress", null=True, blank=True, on_delete=models.PROTECT,
                                         related_name="+")
    delivery_address_text = models.CharField(max_length=200, blank=True, default="")

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["deal", "version"], name="quote_unique_version"),
            models.UniqueConstraint(fields=["deal"], condition=Q(kind="original"), name="quote_one_original"),
            models.CheckConstraint(condition=Q(expires_at__gt=F("issued_at")), name="quote_expiry_after_issue"),
            models.CheckConstraint(condition=Q(total_payable_paise__gt=0), name="quote_total_positive"),
            models.CheckConstraint(condition=Q(kind__in=["original", "revised"]), name="quote_kind_valid"),
            models.CheckConstraint(condition=Q(status__in=["issued", "prepared", "presented", "superseded",
                                                           "accepted"]), name="quote_status_valid"),
            # At most one presented version per deal: "the latest current presented version".
            models.UniqueConstraint(fields=["deal"], condition=Q(status="presented"),
                                    name="quote_one_presented_per_deal"),
            # Every kind (the original quotation can be presented and accepted too).
            models.CheckConstraint(
                condition=~Q(status__in=["presented", "accepted"])
                | (Q(presented_at__isnull=False)
                   & (Q(presented_message__isnull=False, live_presented_message__isnull=True)
                      | Q(presented_message__isnull=True, live_presented_message__isnull=False))),
                name="quote_presented_has_evidence_v2"),
            models.CheckConstraint(condition=Q(presentation_state__in=["", "sending", "uncertain", "failed",
                                                                       "presented"]),
                                   name="quote_presentation_state_valid"),
            models.CheckConstraint(condition=~Q(fulfilment="delivery") | Q(delivery_address__isnull=False)
                                   | Q(kind="original"), name="quote_delivery_needs_address"),
            models.CheckConstraint(
                condition=Q(delivery_net_paise__gte=0, delivery_tax_paise__gte=0, delivery_net_cost_paise__gte=0),
                name="quote_delivery_nonnegative"),
        ]

    def is_valid_at(self, now):
        return now < self.expires_at  # expiry is exclusive


class QuoteLine(models.Model):
    quote = models.ForeignKey(Quote, on_delete=models.CASCADE, related_name="lines")
    product = models.ForeignKey(Product, on_delete=models.PROTECT)
    sku_snapshot = models.CharField(max_length=40)
    name_snapshot = models.CharField(max_length=120)
    quantity = models.IntegerField()
    unit_net_price_paise = models.BigIntegerField()
    tax_bps = models.IntegerField()
    line_net_paise = models.BigIntegerField()
    line_tax_paise = models.BigIntegerField()
    unit_net_cost_paise = models.BigIntegerField()  # private; never exposed
    # Retailer-approved exact line discount already deducted from line_net_paise.
    discount_net_paise = models.BigIntegerField(default=0)
    discount = models.ForeignKey("LineDiscount", null=True, blank=True, on_delete=models.PROTECT, related_name="+")

    class Meta:
        constraints = [
            models.CheckConstraint(condition=Q(quantity__gte=1, quantity__lte=10), name="quoteline_qty_range"),
            models.CheckConstraint(condition=Q(discount_net_paise__gte=0)
                                   & (Q(discount_net_paise=0) | Q(discount__isnull=False)),
                                   name="quoteline_discount_approved"),
            models.CheckConstraint(condition=Q(line_net_paise__gt=0, line_tax_paise__gte=0), name="quoteline_amounts"),
            models.UniqueConstraint(fields=["quote", "product"], name="quoteline_unique_product"),
        ]

    @property
    def line_payable_paise(self):
        return self.line_net_paise + self.line_tax_paise


class RecoveryControl(models.Model):
    """Singleton kill switch and serialization row for recovery scheduling."""

    id = models.PositiveSmallIntegerField(primary_key=True, default=1)
    automation_enabled = models.BooleanField(default=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.CheckConstraint(condition=Q(id=1), name="recoverycontrol_singleton")]


class AttemptState(models.TextChoices):
    AUTHORIZED = "authorized", "Authorized, not yet sent"
    SENDING = "sending", "Send in progress"
    PROVIDER_ACCEPTED = "provider_accepted", "Accepted by provider"
    PROVIDER_REJECTED = "provider_rejected", "Rejected by provider (not sent)"
    UNCERTAIN = "uncertain", "Dispatch uncertain"
    NOT_SENT = "not_sent", "Confirmed not sent (reconciled)"
    CANCELLED = "cancelled", "Cancelled before send"


class DeliveryStatus(models.TextChoices):
    UNKNOWN = "unknown"
    DELIVERED = "delivered"
    FAILED = "failed"


class RecoveryAttempt(models.Model):
    class Kind(models.TextChoices):
        INITIAL = "initial"

    deal = models.ForeignKey(Deal, on_delete=models.CASCADE, related_name="attempts")
    kind = models.CharField(max_length=10, choices=Kind.choices, default=Kind.INITIAL)
    attempt_key = models.UUIDField(unique=True)  # stable idempotency key
    state = models.CharField(max_length=20, choices=AttemptState.choices, default=AttemptState.AUTHORIZED)
    transport = models.CharField(max_length=20)
    is_simulated = models.BooleanField()
    authorized_at = models.DateTimeField()
    send_started_at = models.DateTimeField(null=True, blank=True)
    outcome_at = models.DateTimeField(null=True, blank=True)
    provider_message_id = models.CharField(max_length=100, blank=True)
    lookup_count = models.PositiveSmallIntegerField(default=0)
    last_lookup_at = models.DateTimeField(null=True, blank=True)
    delivery_status = models.CharField(max_length=10, choices=DeliveryStatus.choices, default=DeliveryStatus.UNKNOWN)
    delivery_at = models.DateTimeField(null=True, blank=True)
    detail = models.CharField(max_length=200, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["deal", "kind"], name="attempt_one_initial_per_deal"),
            models.CheckConstraint(condition=Q(state__in=[s.value for s in AttemptState]), name="attempt_state_valid"),
            models.CheckConstraint(
                condition=~Q(state="provider_accepted") | ~Q(provider_message_id=""),
                name="attempt_accepted_requires_message_id",
            ),
            models.CheckConstraint(
                condition=Q(delivery_status="unknown") | Q(state="provider_accepted"),
                name="attempt_delivery_only_after_acceptance",
            ),
        ]


class EscalationReason(models.TextChoices):
    CUSTOMER_REQUESTED_HUMAN = "customer_requested_human", "Customer asked for a person"
    PRICE_CONCESSION = "price_concession", "Price concession requested"
    UNSUPPORTED_REQUIREMENT = "unsupported_requirement", "Requirement not supported"
    DELIVERY_UNSUPPORTED = "delivery_unsupported", "Delivery not supported"
    COMPLAINT = "complaint", "Complaint"
    DISPATCH_FAILED = "dispatch_failed", "Outreach failed"
    DISPATCH_UNCERTAIN = "dispatch_uncertain", "Outreach outcome uncertain"
    DELIVERY_FAILED = "delivery_failed", "Outreach delivery failed"
    OTHER = "other", "Other"


AGENT_ESCALATION_REASONS = (
    "customer_requested_human", "price_concession", "unsupported_requirement",
    "delivery_unsupported", "complaint", "other",
)


class HandoffStatus(models.TextChoices):
    NOT_REQUESTED = "not_requested", "Not requested"
    PENDING = "pending", "Pending"
    SIMULATED = "simulated", "Simulated only (not verified)"
    CONFIRMED = "confirmed", "Confirmed by provider"
    FAILED = "failed", "Failed"
    UNCERTAIN = "uncertain", "Uncertain"


class EscalationCase(models.Model):
    class Status(models.TextChoices):
        OPEN = "open"
        RESOLVED = "resolved"

    reference = models.CharField(max_length=24, unique=True)
    deal = models.ForeignKey(Deal, on_delete=models.CASCADE, related_name="cases")
    customer = models.ForeignKey(Customer, on_delete=models.CASCADE, related_name="cases")
    reason = models.CharField(max_length=30, choices=EscalationReason.choices)
    summary = models.CharField(max_length=1000, blank=True)
    constraints = models.JSONField(default=dict, blank=True)  # model-supplied hints, labelled as such
    quote_context = models.JSONField(default=dict, blank=True)
    source = models.CharField(max_length=20)  # agent_function | worker | staff
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.OPEN)
    handoff_status = models.CharField(max_length=15, choices=HandoffStatus.choices, default=HandoffStatus.NOT_REQUESTED)
    handoff_simulated = models.BooleanField(default=False)
    handoff_evidence_ref = models.CharField(max_length=200, blank=True)
    handoff_detail = models.CharField(max_length=200, blank=True)
    created_at = models.DateTimeField()
    updated_at = models.DateTimeField()
    resolved_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["deal"], condition=Q(status="open"), name="case_one_open_per_deal"),
            models.CheckConstraint(condition=Q(reason__in=[r.value for r in EscalationReason]), name="case_reason_valid"),
            models.CheckConstraint(
                condition=Q(handoff_status__in=[h.value for h in HandoffStatus]), name="case_handoff_status_valid"
            ),
            # Simulation can never produce a verified native handoff.
            models.CheckConstraint(
                condition=~Q(handoff_status="confirmed")
                | (Q(handoff_simulated=False) & Q(handoff_evidence_ref__regex=r"\S")),
                name="case_confirmed_handoff_requires_real_evidence",
            ),
            models.CheckConstraint(
                condition=~Q(handoff_status="simulated") | Q(handoff_simulated=True),
                name="case_simulated_handoff_flagged",
            ),
        ]


class BusinessEvent(models.Model):
    kind = models.CharField(max_length=40)
    deal = models.ForeignKey(Deal, null=True, blank=True, on_delete=models.CASCADE, related_name="events")
    customer = models.ForeignKey(Customer, null=True, blank=True, on_delete=models.CASCADE, related_name="events")
    source = models.CharField(max_length=30)
    correlation_id = models.CharField(max_length=64, blank=True)
    is_simulated = models.BooleanField(default=False)
    detail = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField()

    class Meta:
        indexes = [models.Index(fields=["-created_at"], name="event_recent_idx")]


class RateCounter(models.Model):
    key = models.CharField(max_length=120)
    window_start = models.DateTimeField()
    count = models.PositiveIntegerField(default=0)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["key", "window_start"], name="ratecounter_unique_window")]


# --- Simulated provider records (labelled; never provider evidence) --------
class SimulatedConversation(models.Model):
    reference = models.CharField(max_length=48, unique=True)
    deal = models.OneToOneField(Deal, on_delete=models.CASCADE, related_name="simulated_conversation")
    customer = models.ForeignKey(Customer, on_delete=models.CASCADE)
    created_at = models.DateTimeField()


class SimulatedMessage(models.Model):
    attempt_key = models.UUIDField(unique=True)
    conversation = models.ForeignKey(SimulatedConversation, on_delete=models.CASCADE, related_name="outbound")
    provider_message_id = models.CharField(max_length=48, unique=True)
    template = models.CharField(max_length=60)
    body = models.TextField()
    delivery = models.CharField(max_length=10, default="pending")  # pending | delivered | failed
    created_at = models.DateTimeField()


class SimulatedInboundMessage(models.Model):
    class Author(models.TextChoices):
        CUSTOMER = "customer"
        AGENT = "agent"

    reference = models.CharField(max_length=48, unique=True)
    conversation = models.ForeignKey(SimulatedConversation, on_delete=models.CASCADE, related_name="inbound")
    author = models.CharField(max_length=10, choices=Author.choices)
    text = models.CharField(max_length=1000)
    received_at = models.DateTimeField()
    # Single consumption of accepted stop evidence (services.stop_intent,
    # migration 0017): which action it authorized, and when.
    consumed_action = models.CharField(max_length=16, blank=True, default="")
    consumed_at = models.DateTimeField(null=True, blank=True)
    # Consent state the message was received under (migration 0018): id of
    # the customer's latest opt-in ConsentRecord at intake, read under the
    # customer lock (0 = none). NULL for rows from before intake recorded it.
    consent_basis = models.BigIntegerField(null=True, blank=True)
    # The renewal ConsentRecord that resolved this STOP (migration 0019).
    resolved_by_consent = models.BigIntegerField(null=True, blank=True)
    # Durable STOP screening (migration 0020): '' = not yet screened,
    # not_stop = not a STOP instruction (deterministic, text immutable),
    # held = STOP awaiting review, stale = STOP superseded by later consent.
    stop_screen = models.CharField(max_length=10, blank=True, default="")

    class Meta:
        indexes = [models.Index(fields=["id"], name="inbound_unscreened_idx",
                                condition=Q(consumed_action="", stop_screen=""))]
        constraints = [
            models.CheckConstraint(condition=Q(stop_screen__in=["", "not_stop", "held", "stale"]),
                                   name="inbound_stop_screen_valid"),
            models.CheckConstraint(
                condition=(Q(consumed_action="") & Q(consumed_at__isnull=True) & Q(resolved_by_consent__isnull=True))
                | (Q(consumed_action__in=["decline", "opt_out"]) & Q(consumed_at__isnull=False)
                   & Q(resolved_by_consent__isnull=True))
                | (Q(consumed_action__in=["superseded", "review_resolved"]) & Q(consumed_at__isnull=False)
                   & Q(resolved_by_consent__isnull=False)),
                name="inbound_consumption_consistent_v2",
            ),
        ]


# ---------------------------------------------------------------------------
# M4: confirmed orders and inventory reservations. Payment is never collected:
# every order is payment-pending, and a pending order is not revenue.
# Lock order: Customer -> Deal -> Quote -> Product (SKU order) ->
# Inventory (SKU order) -> Order -> Reservation.
# ---------------------------------------------------------------------------
class Order(models.Model):
    class Status(models.TextChoices):
        CONFIRMED = "confirmed", "Confirmed, stock reserved"
        RELEASED = "released", "Reservation released by the retailer"

    class Payment(models.TextChoices):
        PENDING = "pending", "Payment pending"

    reference = models.CharField(max_length=24, unique=True)
    deal = models.OneToOneField(Deal, on_delete=models.PROTECT, related_name="order")
    customer = models.ForeignKey(Customer, on_delete=models.PROTECT, related_name="orders")
    quote = models.OneToOneField(Quote, on_delete=models.PROTECT, related_name="order")
    # The customer-authored inbound message that authorized it: consumed once.
    acceptance_event = models.OneToOneField("SimulatedInboundMessage", null=True, blank=True,
                                            on_delete=models.DO_NOTHING, related_name="order")
    live_acceptance_event = models.OneToOneField("ProviderInboundMessage", null=True, blank=True,
                                                 on_delete=models.DO_NOTHING, related_name="order")
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.CONFIRMED)
    payment_status = models.CharField(max_length=10, choices=Payment.choices, default=Payment.PENDING)
    total_payable_paise = models.BigIntegerField()
    delivery_payable_paise = models.BigIntegerField(default=0)
    fulfilment = models.CharField(max_length=10)
    destination_pin = models.CharField(max_length=6, blank=True, default="")
    confirmed_at = models.DateTimeField()
    review_due_at = models.DateTimeField()  # 24 h after confirmation; flag only, never an automatic release
    released_at = models.DateTimeField(null=True, blank=True)
    released_by = models.CharField(max_length=120, blank=True, default="")
    release_reason = models.CharField(max_length=200, blank=True, default="")
    is_simulated = models.BooleanField(default=True)
    # Acceptance-time evidence (release closure, §3e). Version 0 marks orders
    # confirmed before migration 0023, which recorded none (never backfilled).
    acceptance_evidence = models.JSONField(default=dict, blank=True)
    evidence_version = models.PositiveSmallIntegerField(default=1)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=Q(status__in=["confirmed", "released"]), name="order_status_valid"),
            models.CheckConstraint(
                condition=(Q(acceptance_event__isnull=False, live_acceptance_event__isnull=True)
                           | Q(acceptance_event__isnull=True, live_acceptance_event__isnull=False)),
                name="order_acceptance_event_exclusive"),
            models.CheckConstraint(
                condition=Q(evidence_version=0) | Q(acceptance_evidence__has_keys=[
                    "event_reference", "event_text", "event_received_at", "presented_message", "presented_at",
                    "quote_version", "decided_at"]),
                name="order_acceptance_evidence_recorded"),
            # No payment collection exists: the only payment state is pending.
            models.CheckConstraint(condition=Q(payment_status="pending"), name="order_payment_pending_only"),
            models.CheckConstraint(condition=Q(total_payable_paise__gt=0), name="order_total_positive"),
            models.CheckConstraint(
                condition=(Q(status="confirmed") & Q(released_at__isnull=True))
                | (Q(status="released") & Q(released_at__isnull=False) & Q(released_by__regex=r"\S")
                   & Q(release_reason__regex=r"\S")),
                name="order_release_consistent"),
        ]

    def review_overdue(self, now):
        """Computed from the persisted timestamp; an overdue order is only flagged."""
        return self.status == self.Status.CONFIRMED and now >= self.review_due_at


class OrderLine(models.Model):
    order = models.ForeignKey(Order, on_delete=models.CASCADE, related_name="lines")
    product = models.ForeignKey(Product, on_delete=models.PROTECT)
    sku_snapshot = models.CharField(max_length=40)
    name_snapshot = models.CharField(max_length=120)
    quantity = models.IntegerField()
    unit_net_price_paise = models.BigIntegerField()
    tax_bps = models.IntegerField()
    line_net_paise = models.BigIntegerField()
    line_tax_paise = models.BigIntegerField()
    discount_net_paise = models.BigIntegerField(default=0)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=Q(quantity__gte=1, quantity__lte=10), name="orderline_qty_range"),
            models.UniqueConstraint(fields=["order", "product"], name="orderline_unique_product"),
        ]


class Reservation(models.Model):
    class Status(models.TextChoices):
        ACTIVE = "active"
        RELEASED = "released"

    order = models.OneToOneField(Order, on_delete=models.PROTECT, related_name="reservation")
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.ACTIVE)
    created_at = models.DateTimeField()
    released_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=Q(status__in=["active", "released"]), name="reservation_status_valid"),
            models.CheckConstraint(
                condition=(Q(status="active") & Q(released_at__isnull=True))
                | (Q(status="released") & Q(released_at__isnull=False)),
                name="reservation_release_consistent"),
        ]


class ReservationLine(models.Model):
    reservation = models.ForeignKey(Reservation, on_delete=models.CASCADE, related_name="lines")
    product = models.ForeignKey(Product, on_delete=models.PROTECT)
    quantity = models.IntegerField()

    class Meta:
        constraints = [
            models.CheckConstraint(condition=Q(quantity__gte=1, quantity__lte=10), name="reservationline_qty_range"),
            models.UniqueConstraint(fields=["reservation", "product"], name="reservationline_unique_product"),
        ]


# ---------------------------------------------------------------------------
# Integrity cycle: retailer-approved exact discounts, verified delivery
# addresses, restricted live qualification runs.
# ---------------------------------------------------------------------------
class LineDiscount(models.Model):
    """An exact net amount off one line of one source quotation, approved by
    staff (Admin only; no Kipps route), together with the exact replacement
    terms it authorizes (the source's SKU/quantity set, fulfilment and the
    resulting total payable). At most one active approval per deal and SKU
    (no stacking). It never overrides the margin policy."""

    class Status(models.TextChoices):
        ACTIVE = "active"
        REVOKED = "revoked"

    deal = models.ForeignKey(Deal, on_delete=models.CASCADE, related_name="discounts")
    product = models.ForeignKey(Product, on_delete=models.PROTECT, related_name="+")
    amount_net_paise = models.BigIntegerField()  # per line, exact, before tax
    reason = models.CharField(max_length=200)
    approved_by = models.CharField(max_length=120)
    approved_at = models.DateTimeField()
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.ACTIVE)
    revoked_at = models.DateTimeField(null=True, blank=True)
    # Binding (release closure, §4e).
    source_quote = models.ForeignKey("Quote", null=True, blank=True, on_delete=models.PROTECT, related_name="+")
    source_line = models.ForeignKey("QuoteLine", null=True, blank=True, on_delete=models.PROTECT, related_name="+")
    terms_key = models.CharField(max_length=400, blank=True, default="")
    fulfilment = models.CharField(max_length=10, blank=True, default="")
    destination_pin = models.CharField(max_length=6, blank=True, default="")
    replacement_total_paise = models.BigIntegerField(null=True, blank=True)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=Q(amount_net_paise__gt=0), name="discount_amount_positive"),
            models.CheckConstraint(condition=Q(source_quote__isnull=False) & Q(source_line__isnull=False)
                                   & Q(replacement_total_paise__isnull=False) & ~Q(terms_key=""),
                                   name="discount_bound_to_source_terms"),
            models.CheckConstraint(condition=Q(approved_by__regex=r"\S") & Q(reason__regex=r"\S"),
                                   name="discount_approval_recorded"),
            models.UniqueConstraint(fields=["deal", "product"], condition=Q(status="active"),
                                    name="discount_one_active_per_line"),
            models.CheckConstraint(condition=(Q(status="active") & Q(revoked_at__isnull=True))
                                   | (Q(status="revoked") & Q(revoked_at__isnull=False)),
                                   name="discount_revocation_consistent"),
        ]


class DeliveryAddress(models.Model):
    """A delivery address verified by retailer staff (simulation: SYNTHETIC
    addresses only). Delivery offers need an active verified address whose
    PIN is a retailer-backed zone."""

    customer = models.ForeignKey(Customer, on_delete=models.CASCADE, related_name="addresses")
    address_text = models.CharField(max_length=160)
    pin_code = models.CharField(max_length=6)
    verified_by = models.CharField(max_length=120)
    verified_at = models.DateTimeField()
    evidence_ref = models.CharField(max_length=200)
    active = models.BooleanField(default=True)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=Q(pin_code__regex=r"^[0-9]{6}$"), name="address_pin_six_digits"),
            models.CheckConstraint(condition=Q(verified_by__regex=r"\S") & Q(evidence_ref__regex=r"\S")
                                   & Q(address_text__regex=r"\S"), name="address_verification_recorded"),
            models.UniqueConstraint(fields=["customer"], condition=Q(active=True), name="address_one_active"),
        ]


class QualificationRun(models.Model):
    """Restricted live qualification (design "Durable authority"). Staff
    open one run scoped to environment, tested revision, provider account,
    sender, conversation and one deal, with prerequisite evidence and a UTC
    expiry; it is closed on proof or failure. Live mutations require an open,
    unexpired run for exactly that deal. Live mode itself stays disabled
    (M1-K blocked), so no run can authorize anything today."""

    class Status(models.TextChoices):
        OPEN = "open"
        CLOSED = "closed"

    environment = models.CharField(max_length=10)
    revision = models.CharField(max_length=40)
    provider_account = models.CharField(max_length=80)
    sender = models.CharField(max_length=40)
    conversation_ref = models.CharField(max_length=80, blank=True, default="")
    deal = models.ForeignKey(Deal, on_delete=models.PROTECT, related_name="qualification_runs")
    prerequisite_evidence = models.CharField(max_length=400)
    operator = models.CharField(max_length=120)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.OPEN)
    started_at = models.DateTimeField()
    expires_at = models.DateTimeField()
    closed_at = models.DateTimeField(null=True, blank=True)
    close_reason = models.CharField(max_length=200, blank=True, default="")

    class Meta:
        permissions = [("operate_qualification", "Open and close restricted live qualification runs")]
        constraints = [
            models.UniqueConstraint(fields=["status"], condition=Q(status="open"), name="qualification_one_open"),
            models.CheckConstraint(condition=Q(expires_at__gt=F("started_at")), name="qualification_expiry_after_start"),
            models.CheckConstraint(condition=Q(operator__regex=r"\S") & Q(prerequisite_evidence__regex=r"\S"),
                                   name="qualification_operator_and_evidence"),
            models.CheckConstraint(condition=(Q(status="open") & Q(closed_at__isnull=True))
                                   | (Q(status="closed") & Q(closed_at__isnull=False) & Q(close_reason__regex=r"\S")),
                                   name="qualification_close_consistent"),
        ]


# --- Authenticated live provider evidence (Stage 7.2; strictly separate from Simulated*) ---
class ProviderConversation(models.Model):
    provider = models.CharField(max_length=20, default="kipps")
    provider_account = models.CharField(max_length=80)
    agent_id = models.CharField(max_length=80)
    business_number = models.CharField(max_length=32)
    customer_phone = models.CharField(max_length=32)
    deal = models.OneToOneField(Deal, on_delete=models.PROTECT, related_name="provider_conversation")
    customer = models.ForeignKey(Customer, on_delete=models.PROTECT, related_name="provider_conversations")
    manual_reply_enabled = models.BooleanField(default=False)
    last_synced_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField()

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["provider_account", "agent_id", "business_number", "customer_phone"],
                name="provider_conv_unique_binding",
            ),
        ]


class ProviderOutboundMessage(models.Model):
    conversation = models.ForeignKey(ProviderConversation, on_delete=models.PROTECT, related_name="outbound")
    attempt_key = models.UUIDField(unique=True)
    provider_record_id = models.BigIntegerField(null=True, blank=True)
    provider_message_id = models.CharField(max_length=160, blank=True, default="")
    template_name = models.CharField(max_length=80)
    template_parameters = models.JSONField(default=dict)
    rendered_body = models.TextField()
    provider_content = models.TextField(blank=True, default="")
    delivery_status = models.CharField(max_length=20, default="pending")
    error_message = models.TextField(blank=True, default="")
    sent_at = models.DateTimeField(null=True, blank=True)
    delivered_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField()

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["conversation", "provider_message_id"],
                condition=~Q(provider_message_id=""),
                name="provider_outbound_unique_wamid",
            ),
        ]


class ProviderInboundMessage(models.Model):
    conversation = models.ForeignKey(ProviderConversation, on_delete=models.PROTECT, related_name="inbound")
    provider_account = models.CharField(max_length=80)
    provider_record_id = models.BigIntegerField()
    provider_message_id = models.CharField(max_length=160)
    sender_phone = models.CharField(max_length=32)
    text = models.CharField(max_length=1000)
    received_at = models.DateTimeField()
    consumed_action = models.CharField(max_length=24, blank=True, default="")
    consumed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField()

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["provider_account", "provider_message_id"],
                name="provider_inbound_unique_wamid",
            ),
            models.UniqueConstraint(
                fields=["conversation", "provider_record_id"],
                name="provider_inbound_unique_record_id",
            ),
        ]

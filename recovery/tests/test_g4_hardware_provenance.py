"""M1-G4: first-class hardware identity and a non-bypassable synthetic
boundary.

* Every component of a verified configuration has a manufacturer,
  hardware model and part number.
* Real hardware (is_synthetic = false) cannot be verified with synthetic or
  test-only provenance or evidence.
* is_synthetic and the provenance columns are frozen while verified and are
  part of the evidence fingerprint.
* Outside simulation (LIVE_MODE_ENABLED) offers exclude synthetic components.

The provenance columns are new in migration 0016. Helpers below degrade to
"no provenance" when they do not exist yet, which is exactly the state the
verification rule must refuse (behavioral RED before 0016).
"""
import psycopg
from django.conf import settings
from django.db import IntegrityError, connection, transaction
from django.test import TransactionTestCase, override_settings

from recovery import seeding
from recovery.models import CompatibilityConfiguration, ConfigStatus, Product
from recovery.tests.helpers import make_core_config, mark_verified_for_test

PROVENANCE = ("manufacturer", "hardware_model", "part_number")
CORE = {"cpu": "G4-CPU", "motherboard": "G4-MB", "ram": "G4-RAM", "storage": "G4-SSD", "psu": "G4-PSU",
        "case": "G4-CASE"}


def has_provenance_columns():
    return all(f in {x.name for x in Product._meta.get_fields()} for f in PROVENANCE)


def real(sku):
    """Real-hardware provenance (only where the columns exist)."""
    return {"manufacturer": "Acme Components", "hardware_model": "AC-%s" % sku,
            "part_number": "PN-%s-01" % sku} if has_provenance_columns() else {}


def blank_provenance(cfg):
    if has_provenance_columns():
        Product.objects.filter(configurationitem__configuration=cfg).update(
            manufacturer="", hardware_model=" ", part_number="")


def runtime_connection():
    db = settings.DATABASES["default"]
    creds = settings.DEALRESCUE_RUNTIME_DB
    return psycopg.connect(host=db["HOST"], port=db["PORT"], user=creds["USER"], password=creds["PASSWORD"],
                           dbname=connection.settings_dict["NAME"])


class Base(TransactionTestCase):
    def verify_refused(self, cfg, **override):
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                mark_verified_for_test(CompatibilityConfiguration.objects.get(pk=cfg.pk), **override)
        self.assertEqual(CompatibilityConfiguration.objects.get(pk=cfg.pk).status, ConfigStatus.UNVERIFIED)


class ProvenanceRequiredForVerification(Base):
    def test_components_without_provenance_cannot_be_verified(self):
        cfg = make_core_config(CORE)
        blank_provenance(cfg)
        self.verify_refused(cfg)
        # Python mirror (Admin/ModelForm): the same evidence names the gap.
        from recovery.tests.helpers import verification_fields

        unsaved = CompatibilityConfiguration.objects.get(pk=cfg.pk)
        for name, value in verification_fields(unsaved).items():
            setattr(unsaved, name, value)
        self.assertTrue([p for p in unsaved.verification_problems() if "provenance" in p],
                        unsaved.verification_problems())

    def test_seeded_synthetic_components_carry_synthetic_provenance_and_verify(self):
        seeding.load_all()
        if has_provenance_columns():
            for p in Product.objects.all():
                self.assertEqual((p.manufacturer, p.hardware_model, p.part_number),
                                 ("SYNTHETIC", "SYN-%s" % p.sku, "SYN-PN-%s" % p.sku))
        cfg = CompatibilityConfiguration.objects.get(canonical_key="CASE-1:1|CPU-A1:1|MB-A1:1|PSU-1:1|RAM-16:1|SSD-512:1")
        self.assertEqual(mark_verified_for_test(cfg).status, ConfigStatus.VERIFIED)


class RealHardwareBoundary(Base):
    def real_config(self, **cpu_kw):
        overrides = {sku: dict(is_synthetic=False, **real(sku)) for sku in CORE.values()}
        overrides[CORE["cpu"]].update(cpu_kw)
        return make_core_config(CORE, overrides=overrides)

    def test_real_hardware_with_test_only_evidence_is_refused(self):
        cfg = self.real_config()
        self.verify_refused(cfg)  # helper evidence is 'TEST-ONLY-EVIDENCE'
        self.verify_refused(cfg, evidence_reference="Retailer bench sheet 2026-12", verified_by="Test-only robot")

    def test_real_hardware_with_synthetic_provenance_is_refused(self):
        if not has_provenance_columns():
            self.fail("provenance columns are missing (migration 0016 not applied)")
        cfg = self.real_config(manufacturer="SYNTHETIC")
        self.verify_refused(cfg, evidence_reference="Retailer bench sheet 2026-12", verified_by="A. Retailer")

    def test_real_hardware_with_real_provenance_and_evidence_verifies(self):
        cfg = self.real_config()
        verified = mark_verified_for_test(cfg, evidence_reference="Retailer bench sheet 2026-12",
                                          verified_by="A. Retailer")
        self.assertEqual(verified.status, ConfigStatus.VERIFIED)
        self.assertEqual(verified.verification_problems(), [])


class SyntheticFlagAndProvenanceFrozen(Base):
    def setUp(self):
        self.cfg = mark_verified_for_test(make_core_config(CORE))
        self.cpu = Product.objects.get(sku=CORE["cpu"])

    def test_is_synthetic_change_of_a_verified_component_is_refused(self):
        with runtime_connection() as conn:
            with self.assertRaises(psycopg.errors.CheckViolation):
                with conn.transaction(force_rollback=True):
                    conn.execute("UPDATE recovery_product SET is_synthetic = false WHERE id = %s", [self.cpu.pk])

    def test_provenance_change_of_a_verified_component_is_refused(self):
        if not has_provenance_columns():
            self.fail("provenance columns are missing (migration 0016 not applied)")
        for column in PROVENANCE:
            with self.subTest(column=column), runtime_connection() as conn:
                with self.assertRaises(psycopg.errors.CheckViolation):
                    with conn.transaction(force_rollback=True):
                        conn.execute("UPDATE recovery_product SET %s = 'Other' WHERE id = %%s" % column, [self.cpu.pk])

    def test_admin_mirror_lists_the_frozen_fields(self):
        from recovery.models import FROZEN_COMPONENT_FIELDS

        self.assertEqual(FROZEN_COMPONENT_FIELDS, ("sku", "role", "is_optional", "is_synthetic", "manufacturer",
                                                   "hardware_model", "part_number", "attributes"))

    def test_price_name_active_and_stock_stay_editable_while_verified(self):
        with runtime_connection() as conn:
            with conn.transaction():
                conn.execute("UPDATE recovery_product SET net_unit_price_paise = net_unit_price_paise + 1, "
                             "name = 'renamed', active = false, delivery_eligible = false, tax_bps = 1200, "
                             "net_unit_cost_paise = 1 WHERE id = %s", [self.cpu.pk])
        self.assertEqual(CompatibilityConfiguration.objects.get(pk=self.cfg.pk).verification_problems(), [])


class FingerprintCoversIdentity(Base):
    def test_is_synthetic_and_provenance_change_the_fingerprint(self):
        cfg = make_core_config(CORE)
        base = cfg.current_component_fingerprint()
        changes = {"is_synthetic": False}
        if has_provenance_columns():
            changes.update(manufacturer="Other", hardware_model="Other", part_number="Other")
        for column, value in changes.items():
            with self.subTest(column=column):
                try:
                    with transaction.atomic():
                        Product.objects.filter(sku=CORE["cpu"]).update(**{column: value})
                        changed = cfg.current_component_fingerprint()
                        raise RuntimeError("rollback")
                except RuntimeError:
                    pass
                self.assertNotEqual(changed, base)


class OfferableSyntheticBoundary(Base):
    def setUp(self):
        self.cfg = mark_verified_for_test(make_core_config(CORE))  # synthetic components

    def test_simulation_offers_synthetic_verified_configurations(self):
        self.assertEqual(list(CompatibilityConfiguration.objects.offerable()), [self.cfg])

    @override_settings(LIVE_MODE_ENABLED=True)
    def test_live_mode_excludes_synthetic_components(self):
        self.assertEqual(list(CompatibilityConfiguration.objects.offerable()), [])

    @override_settings(LIVE_MODE_ENABLED=True)
    def test_reset_protection_counts_every_verified_configuration(self):
        with self.assertRaises(seeding.SeedError):
            seeding.reset_and_reload()
        self.assertEqual(CompatibilityConfiguration.objects.get(pk=self.cfg.pk).status, ConfigStatus.VERIFIED)


class Migration0016PreChecks(TransactionTestCase):
    """0016 refuses to apply over, or to be reversed under, a verified
    configuration (disposable database only)."""

    def raw(self, sql, params=None):
        with connection.cursor() as cur:
            cur.execute(sql, params or [])

    def test_forward_and_reverse_refused_while_a_configuration_is_verified(self):
        from recovery.db_guard import DISPOSABLE_TEST_DB_NAME
        from recovery.tests.test_migration_reversal import leaf, migrate_to

        self.assertEqual(connection.settings_dict["NAME"], DISPOSABLE_TEST_DB_NAME)
        head = leaf()[1]
        cfg = mark_verified_for_test(make_core_config(CORE))
        try:
            with self.assertRaisesRegex(RuntimeError, "0016 reverse: verified configurations"):
                migrate_to("0015_component_text_comparison")
            self.raw("UPDATE recovery_compatibilityconfiguration SET status = 'unverified' WHERE id = %s", [cfg.pk])
            migrate_to("0015_component_text_comparison")
            # Re-verify under the 0015 rules (0013 fingerprint formula), then try to upgrade.
            self.raw("UPDATE recovery_compatibilityconfiguration SET status = 'verified', evidence_revision = 2, "
                     "verified_component_fingerprint = dealrescue_component_fingerprint(id) WHERE id = %s", [cfg.pk])
            with self.assertRaisesRegex(RuntimeError, "0016: verified configurations lack hardware provenance"):
                migrate_to("0016_catalogue_identity_and_revision")
            self.raw("UPDATE recovery_compatibilityconfiguration SET status = 'unverified' WHERE id = %s", [cfg.pk])
        finally:
            migrate_to(head)
        self.assertEqual(CompatibilityConfiguration.objects.get(pk=cfg.pk).status, ConfigStatus.UNVERIFIED)

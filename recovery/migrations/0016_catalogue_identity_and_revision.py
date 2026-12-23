"""M1-G3/G4/G5: catalogue identity, hardware provenance and monotonic
evidence revision.

G3 - a product referenced by any issued quotation line cannot be deleted or
     change sku/role (deferred foreign keys would otherwise let a delete plus
     same-id reinsert rebind the quotation). Price, name, tax, cost, active and
     unverified attributes/provenance stay editable.
G4 - new product columns manufacturer, hardware_model, part_number.
     Verification requires all three (non-whitespace) on every component. If
     any component is real hardware (is_synthetic = false), no component's
     provenance and neither the evidence reference nor the verifier may start
     with SYNTHETIC or TEST-ONLY. is_synthetic and the three columns join the
     frozen component fields and the evidence fingerprint.
G5 - once set, evidence_revision never decreases or becomes NULL.
     Re-verification and any change of evidence/binding columns needs a
     strictly higher revision. Revocation and revision changes require READ
     COMMITTED.

Trigger names and guard function signatures are unchanged; the two product
triggers are recreated with the longer column list.

Forward pre-check: refuses while any configuration is verified (the
provenance columns are new and the fingerprint formula changes). Revoke, add
provenance and re-verify with fresh evidence at a higher revision.
Reverse: refuses while any configuration is verified; otherwise restores the
0013 fingerprint and verification functions, the 0015 product and isolation
guards with the 0009/0014 trigger column lists, then drops the three columns
(their values are lost).
"""
import importlib

from django.db import migrations, models

_m0013 = importlib.import_module("recovery.migrations.0013_evidence_fingerprint_binding")
_m0015 = importlib.import_module("recovery.migrations.0015_component_text_comparison")

MARKER = r"'^\s*(synthetic|test-only)'"

FINGERPRINT_FN_0016 = r"""
CREATE OR REPLACE FUNCTION dealrescue_component_fingerprint(cfg_id bigint) RETURNS text
LANGUAGE sql STABLE AS $$
    SELECT CASE WHEN count(*) = 0 OR count(p.id) <> count(*) THEN NULL ELSE
           encode(sha256(convert_to(
               jsonb_agg(jsonb_build_array(p.id, p.sku, i.quantity, p.role, p.is_optional, p.is_synthetic,
                                           p.manufacturer, p.hardware_model, p.part_number, p.attributes)
                         ORDER BY p.sku COLLATE "C")::text, 'UTF8')), 'hex') END
      FROM recovery_configurationitem AS i
      LEFT JOIN recovery_product AS p ON p.id = i.product_id
     WHERE i.configuration_id = cfg_id
$$;
"""

_FROZEN_CHANGED = r"""(NEW.sku IS DISTINCT FROM OLD.sku
             OR NEW.role IS DISTINCT FROM OLD.role
             OR NEW.is_optional IS DISTINCT FROM OLD.is_optional
             OR NEW.is_synthetic IS DISTINCT FROM OLD.is_synthetic
             OR NEW.manufacturer IS DISTINCT FROM OLD.manufacturer
             OR NEW.hardware_model IS DISTINCT FROM OLD.hardware_model
             OR NEW.part_number IS DISTINCT FROM OLD.part_number
             OR NEW.attributes::text IS DISTINCT FROM OLD.attributes::text)"""

PRODUCT_FN_0016 = r"""
CREATE OR REPLACE FUNCTION dealrescue_product_component_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'UPDATE' AND NEW.id IS DISTINCT FROM OLD.id THEN
        RAISE EXCEPTION 'product % primary key cannot change', OLD.sku
            USING ERRCODE = 'check_violation';
    END IF;
    -- G3: an issued quotation keeps pointing at the hardware it was issued for.
    IF TG_OP = 'DELETE' OR NEW.sku IS DISTINCT FROM OLD.sku OR NEW.role IS DISTINCT FROM OLD.role THEN
        IF EXISTS (SELECT 1 FROM recovery_quoteline AS q WHERE q.product_id = OLD.id) THEN
            RAISE EXCEPTION 'product % is referenced by an issued quotation; it cannot be deleted or change sku/role', OLD.sku
                USING ERRCODE = 'check_violation';
        END IF;
    END IF;
    IF TG_OP = 'UPDATE' AND NOT """ + _FROZEN_CHANGED + r""" THEN
        RETURN NEW;
    END IF;
    IF EXISTS (
        SELECT 1
          FROM recovery_configurationitem AS i
          JOIN recovery_compatibilityconfiguration AS c ON c.id = i.configuration_id
         WHERE i.product_id = OLD.id AND c.status = 'verified'
    ) THEN
        IF TG_OP = 'DELETE' THEN
            RAISE EXCEPTION 'product % is part of a verified configuration; it cannot be deleted', OLD.sku
                USING ERRCODE = 'check_violation';
        END IF;
        RAISE EXCEPTION 'product % is part of a verified configuration; sku, role, is_optional, is_synthetic, manufacturer, hardware_model, part_number and attributes cannot change', OLD.sku
            USING ERRCODE = 'check_violation';
    END IF;
    IF TG_OP = 'DELETE' THEN
        RETURN OLD;
    END IF;
    RETURN NEW;
END
$$;
"""

RC_FN_0016 = r"""
CREATE OR REPLACE FUNCTION dealrescue_require_read_committed() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    -- Nested IFs: PL/pgSQL does not short-circuit, and NEW has different
    -- columns per table.
    IF TG_TABLE_NAME = 'recovery_compatibilityconfiguration' THEN
        IF TG_OP = 'INSERT' THEN
            IF NEW.status IS DISTINCT FROM 'verified' THEN
                RETURN NEW;
            END IF;
        ELSIF NOT (NEW.status = 'verified' OR OLD.status = 'verified'
                   OR NEW.evidence_revision IS DISTINCT FROM OLD.evidence_revision) THEN
            RETURN NEW;  -- unverified label/family/notes edits are not integrity-sensitive
        END IF;
    ELSIF TG_TABLE_NAME = 'recovery_product' AND TG_OP = 'UPDATE' THEN
        IF NOT (NEW.id IS DISTINCT FROM OLD.id OR """ + _FROZEN_CHANGED + r""") THEN
            RETURN NEW;
        END IF;
    END IF;
    IF current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION '% on % requires READ COMMITTED (current: %); integrity guards cannot run on a stale snapshot',
            TG_OP, TG_TABLE_NAME, current_setting('transaction_isolation')
            USING ERRCODE = 'invalid_transaction_state';
    END IF;
    IF TG_OP = 'DELETE' THEN
        RETURN OLD;
    END IF;
    RETURN NEW;
END
$$;
"""

_DECL = "    all_cpus_cooler boolean;\n"
_START = "BEGIN\n    IF NEW.status <> 'verified' THEN\n        RETURN NEW;\n    END IF;\n"
_ROLES = "    IF roles IS NULL OR NOT (mandatory <@ roles) THEN\n"
for _anchor in (_DECL, _START, _ROLES):
    assert _m0013.VERIFY_FN_0013.count(_anchor) == 1, _anchor

_REVISION_CHECKS = r"""BEGIN
    -- G5: evidence_revision is monotonic; re-verification and evidence or
    -- binding changes need a strictly higher revision.
    IF TG_OP = 'UPDATE' AND OLD.evidence_revision IS NOT NULL THEN
        IF NEW.evidence_revision IS NULL OR NEW.evidence_revision < OLD.evidence_revision THEN
            RAISE EXCEPTION 'configuration %: evidence_revision cannot decrease (% -> %)',
                NEW.id, OLD.evidence_revision, NEW.evidence_revision
                USING ERRCODE = 'check_violation';
        END IF;
        IF NEW.status = 'verified' AND NEW.evidence_revision <= OLD.evidence_revision
           AND (OLD.status <> 'verified'
                OR NEW.evidence_reference IS DISTINCT FROM OLD.evidence_reference
                OR NEW.verified_by IS DISTINCT FROM OLD.verified_by
                OR NEW.verified_at IS DISTINCT FROM OLD.verified_at
                OR NEW.coverage::text IS DISTINCT FROM OLD.coverage::text
                OR NEW.verified_component_key IS DISTINCT FROM OLD.verified_component_key
                OR NEW.verified_component_fingerprint IS DISTINCT FROM OLD.verified_component_fingerprint) THEN
            RAISE EXCEPTION 'configuration %: re-verifying or updating evidence requires incrementing evidence_revision (still %)',
                NEW.id, NEW.evidence_revision
                USING ERRCODE = 'check_violation';
        END IF;
    END IF;
    IF NEW.status <> 'verified' THEN
        RETURN NEW;
    END IF;
"""

_PROVENANCE_CHECKS = r"""    -- G4: hardware provenance, and no synthetic markers on real hardware.
    SELECT count(*) FILTER (WHERE p.manufacturer !~ '\S' OR p.hardware_model !~ '\S' OR p.part_number !~ '\S'),
           count(*) FILTER (WHERE NOT p.is_synthetic),
           count(*) FILTER (WHERE p.manufacturer ~* MARKER OR p.hardware_model ~* MARKER OR p.part_number ~* MARKER)
      INTO missing_provenance, real_parts, marked_parts
      FROM recovery_configurationitem AS i
      JOIN recovery_product AS p ON p.id = i.product_id
     WHERE i.configuration_id = NEW.id;
    IF missing_provenance > 0 THEN
        RAISE EXCEPTION 'configuration % has % component(s) without manufacturer, hardware_model and part_number; hardware provenance is required for verification',
            NEW.id, missing_provenance
            USING ERRCODE = 'check_violation';
    END IF;
    IF real_parts > 0 AND (marked_parts > 0 OR NEW.evidence_reference ~* MARKER OR NEW.verified_by ~* MARKER) THEN
        RAISE EXCEPTION 'configuration % contains real hardware (is_synthetic = false) but carries synthetic or test-only provenance or evidence',
            NEW.id
            USING ERRCODE = 'check_violation';
    END IF;
""".replace("MARKER", MARKER)

VERIFY_FN_0016 = (_m0013.VERIFY_FN_0013
                  .replace(_DECL, _DECL + "    missing_provenance integer;\n    real_parts integer;\n"
                                          "    marked_parts integer;\n")
                  .replace(_START, _REVISION_CHECKS)
                  .replace(_ROLES, _PROVENANCE_CHECKS + _ROLES))

PRODUCT_COLUMNS_0016 = "id, sku, role, is_optional, is_synthetic, manufacturer, hardware_model, part_number, attributes"
PRODUCT_COLUMNS_OLD = "id, sku, role, is_optional, attributes"


def product_triggers(columns):
    return """
DROP TRIGGER IF EXISTS dealrescue_product_component ON recovery_product;
CREATE TRIGGER dealrescue_product_component
    BEFORE UPDATE OF %(c)s OR DELETE ON recovery_product
    FOR EACH ROW EXECUTE FUNCTION dealrescue_product_component_guard();
DROP TRIGGER IF EXISTS a_dealrescue_rc_product ON recovery_product;
CREATE TRIGGER a_dealrescue_rc_product
    BEFORE UPDATE OF %(c)s OR DELETE ON recovery_product
    FOR EACH ROW EXECUTE FUNCTION dealrescue_require_read_committed();
""" % {"c": columns}


FORWARD = FINGERPRINT_FN_0016 + PRODUCT_FN_0016 + RC_FN_0016 + VERIFY_FN_0016 + product_triggers(PRODUCT_COLUMNS_0016)
REVERSE = (product_triggers(PRODUCT_COLUMNS_OLD) + _m0013.FINGERPRINT_FN + _m0015.PRODUCT_FUNCTION_0015
           + _m0015.RC_FUNCTION_0015 + _m0013.VERIFY_FN_0013)


def _verified(schema_editor):
    with schema_editor.connection.cursor() as cur:
        cur.execute("SELECT canonical_key, verified_component_fingerprint IS DISTINCT FROM "
                    "dealrescue_component_fingerprint(id) FROM recovery_compatibilityconfiguration "
                    "WHERE status = 'verified' ORDER BY canonical_key LIMIT 20")
        return cur.fetchall()


def refuse_if_verified_forward(apps, schema_editor):
    rows = _verified(schema_editor)
    if rows:
        stale = [r[0] for r in rows if r[1]]
        raise RuntimeError(
            "0016: verified configurations lack hardware provenance (new columns) and would be bound to the new "
            "fingerprint formula: %r%s. Revoke them, add manufacturer/hardware_model/part_number, and re-verify "
            "with fresh evidence at a higher evidence_revision."
            % ([r[0] for r in rows], ("; stored fingerprint already mismatched for %r" % stale) if stale else ""))


def refuse_if_verified_reverse(apps, schema_editor):
    rows = _verified(schema_editor)
    if rows:
        raise RuntimeError("0016 reverse: verified configurations are bound to the 0016 fingerprint formula and "
                           "hardware provenance: %r. Revoke them before reversing." % [r[0] for r in rows])


def _provenance_field():
    return models.CharField(blank=True, default="", max_length=80)


class Migration(migrations.Migration):
    dependencies = [("recovery", "0015_component_text_comparison")]

    operations = [
        migrations.RunPython(refuse_if_verified_forward, migrations.RunPython.noop),
        migrations.AddField(model_name="product", name="manufacturer", field=_provenance_field()),
        migrations.AddField(model_name="product", name="hardware_model", field=_provenance_field()),
        migrations.AddField(model_name="product", name="part_number", field=_provenance_field()),
        migrations.RunSQL(FORWARD, REVERSE),
        # Last, so that on reverse it runs first, before anything is changed.
        migrations.RunPython(migrations.RunPython.noop, refuse_if_verified_reverse),
    ]

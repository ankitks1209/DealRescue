"""C2-R4: verification rejects unresolved component references.

Foreign keys are DEFERRABLE INITIALLY DEFERRED, so inside a transaction an
item may reference a product that does not exist yet. 0004's verification
trigger used an INNER JOIN, which silently dropped such items from the
derived key. This version uses a LEFT JOIN and rejects verification when any
item is unresolved at verification time. The binding is then checked against
the complete item set.

Only the verification function changes. The reverse restores 0004's exact
definition (taken from that migration's source, not retyped).
"""
import importlib

from django.db import migrations

_m0004 = importlib.import_module("recovery.migrations.0004_compat_evidence_triggers")
_MARK = "CREATE OR REPLACE FUNCTION dealrescue_item_freeze_guard()"
assert _MARK in _m0004.FORWARD
VERIFY_FN_0004 = _m0004.FORWARD.split(_MARK)[0]
assert "FUNCTION dealrescue_config_verification_guard()" in VERIFY_FN_0004

VERIFY_FN_0006 = r"""
CREATE OR REPLACE FUNCTION dealrescue_config_verification_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    areas text[] := ARRAY['bios','memory','storage','physical','thermal','power','graphics'];
    area text;
    entry jsonb;
    derived text;
    unresolved integer;
BEGIN
    IF NEW.status <> 'verified' THEN
        RETURN NEW;
    END IF;
    IF jsonb_typeof(NEW.coverage) IS DISTINCT FROM 'object' THEN
        RAISE EXCEPTION 'verified configuration % needs object coverage', NEW.id
            USING ERRCODE = 'check_violation';
    END IF;
    IF EXISTS (SELECT 1 FROM jsonb_object_keys(NEW.coverage) AS k WHERE NOT (k = ANY (areas))) THEN
        RAISE EXCEPTION 'verified configuration % has unknown coverage areas', NEW.id
            USING ERRCODE = 'check_violation';
    END IF;
    FOREACH area IN ARRAY areas LOOP
        entry := NEW.coverage -> area;
        IF entry IS NULL
           OR jsonb_typeof(entry) IS DISTINCT FROM 'object'
           OR COALESCE(entry ->> 'status', '') NOT IN ('evidence', 'not_applicable')
           OR jsonb_typeof(entry -> 'detail') IS DISTINCT FROM 'string'
           OR (entry ->> 'detail') !~ '\S' THEN
            RAISE EXCEPTION 'verified configuration % lacks valid coverage for area %', NEW.id, area
                USING ERRCODE = 'check_violation';
        END IF;
    END LOOP;
    SELECT count(*) FILTER (WHERE p.id IS NULL),
           string_agg(p.sku || ':' || i.quantity::text, '|' ORDER BY p.sku COLLATE "C")
      INTO unresolved, derived
      FROM recovery_configurationitem AS i
      LEFT JOIN recovery_product AS p ON p.id = i.product_id
     WHERE i.configuration_id = NEW.id;
    IF unresolved > 0 THEN
        RAISE EXCEPTION 'configuration % has % unresolved component reference(s); cannot verify', NEW.id, unresolved
            USING ERRCODE = 'check_violation';
    END IF;
    IF derived IS NULL
       OR derived <> NEW.canonical_key
       OR NEW.verified_component_key IS DISTINCT FROM NEW.canonical_key THEN
        RAISE EXCEPTION 'verification of configuration % is not bound to its actual component set', NEW.id
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END
$$;
"""


class Migration(migrations.Migration):
    dependencies = [("recovery", "0005_product_sku_charset")]

    operations = [migrations.RunSQL(VERIFY_FN_0006, VERIFY_FN_0004)]

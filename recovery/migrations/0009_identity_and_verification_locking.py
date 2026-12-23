"""M1-L closure: product identity guards and race-free verification.

1. Product identity. Foreign keys are DEFERRABLE, so a referenced row could be
   deleted (or its primary key moved) and a different row inserted under the
   old id before COMMIT.
   - A product's primary key can never change.
   - A product used by a verified configuration cannot be deleted, and its
     sku, role, is_optional and attributes stay frozen (as in 0007).
2. A verified configuration cannot be deleted. Revoke it first.
3. Verification locks its items and component products FOR SHARE (in id
   order) before deriving the key. A concurrent product or item change
   therefore either commits first and is seen by the derivation, or waits and
   then meets the freeze guards. If any resolved component cannot be locked
   (it was replaced concurrently), verification fails with
   serialization_failure (40001) and must be retried.

Reverse: restores 0007's verification function and product guard/trigger
(from that migration's source) and drops the configuration delete guard.
"""
import importlib

from django.db import migrations

_m0007 = importlib.import_module("recovery.migrations.0007_core_roles")

VERIFY_FN_0009 = r"""
CREATE OR REPLACE FUNCTION dealrescue_config_verification_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    areas text[] := ARRAY['bios','memory','storage','physical','thermal','power','graphics'];
    mandatory text[] := ARRAY['cpu','motherboard','ram','storage','psu','case'];
    core_allowed text[] := ARRAY['cpu','motherboard','ram','storage','psu','case','gpu','cooling'];
    area text;
    entry jsonb;
    derived text;
    unresolved integer;
    total_items integer;
    locked integer := 0;
    r record;
    roles text[];
    excluded integer;
    all_cpus_igpu boolean;
    all_cpus_cooler boolean;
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
    -- Lock every item and its product (stable order) before deriving anything.
    FOR r IN
        SELECT i.id FROM recovery_configurationitem AS i
          JOIN recovery_product AS p ON p.id = i.product_id
         WHERE i.configuration_id = NEW.id
         ORDER BY p.id, i.id
           FOR SHARE OF i, p
    LOOP
        locked := locked + 1;
    END LOOP;
    SELECT count(*),
           count(*) FILTER (WHERE p.id IS NULL),
           string_agg(p.sku || ':' || i.quantity::text, '|' ORDER BY p.sku COLLATE "C"),
           array_agg(DISTINCT p.role) FILTER (WHERE p.id IS NOT NULL),
           count(*) FILTER (WHERE p.id IS NOT NULL AND (p.is_optional OR NOT (p.role = ANY (core_allowed)))),
           COALESCE(bool_and(COALESCE((p.attributes -> 'integrated_graphics') = 'true'::jsonb, false))
                        FILTER (WHERE p.role = 'cpu'), false),
           COALESCE(bool_and(COALESCE((p.attributes -> 'cooler_included') = 'true'::jsonb, false))
                        FILTER (WHERE p.role = 'cpu'), false)
      INTO total_items, unresolved, derived, roles, excluded, all_cpus_igpu, all_cpus_cooler
      FROM recovery_configurationitem AS i
      LEFT JOIN recovery_product AS p ON p.id = i.product_id
     WHERE i.configuration_id = NEW.id;
    IF unresolved > 0 THEN
        RAISE EXCEPTION 'configuration % has % unresolved component reference(s); cannot verify', NEW.id, unresolved
            USING ERRCODE = 'check_violation';
    END IF;
    IF locked <> total_items THEN
        RAISE EXCEPTION 'configuration % components changed concurrently during verification; retry', NEW.id
            USING ERRCODE = 'serialization_failure';
    END IF;
    IF roles IS NULL OR NOT (mandatory <@ roles) THEN
        RAISE EXCEPTION 'configuration % lacks mandatory core roles', NEW.id
            USING ERRCODE = 'check_violation';
    END IF;
    IF excluded > 0 THEN
        RAISE EXCEPTION 'configuration % includes optional or accessory products in its core', NEW.id
            USING ERRCODE = 'check_violation';
    END IF;
    IF NOT all_cpus_igpu AND NOT ('gpu' = ANY (roles)) THEN
        RAISE EXCEPTION 'configuration % requires a gpu', NEW.id
            USING ERRCODE = 'check_violation';
    END IF;
    IF NOT all_cpus_cooler AND NOT ('cooling' = ANY (roles)) THEN
        RAISE EXCEPTION 'configuration % requires a cooling item', NEW.id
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

PRODUCT_GUARD_0009 = r"""
DROP TRIGGER IF EXISTS dealrescue_product_component ON recovery_product;

CREATE OR REPLACE FUNCTION dealrescue_product_component_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'UPDATE' AND NEW.id IS DISTINCT FROM OLD.id THEN
        RAISE EXCEPTION 'product % primary key cannot change', OLD.sku
            USING ERRCODE = 'check_violation';
    END IF;
    IF TG_OP = 'UPDATE' AND NOT (NEW.sku IS DISTINCT FROM OLD.sku
                                 OR NEW.role IS DISTINCT FROM OLD.role
                                 OR NEW.is_optional IS DISTINCT FROM OLD.is_optional
                                 OR NEW.attributes IS DISTINCT FROM OLD.attributes) THEN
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
        RAISE EXCEPTION 'product % is part of a verified configuration; sku, role, is_optional and attributes cannot change', OLD.sku
            USING ERRCODE = 'check_violation';
    END IF;
    IF TG_OP = 'DELETE' THEN
        RETURN OLD;
    END IF;
    RETURN NEW;
END
$$;

CREATE TRIGGER dealrescue_product_component
    BEFORE UPDATE OF id, sku, role, is_optional, attributes OR DELETE ON recovery_product
    FOR EACH ROW EXECUTE FUNCTION dealrescue_product_component_guard();

CREATE OR REPLACE FUNCTION dealrescue_config_delete_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF OLD.status = 'verified' THEN
        RAISE EXCEPTION 'verified configuration % cannot be deleted; revoke verification first', OLD.id
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN OLD;
END
$$;

CREATE TRIGGER dealrescue_config_delete
    BEFORE DELETE ON recovery_compatibilityconfiguration
    FOR EACH ROW EXECUTE FUNCTION dealrescue_config_delete_guard();
"""

PRODUCT_GUARD_REVERSE = (
    "DROP TRIGGER IF EXISTS dealrescue_config_delete ON recovery_compatibilityconfiguration;\n"
    "DROP FUNCTION IF EXISTS dealrescue_config_delete_guard();\n"
    "DROP TRIGGER IF EXISTS dealrescue_product_component ON recovery_product;\n"
    + _m0007.PRODUCT_GUARD_0007
)


class Migration(migrations.Migration):
    dependencies = [("recovery", "0008_m2_recovery_workflow")]

    operations = [
        migrations.RunSQL(VERIFY_FN_0009, _m0007.VERIFY_FN_0007),
        migrations.RunSQL(PRODUCT_GUARD_0009, PRODUCT_GUARD_REVERSE),
    ]

"""Database-enforced compatibility-evidence rules (R3).

Row triggers cover every ORM path (save, queryset update, bulk_create,
delete) and raw SQL. Violations raise SQLSTATE 23514 (check_violation), which
Django surfaces as IntegrityError.

1. A configuration may be (or stay) VERIFIED only if each of the seven
   coverage areas is {"status": "evidence"|"not_applicable", "detail": text
   with a non-space character}, no unknown area is present, and the
   canonical key equals both verified_component_key and the key derived from
   its actual items (SKU order uses COLLATE "C" to match Python's sort).
2. Items of a VERIFIED configuration cannot be inserted, changed, moved or
   deleted. A no-op UPDATE is allowed. The parent row is locked FOR SHARE so a
   concurrent verification cannot interleave with an item change.
3. A product SKU used by a VERIFIED configuration cannot be renamed.

Known limit: TRUNCATE bypasses row triggers. No application path uses it.
Django's TransactionTestCase flush does, which only affects the disposable
test database.
"""
from django.db import migrations

AREAS = "ARRAY['bios','memory','storage','physical','thermal','power','graphics']"

FORWARD = r"""
CREATE OR REPLACE FUNCTION dealrescue_config_verification_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    areas text[] := %(areas)s;
    area text;
    entry jsonb;
    derived text;
BEGIN
    IF NEW.status <> 'verified' THEN
        RETURN NEW;
    END IF;
    IF jsonb_typeof(NEW.coverage) IS DISTINCT FROM 'object' THEN
        RAISE EXCEPTION 'verified configuration %% needs object coverage', NEW.id
            USING ERRCODE = 'check_violation';
    END IF;
    IF EXISTS (SELECT 1 FROM jsonb_object_keys(NEW.coverage) AS k WHERE NOT (k = ANY (areas))) THEN
        RAISE EXCEPTION 'verified configuration %% has unknown coverage areas', NEW.id
            USING ERRCODE = 'check_violation';
    END IF;
    FOREACH area IN ARRAY areas LOOP
        entry := NEW.coverage -> area;
        IF entry IS NULL
           OR jsonb_typeof(entry) IS DISTINCT FROM 'object'
           OR COALESCE(entry ->> 'status', '') NOT IN ('evidence', 'not_applicable')
           OR jsonb_typeof(entry -> 'detail') IS DISTINCT FROM 'string'
           OR (entry ->> 'detail') !~ '\S' THEN
            RAISE EXCEPTION 'verified configuration %% lacks valid coverage for area %%', NEW.id, area
                USING ERRCODE = 'check_violation';
        END IF;
    END LOOP;
    SELECT string_agg(p.sku || ':' || i.quantity::text, '|' ORDER BY p.sku COLLATE "C")
      INTO derived
      FROM recovery_configurationitem AS i
      JOIN recovery_product AS p ON p.id = i.product_id
     WHERE i.configuration_id = NEW.id;
    IF derived IS NULL
       OR derived <> NEW.canonical_key
       OR NEW.verified_component_key IS DISTINCT FROM NEW.canonical_key THEN
        RAISE EXCEPTION 'verification of configuration %% is not bound to its actual component set', NEW.id
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END
$$;

CREATE OR REPLACE FUNCTION dealrescue_item_freeze_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    parent_status text;
BEGIN
    IF TG_OP = 'UPDATE' AND NEW IS NOT DISTINCT FROM OLD THEN
        RETURN NEW;
    END IF;
    IF TG_OP IN ('UPDATE', 'DELETE') THEN
        SELECT c.status INTO parent_status
          FROM recovery_compatibilityconfiguration AS c
         WHERE c.id = OLD.configuration_id
           FOR SHARE;
        IF parent_status = 'verified' THEN
            RAISE EXCEPTION 'items of verified configuration %% cannot change', OLD.configuration_id
                USING ERRCODE = 'check_violation';
        END IF;
    END IF;
    IF TG_OP IN ('INSERT', 'UPDATE') THEN
        SELECT c.status INTO parent_status
          FROM recovery_compatibilityconfiguration AS c
         WHERE c.id = NEW.configuration_id
           FOR SHARE;
        IF parent_status = 'verified' THEN
            RAISE EXCEPTION 'items of verified configuration %% cannot change', NEW.configuration_id
                USING ERRCODE = 'check_violation';
        END IF;
    END IF;
    IF TG_OP = 'DELETE' THEN
        RETURN OLD;
    END IF;
    RETURN NEW;
END
$$;

CREATE OR REPLACE FUNCTION dealrescue_product_sku_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.sku IS DISTINCT FROM OLD.sku AND EXISTS (
        SELECT 1
          FROM recovery_configurationitem AS i
          JOIN recovery_compatibilityconfiguration AS c ON c.id = i.configuration_id
         WHERE i.product_id = OLD.id AND c.status = 'verified'
    ) THEN
        RAISE EXCEPTION 'product %% is part of a verified configuration; SKU cannot change', OLD.sku
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END
$$;

CREATE TRIGGER dealrescue_config_verification
    BEFORE INSERT OR UPDATE ON recovery_compatibilityconfiguration
    FOR EACH ROW EXECUTE FUNCTION dealrescue_config_verification_guard();

CREATE TRIGGER dealrescue_item_freeze
    BEFORE INSERT OR UPDATE OR DELETE ON recovery_configurationitem
    FOR EACH ROW EXECUTE FUNCTION dealrescue_item_freeze_guard();

CREATE TRIGGER dealrescue_product_sku
    BEFORE UPDATE OF sku ON recovery_product
    FOR EACH ROW EXECUTE FUNCTION dealrescue_product_sku_guard();
""" % {"areas": AREAS}

REVERSE = """
DROP TRIGGER IF EXISTS dealrescue_product_sku ON recovery_product;
DROP TRIGGER IF EXISTS dealrescue_item_freeze ON recovery_configurationitem;
DROP TRIGGER IF EXISTS dealrescue_config_verification ON recovery_compatibilityconfiguration;
DROP FUNCTION IF EXISTS dealrescue_product_sku_guard();
DROP FUNCTION IF EXISTS dealrescue_item_freeze_guard();
DROP FUNCTION IF EXISTS dealrescue_config_verification_guard();
"""


class Migration(migrations.Migration):
    dependencies = [("recovery", "0003_compat_evidence_constraint")]

    operations = [migrations.RunSQL(FORWARD, REVERSE)]

"""F4: integrity guards require READ COMMITTED.

The guards read other rows (is the configuration verified? which items does
it have?). Under REPEATABLE READ or SERIALIZABLE those reads use the
transaction's start snapshot, so a change that waited for a concurrent
verification could still see the configuration as unverified and commit
(stale snapshot). Each guard now refuses, with SQLSTATE 25000
(invalid_transaction_state), any integrity-sensitive mutation outside READ
COMMITTED. This is enforced in the database, so it covers every client:
Django, psql or a direct runtime-role connection.

Covered:
  * verification (configuration inserted or updated with status verified);
  * every component item insert, update and delete;
  * product updates of sku, role, is_optional or attributes, primary-key
    changes and deletes.
Price, cost, tax, name, active-flag and stock writes are unaffected at any
isolation level.

Reverse: drops the wrapper triggers and the helper function.
"""
from django.db import migrations

FORWARD = r"""
CREATE OR REPLACE FUNCTION dealrescue_require_read_committed() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    -- Nested IFs: PL/pgSQL does not short-circuit, and NEW has different
    -- columns per table.
    IF TG_TABLE_NAME = 'recovery_compatibilityconfiguration' THEN
        IF NEW.status IS DISTINCT FROM 'verified' THEN
            RETURN NEW;  -- only verification is integrity-sensitive here
        END IF;
    ELSIF TG_TABLE_NAME = 'recovery_product' AND TG_OP = 'UPDATE' THEN
        IF NOT (NEW.id IS DISTINCT FROM OLD.id OR NEW.sku IS DISTINCT FROM OLD.sku
                OR NEW.role IS DISTINCT FROM OLD.role OR NEW.is_optional IS DISTINCT FROM OLD.is_optional
                OR NEW.attributes IS DISTINCT FROM OLD.attributes) THEN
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

-- Named with a leading "a_" so they fire before the existing guards
-- (PostgreSQL runs same-event triggers in name order).
CREATE TRIGGER a_dealrescue_rc_config
    BEFORE INSERT OR UPDATE ON recovery_compatibilityconfiguration
    FOR EACH ROW EXECUTE FUNCTION dealrescue_require_read_committed();
CREATE TRIGGER a_dealrescue_rc_item
    BEFORE INSERT OR UPDATE OR DELETE ON recovery_configurationitem
    FOR EACH ROW EXECUTE FUNCTION dealrescue_require_read_committed();
CREATE TRIGGER a_dealrescue_rc_product
    BEFORE UPDATE OF id, sku, role, is_optional, attributes OR DELETE ON recovery_product
    FOR EACH ROW EXECUTE FUNCTION dealrescue_require_read_committed();
"""

REVERSE = """
DROP TRIGGER IF EXISTS a_dealrescue_rc_product ON recovery_product;
DROP TRIGGER IF EXISTS a_dealrescue_rc_item ON recovery_configurationitem;
DROP TRIGGER IF EXISTS a_dealrescue_rc_config ON recovery_compatibilityconfiguration;
DROP FUNCTION IF EXISTS dealrescue_require_read_committed();
"""


class Migration(migrations.Migration):
    dependencies = [("recovery", "0013_evidence_fingerprint_binding")]

    operations = [migrations.RunSQL(FORWARD, REVERSE)]

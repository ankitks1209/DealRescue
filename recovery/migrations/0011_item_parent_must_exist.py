"""F2: a component may only be inserted into, or moved to, a configuration
that exists and can be locked.

0004's item freeze guard read the parent's status without requiring the row
to exist. Under deferred foreign keys an item could be attached to a parent
id that was not visible yet (created concurrently, created later in the same
transaction, or a same-id replacement), so a configuration could be verified
without seeing that item and then commit with it. Now the target parent row
is locked FOR SHARE and must exist; a concurrent verification or replacement
of that row is waited for and then re-read. Deletions of items whose parent
row is already gone are still allowed (cleanup of orphans).

Reverse restores 0004's function text from that migration's source.
"""
import importlib

from django.db import migrations

_m0004 = importlib.import_module("recovery.migrations.0004_compat_evidence_triggers")
_START = "CREATE OR REPLACE FUNCTION dealrescue_item_freeze_guard()"
_END = "CREATE OR REPLACE FUNCTION dealrescue_product_sku_guard()"
assert _START in _m0004.FORWARD and _END in _m0004.FORWARD
ITEM_FREEZE_0004 = _START + _m0004.FORWARD.split(_START)[1].split(_END)[0]

ITEM_FREEZE_0011 = r"""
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
        IF FOUND AND parent_status = 'verified' THEN
            RAISE EXCEPTION 'items of verified configuration % cannot change', OLD.configuration_id
                USING ERRCODE = 'check_violation';
        END IF;
    END IF;
    IF TG_OP IN ('INSERT', 'UPDATE') THEN
        SELECT c.status INTO parent_status
          FROM recovery_compatibilityconfiguration AS c
         WHERE c.id = NEW.configuration_id
           FOR SHARE;
        IF NOT FOUND THEN
            RAISE EXCEPTION 'configuration % does not exist or is not committed; create it before adding components',
                NEW.configuration_id USING ERRCODE = 'foreign_key_violation';
        END IF;
        IF parent_status = 'verified' THEN
            RAISE EXCEPTION 'items of verified configuration % cannot change', NEW.configuration_id
                USING ERRCODE = 'check_violation';
        END IF;
    END IF;
    IF TG_OP = 'DELETE' THEN
        RETURN OLD;
    END IF;
    RETURN NEW;
END
$$;
"""


class Migration(migrations.Migration):
    dependencies = [("recovery", "0010_runtime_role_privileges")]

    operations = [migrations.RunSQL(ITEM_FREEZE_0011, ITEM_FREEZE_0004)]

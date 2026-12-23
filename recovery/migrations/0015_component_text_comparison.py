"""Targeted finding 6: guards compare component state the way the evidence
fingerprint does.

``dealrescue_component_fingerprint`` (0013) hashes the jsonb *text* of the
attributes, while the product guard (0009) and the READ COMMITTED guard
(0014) compared ``attributes`` with jsonb equality. jsonb equality treats
numerically equal values as equal ('650' = '650.0'), so such a rewrite of a
verified component passed both guards and left the configuration with a
fingerprint that no longer matched its components.

Both guards now compare ``attributes::text`` (the same canonical text the
fingerprint hashes). sku/role are text and is_optional is boolean, whose
equality already matches their text form under deterministic collations.

Pre-check: refuses to apply while any verified configuration's stored
fingerprint differs from the current one (revoke and re-verify it first);
the migration never rewrites stored evidence.

Reverse restores the 0009 product guard and the 0014 isolation guard
function (jsonb equality). Triggers are unchanged in both directions.
"""
import importlib

from django.db import migrations

_m0009 = importlib.import_module("recovery.migrations.0009_identity_and_verification_locking")
_m0014 = importlib.import_module("recovery.migrations.0014_require_read_committed")

_OLD = "NEW.attributes IS DISTINCT FROM OLD.attributes"
_NEW = "NEW.attributes::text IS DISTINCT FROM OLD.attributes::text"

_TRIGGER_MARK = "-- Named with a leading"
assert _m0014.FORWARD.count(_TRIGGER_MARK) == 1
RC_FUNCTION_0014 = _m0014.FORWARD.split(_TRIGGER_MARK)[0]
assert RC_FUNCTION_0014.count(_OLD) == 1
RC_FUNCTION_0015 = RC_FUNCTION_0014.replace(_OLD, _NEW)

_FN_START = "CREATE OR REPLACE FUNCTION dealrescue_product_component_guard()"
_FN_END = "CREATE TRIGGER dealrescue_product_component"
PRODUCT_FUNCTION_0009 = _m0009.PRODUCT_GUARD_0009[_m0009.PRODUCT_GUARD_0009.index(_FN_START):
                                                  _m0009.PRODUCT_GUARD_0009.index(_FN_END)]
assert PRODUCT_FUNCTION_0009.count(_OLD) == 1
PRODUCT_FUNCTION_0015 = PRODUCT_FUNCTION_0009.replace(_OLD, _NEW)

FORWARD = PRODUCT_FUNCTION_0015 + RC_FUNCTION_0015
REVERSE = PRODUCT_FUNCTION_0009 + RC_FUNCTION_0014


def refuse_if_inconsistent(apps, schema_editor):
    with schema_editor.connection.cursor() as cur:
        cur.execute("SELECT canonical_key FROM recovery_compatibilityconfiguration WHERE status = 'verified' "
                    "AND verified_component_fingerprint IS DISTINCT FROM dealrescue_component_fingerprint(id) "
                    "ORDER BY canonical_key LIMIT 20")
        stale = [r[0] for r in cur.fetchall()]
    if stale:
        raise RuntimeError("0015: verified configurations whose stored fingerprint no longer matches their "
                           "components: %r. Revoke and re-verify them with fresh evidence first." % stale)


class Migration(migrations.Migration):
    dependencies = [("recovery", "0014_require_read_committed")]

    operations = [
        migrations.RunPython(refuse_if_inconsistent, migrations.RunPython.noop),
        migrations.RunSQL(FORWARD, REVERSE),
    ]

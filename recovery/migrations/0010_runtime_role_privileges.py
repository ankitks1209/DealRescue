"""M1-L closure: least-privilege runtime role.

Runs as the owner role (dealrescue_<env>_owner), which must own every object
in the public schema. Ownership of existing databases is transferred
beforehand by scripts/db_roles.sh (cluster superuser, with a backup). For a
freshly created disposable test database, the owner creates everything.

The runtime role (dealrescue_<env>) gets:
  * CONNECT on this database only (PUBLIC loses CONNECT and TEMP);
  * USAGE on schema public (no CREATE);
  * SELECT/INSERT/UPDATE/DELETE on all tables (django_migrations: SELECT);
  * USAGE/SELECT on sequences;
  * the same DML on tables that future migrations create (default privileges).
It gets no TRUNCATE, TRIGGER or REFERENCES, owns nothing and is not a member
of the owner role. Row triggers therefore cannot be bypassed by the
application.

Reverse revokes the runtime grants and default privileges. It does not change
ownership or restore PUBLIC access.
"""
from django.conf import settings
from django.db import migrations


def _names(schema_editor):
    qn = schema_editor.connection.ops.quote_name
    with schema_editor.connection.cursor() as cur:
        cur.execute("SELECT current_user, current_database()")
        user, db = cur.fetchone()
    return user, db, qn(settings.DEALRESCUE_OWNER_ROLE), qn(settings.DEALRESCUE_RUNTIME_ROLE), qn(db)


def apply(apps, schema_editor):
    user, db, owner, runtime, qdb = _names(schema_editor)
    if user != settings.DEALRESCUE_OWNER_ROLE:
        raise RuntimeError("0010 must run as %s (connected as %s). Use DEALRESCUE_DB_ROLE=owner."
                           % (settings.DEALRESCUE_OWNER_ROLE, user))
    with schema_editor.connection.cursor() as cur:
        cur.execute("""
            SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
             WHERE n.nspname = 'public' AND c.relkind IN ('r','p','S','v','m') AND c.relowner <> current_user::regrole
            UNION ALL
            SELECT p.proname FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
             WHERE n.nspname = 'public' AND p.proowner <> current_user::regrole
            UNION ALL
            SELECT datname FROM pg_database WHERE datname = current_database() AND datdba <> current_user::regrole
        """)
        foreign = [r[0] for r in cur.fetchall()]
    if foreign:
        raise RuntimeError("0010: objects not owned by %s: %s. Transfer ownership first (scripts/db_roles.sh apply)."
                           % (user, ", ".join(sorted(foreign)[:20])))
    for sql in (
        "REVOKE ALL ON DATABASE %s FROM PUBLIC" % qdb,
        "GRANT CONNECT ON DATABASE %s TO %s" % (qdb, runtime),
        "REVOKE CREATE ON SCHEMA public FROM PUBLIC",
        "GRANT USAGE ON SCHEMA public TO %s" % runtime,
        "REVOKE ALL ON ALL TABLES IN SCHEMA public FROM %s" % runtime,
        "GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO %s" % runtime,
        "REVOKE INSERT, UPDATE, DELETE ON django_migrations FROM %s" % runtime,
        "GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO %s" % runtime,
        "ALTER DEFAULT PRIVILEGES FOR ROLE %s IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO %s"
        % (owner, runtime),
        "ALTER DEFAULT PRIVILEGES FOR ROLE %s IN SCHEMA public GRANT USAGE, SELECT ON SEQUENCES TO %s"
        % (owner, runtime),
    ):
        schema_editor.execute(sql)


def revert(apps, schema_editor):
    user, db, owner, runtime, qdb = _names(schema_editor)
    for sql in (
        "ALTER DEFAULT PRIVILEGES FOR ROLE %s IN SCHEMA public REVOKE ALL ON TABLES FROM %s" % (owner, runtime),
        "ALTER DEFAULT PRIVILEGES FOR ROLE %s IN SCHEMA public REVOKE ALL ON SEQUENCES FROM %s" % (owner, runtime),
        "REVOKE ALL ON ALL TABLES IN SCHEMA public FROM %s" % runtime,
        "REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM %s" % runtime,
        "REVOKE USAGE ON SCHEMA public FROM %s" % runtime,
        "REVOKE CONNECT ON DATABASE %s FROM %s" % (qdb, runtime),
    ):
        schema_editor.execute(sql)


class Migration(migrations.Migration):
    dependencies = [("recovery", "0009_identity_and_verification_locking")]

    operations = [migrations.RunPython(apply, revert)]

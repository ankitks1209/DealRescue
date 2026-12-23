"""Privileged database maintenance (cluster superuser over the project socket).

Every privileged operation:
  * connects only to the project cluster's socket by absolute path
    (<BASE_DIR>/.pgrun, port from DEALRESCUE_EXPECTED);
  * verifies, on the connection that will make the change, the same identity
    contract recovery.db_guard applies to application connections (server
    major version, cluster marker, data directory, port, database, role,
    purpose marker) plus maintenance rules: exact database, superuser
    authority equal to the invoking OS user, purpose marker equal to the
    environment (also for the disposable database);
  * changes ownership only through explicitly scoped ALTER ... OWNER TO
    statements for objects inside the connected database and for that
    database itself. REASSIGN OWNED is never used: it also reassigns shared
    objects (other databases, tablespaces) owned by the same role;
  * compares a snapshot of all non-target cluster state before COMMIT and
    rolls back if anything outside the target changed.
Only the designated disposable database may be created, dropped or restored.
"""
import getpass
import hashlib
import json
import os
import re
import subprocess
import tempfile
import time
from pathlib import Path

import psycopg
from django.conf import settings
from psycopg import sql

from . import db_guard
from .db_guard import DISPOSABLE_TEST_DB_NAME, DatabaseTargetError
from .privileges import privilege_problems, privilege_report, quote_ident, runtime_grant_statements

PG_BIN = Path("/opt/homebrew/bin")
ENV_TARGETS = {
    "dev": ("dealrescue_dev",),
    "demo": ("dealrescue_demo",),
    "test": ("dealrescue_test", DISPOSABLE_TEST_DB_NAME),
}


class MaintenanceError(RuntimeError):
    pass


def socket_dir():
    return (Path(settings.BASE_DIR) / ".pgrun").resolve()


def port():
    return int(settings.DEALRESCUE_EXPECTED["port"])


def maintenance_user():
    return getpass.getuser()


def env():
    return settings.DEALRESCUE_ENV


def roles():
    return settings.DEALRESCUE_RUNTIME_ROLE, settings.DEALRESCUE_OWNER_ROLE


def check_target_name(dbname, allow_postgres=False):
    if allow_postgres and dbname == "postgres":
        return dbname
    if dbname not in ENV_TARGETS[env()]:
        raise DatabaseTargetError("maintenance target %r does not belong to env %r" % (dbname, env()))
    return dbname


def connect(dbname):
    return psycopg.connect(host=str(socket_dir()), port=port(), dbname=dbname, user=maintenance_user(),
                           autocommit=False, connect_timeout=5)


def child_env():
    """Environment for pg_dump/pg_restore/psql: no secrets loaded from the
    .env files and no libpq variables, so only explicit arguments apply."""
    return {"PATH": "/usr/bin:/bin:%s" % PG_BIN, "HOME": os.environ.get("HOME", ""), "LANG": "C"}


def maintenance_problems(identity, authority, dbname):
    """db_guard identity contract plus the stricter maintenance rules."""
    if dbname == "postgres":
        # The cluster maintenance database: db_guard admits it (without a
        # purpose marker) only in explicit maintenance mode.
        expected = dict(settings.DEALRESCUE_EXPECTED, env="test", role=maintenance_user(), db_name="dealrescue_test",
                        allow_maintenance_db=True)
    else:
        expected = dict(settings.DEALRESCUE_EXPECTED, role=maintenance_user(), db_name=dbname,
                        allow_maintenance_db=False)
    problems = db_guard.evaluate_identity(identity, expected)
    # Durable cluster marker: the superuser reads the ALTER SYSTEM value from
    # the configuration files, so a session-level override cannot fake it.
    durable = authority.get("durable_cluster_id")
    if not durable or durable != settings.DEALRESCUE_EXPECTED["cluster_id"] or durable != identity.get("cluster_id"):
        problems.append("durable cluster marker missing, different or overridden for this session")
    if identity.get("database") != dbname:
        problems.append("connected database %r is not the requested %r" % (identity.get("database"), dbname))
    if dbname != "postgres" and identity.get("purpose") != env():
        problems.append("purpose marker %r is not %r" % (identity.get("purpose"), env()))
    if not authority.get("superuser"):
        problems.append("connected authority is not a superuser")
    if authority.get("session_user") != maintenance_user() or authority.get("current_user") != maintenance_user():
        problems.append("connected authority %r/%r is not the invoking user %r"
                        % (authority.get("session_user"), authority.get("current_user"), maintenance_user()))
    if identity.get("server_addr") is not None:
        problems.append("maintenance must use the project unix socket, not TCP")
    return sorted(set(problems))


def authority_of(conn):
    with conn.cursor() as cur:
        cur.execute("SELECT session_user, current_user, rolsuper FROM pg_roles WHERE rolname = current_user")
        session, current, superuser = cur.fetchone()
        durable = None
        if superuser:
            cur.execute("SELECT setting FROM pg_file_settings WHERE name = 'dealrescue.cluster_id' "
                        "AND applied AND error IS NULL")
            row = cur.fetchone()
            durable = row[0] if row else None
    return {"session_user": session, "current_user": current, "superuser": superuser, "durable_cluster_id": durable}


def verify(conn, dbname):
    identity = db_guard.fetch_identity(conn)
    problems = maintenance_problems(identity, authority_of(conn), dbname)
    conn.rollback()  # identity reads leave no open transaction behind
    if problems:
        raise DatabaseTargetError("maintenance target verification failed for %s: %s" % (dbname, "; ".join(problems)))
    return identity


def connect_verified(dbname, allow_postgres=False):
    check_target_name(dbname, allow_postgres=allow_postgres)
    conn = connect(dbname)
    try:
        verify(conn, dbname)
    except Exception:
        conn.close()
        raise
    return conn


# --- non-target snapshot -----------------------------------------------------
SHARED_SNAPSHOT_SQL = {
    "databases": "SELECT datname, pg_get_userbyid(datdba), coalesce(datacl::text, ''), datallowconn "
                 "FROM pg_database WHERE datname <> %(target)s ORDER BY 1",
    "db_settings": "SELECT d.datname, coalesce(r.rolname, ''), s.setconfig::text FROM pg_db_role_setting s "
                   "LEFT JOIN pg_database d ON d.oid = s.setdatabase LEFT JOIN pg_roles r ON r.oid = s.setrole "
                   "WHERE coalesce(d.datname, '') <> %(target)s ORDER BY 1, 2",
    "tablespaces": "SELECT spcname, pg_get_userbyid(spcowner), coalesce(spcacl::text, '') FROM pg_tablespace ORDER BY 1",
    "roles": "SELECT rolname, rolsuper, rolinherit, rolcreaterole, rolcreatedb, rolcanlogin, rolreplication, "
             "rolbypassrls FROM pg_roles ORDER BY 1",
    "memberships": "SELECT r.rolname, m.rolname, am.admin_option, am.inherit_option, am.set_option "
                   "FROM pg_auth_members am JOIN pg_roles r ON r.oid = am.member JOIN pg_roles m ON m.oid = am.roleid "
                   "ORDER BY 1, 2",
    "parameter_acl": "SELECT parname, coalesce(paracl::text, '') FROM pg_parameter_acl ORDER BY 1",
}

DB_SNAPSHOT_SQL = {
    "relations": "SELECT n.nspname, c.relname, c.relkind, pg_get_userbyid(c.relowner), coalesce(c.relacl::text, '') "
                 "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                 "WHERE n.nspname NOT IN ('pg_catalog', 'information_schema', 'pg_toast') ORDER BY 1, 2",
    "functions": "SELECT p.oid::regprocedure::text, pg_get_userbyid(p.proowner), coalesce(p.proacl::text, '') "
                 "FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace WHERE n.nspname = 'public' ORDER BY 1",
    "schemas": "SELECT nspname, pg_get_userbyid(nspowner), coalesce(nspacl::text, '') FROM pg_namespace "
               "WHERE nspname NOT LIKE 'pg_%%' AND nspname <> 'information_schema' ORDER BY 1",
    "default_acl": "SELECT pg_get_userbyid(defaclrole), defaclobjtype, defaclacl::text FROM pg_default_acl ORDER BY 1, 2",
    "triggers": "SELECT tgrelid::regclass::text, tgname, tgenabled FROM pg_trigger WHERE NOT tgisinternal ORDER BY 1, 2",
}


def _rows(conn, query, params=None):
    with conn.cursor() as cur:
        cur.execute(query, params or {})
        return [list(r) for r in cur.fetchall()]


def shared_snapshot(conn, target):
    return {k: _rows(conn, q, {"target": target}) for k, q in SHARED_SNAPSHOT_SQL.items()}


def _db_env(dbname):
    for name, dbs in ENV_TARGETS.items():
        if dbname in dbs:
            return name
    return None


def database_snapshot(dbname):
    """Read-only snapshot of one other project database (identity-checked)."""
    db_env = _db_env(dbname)
    if db_env is None:
        raise MaintenanceError("unknown project database %r present; refusing to continue" % dbname)
    conn = connect(dbname)
    try:
        identity = db_guard.fetch_identity(conn)
        expected = dict(settings.DEALRESCUE_EXPECTED, env=db_env, role=maintenance_user(), db_name=dbname)
        problems = db_guard.evaluate_identity(identity, expected)
        if problems:
            raise DatabaseTargetError("snapshot target %s failed identity: %s" % (dbname, "; ".join(problems)))
        conn.execute("SET TRANSACTION READ ONLY")
        return {k: _rows(conn, q) for k, q in DB_SNAPSHOT_SQL.items()}
    finally:
        conn.rollback()
        conn.close()


def project_databases(conn):
    return [r[0] for r in _rows(conn, "SELECT datname FROM pg_database WHERE datname LIKE 'dealrescue%%' ORDER BY 1")]


def full_snapshot(target):
    """Everything outside ``target``: shared catalogs plus every other project
    database's object ownership, ACLs and triggers."""
    with connect_verified("postgres", allow_postgres=True) as conn:
        snap = {"shared": shared_snapshot(conn, target)}
        others = [d for d in project_databases(conn) if d != target]
    snap["databases"] = {d: database_snapshot(d) for d in others}
    return snap


def digest(snapshot):
    return hashlib.sha256(json.dumps(snapshot, sort_keys=True, default=str).encode()).hexdigest()


def diff(before, after):
    out = []
    for key in sorted(set(before) | set(after)):
        if before.get(key) != after.get(key):
            out.append(key)
    return out


# --- scoped ownership transfer ---------------------------------------------
OWNED_OBJECTS_SQL = """
SELECT d.classid::regclass::text, d.objid
  FROM pg_shdepend d
 WHERE d.deptype = 'o' AND d.refobjid = %(from)s::regrole
   AND d.classid <> 'pg_default_acl'::regclass  -- keyed by role, not owned objects
   AND (d.dbid = (SELECT oid FROM pg_database WHERE datname = current_database())
        OR (d.dbid = 0 AND d.classid = 'pg_database'::regclass
            AND d.objid = (SELECT oid FROM pg_database WHERE datname = current_database())))
"""


def _transfer_statements(conn, from_role, to_role):
    stmts = []
    for classname, objid in _rows(conn, OWNED_OBJECTS_SQL, {"from": from_role}):
        if classname == "pg_class":
            relkind, ident, dependent = _rows(conn, """
                SELECT c.relkind, quote_ident(n.nspname) || '.' || quote_ident(c.relname),
                       EXISTS (SELECT 1 FROM pg_depend dp WHERE dp.classid = 'pg_class'::regclass AND dp.objid = c.oid
                                 AND dp.refclassid = 'pg_class'::regclass AND dp.deptype IN ('a', 'i'))
                  FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace WHERE c.oid = %(oid)s""",
                {"oid": objid})[0]
            if relkind in ("r", "p", "f"):
                stmts.append("ALTER TABLE %s OWNER TO %s" % (ident, '"%s"' % to_role))
            elif relkind == "v":
                stmts.append("ALTER VIEW %s OWNER TO %s" % (ident, '"%s"' % to_role))
            elif relkind == "m":
                stmts.append("ALTER MATERIALIZED VIEW %s OWNER TO %s" % (ident, '"%s"' % to_role))
            elif relkind == "S" and not dependent:
                stmts.append("ALTER SEQUENCE %s OWNER TO %s" % (ident, '"%s"' % to_role))
            elif relkind in ("S", "i", "I", "t", "c"):
                continue  # owned sequences, indexes, toast and row types follow their table
            else:
                raise MaintenanceError("unexpected relation kind %r owned by %s" % (relkind, from_role))
        elif classname == "pg_proc":
            sig = _rows(conn, "SELECT %(oid)s::regprocedure::text", {"oid": objid})[0][0]
            stmts.append("ALTER ROUTINE %s OWNER TO %s" % (sig, '"%s"' % to_role))
        elif classname == "pg_type":
            # Row and array types of tables follow the table; standalone types are not used.
            kind = _rows(conn, "SELECT typtype, typrelid <> 0 OR typelem <> 0 FROM pg_type WHERE oid = %(oid)s",
                         {"oid": objid})[0]
            if not kind[1]:
                raise MaintenanceError("unexpected standalone type owned by %s" % from_role)
        elif classname == "pg_namespace":
            name = _rows(conn, "SELECT quote_ident(nspname) FROM pg_namespace WHERE oid = %(oid)s", {"oid": objid})[0][0]
            stmts.append("ALTER SCHEMA %s OWNER TO %s" % (name, '"%s"' % to_role))
        elif classname == "pg_database":
            stmts.append(sql.SQL("ALTER DATABASE {} OWNER TO {}").format(
                sql.Identifier(_rows(conn, "SELECT current_database()")[0][0]), sql.Identifier(to_role)))
        else:
            raise MaintenanceError("refusing: %s owns an object of unsupported kind %s" % (from_role, classname))
    return stmts


def _rollback_layout_problems(conn, runtime):
    """After owner -> runtime the database is back in the pre-separation
    layout: the runtime role owns everything and can connect."""
    owners = {r[0] for r in _rows(conn, "SELECT pg_get_userbyid(c.relowner) FROM pg_class c JOIN pg_namespace n "
                                        "ON n.oid = c.relnamespace WHERE n.nspname = 'public' "
                                        "AND c.relkind IN ('r','S','v','m')")}
    db_owner, can_connect = _rows(conn, "SELECT pg_get_userbyid(datdba), has_database_privilege(%(r)s, "
                                        "current_database(), 'CONNECT') FROM pg_database "
                                        "WHERE datname = current_database()", {"r": runtime})[0]
    problems = []
    if owners - {runtime} or db_owner != runtime:
        problems.append("owners after rollback %s / database %s, expected %s" % (sorted(owners), db_owner, runtime))
    if not can_connect:
        problems.append("runtime cannot connect after rollback")
    return problems


def runtime_probe(dbname):
    """Fresh connection as the runtime role (its own credentials, TCP
    loopback like the application): identity guard, DML and sequence read in
    a rolled-back transaction, and privileged operations that must be denied.
    Nothing is committed; no sequence is advanced."""
    runtime, owner = roles()
    db = settings.DATABASES["default"]
    creds = settings.DEALRESCUE_RUNTIME_DB
    result = {}
    with psycopg.connect(host=db["HOST"], port=db["PORT"], user=creds["USER"], password=creds["PASSWORD"],
                         dbname=dbname, connect_timeout=5) as conn:
        identity = db_guard.fetch_identity(conn)
        conn.rollback()
        problems = db_guard.evaluate_identity(identity, dict(settings.DEALRESCUE_EXPECTED, role=runtime,
                                                             db_name=dbname, allow_maintenance_db=False))
        if problems or identity["database"] != dbname:
            raise DatabaseTargetError("runtime probe target %s failed identity: %s" % (dbname, "; ".join(problems)))
        try:
            with conn.transaction(force_rollback=True):
                conn.execute("INSERT INTO django_content_type (id, app_label, model) "
                             "VALUES (2000000001, 'maintenance_probe', 'probe')")
                conn.execute("UPDATE django_content_type SET model = 'probe2' WHERE id = 2000000001")
                conn.execute("DELETE FROM django_content_type WHERE id = 2000000001")
                conn.execute("SELECT last_value FROM django_content_type_id_seq").fetchone()
            result["dml_and_sequence"] = "ok"
        except psycopg.Error as exc:
            result["dml_and_sequence"] = type(exc).__name__
        for name, stmt in (("truncate", "TRUNCATE recovery_product CASCADE"),
                           ("disable_trigger", "ALTER TABLE recovery_product DISABLE TRIGGER ALL"),
                           ("create_table", "CREATE TABLE public.maintenance_probe (id int)"),
                           ("set_role_owner", "SET ROLE %s" % quote_ident(owner))):
            try:
                with conn.transaction(force_rollback=True):
                    conn.execute(stmt)
                result[name] = "ALLOWED"
            except psycopg.errors.InsufficientPrivilege:
                result[name] = "denied"
            except psycopg.Error as exc:
                result[name] = "error:%s" % type(exc).__name__
    result["ok"] = result["dml_and_sequence"] == "ok" and all(
        result[k] == "denied" for k in ("truncate", "disable_trigger", "create_table", "set_role_owner"))
    return result


def transfer_ownership(dbname, from_role, to_role):
    """Scoped ownership transfer inside ``dbname`` (and of ``dbname`` itself).

    Moving to the owner role also restores the runtime privilege contract in
    the same transaction (ALTER ... OWNER rewrites the ACL entries that name
    the old owner, so the runtime grants would otherwise be lost after a
    rollback/re-apply cycle) and verifies it from the catalog before COMMIT.
    After COMMIT a fresh runtime connection must work and stay restricted.
    Raises before COMMIT if anything outside the target moved."""
    runtime, owner = roles()
    if {from_role, to_role} != {runtime, owner}:
        raise MaintenanceError("transfer must be between %s and %s" % (runtime, owner))
    if to_role == runtime and not (env() == "test" and dbname == DISPOSABLE_TEST_DB_NAME):
        # M1-G1: ownership of permanent databases is one-way. They stay owned
        # by the owner role; rollback exists only to exercise the privilege
        # transition on the disposable database.
        raise DatabaseTargetError(
            "rollback refused: %s is a permanent database and stays owned by %s; owner -> runtime is "
            "allowed only for %s with DEALRESCUE_ENV=test" % (dbname, owner, DISPOSABLE_TEST_DB_NAME))
    before = full_snapshot(dbname)
    conn = connect_verified(dbname)
    try:
        shared_before = shared_snapshot(conn, dbname)
        stmts = _transfer_statements(conn, from_role, to_role)
        for stmt in stmts:
            conn.execute(stmt)
        if to_role == owner:
            grants = runtime_grant_statements(quote_ident(dbname), quote_ident(owner), quote_ident(runtime))
            for stmt in grants:
                conn.execute(stmt)
        else:
            grants = []
            conn.execute(sql.SQL("REVOKE ALL ON DATABASE {} FROM PUBLIC").format(sql.Identifier(dbname)))
        remaining = _rows(conn, OWNED_OBJECTS_SQL, {"from": from_role})
        if remaining:
            raise MaintenanceError("objects still owned by %s after transfer: %d" % (from_role, len(remaining)))
        with conn.cursor() as cur:
            problems = (privilege_problems(privilege_report(cur, runtime, owner), runtime, owner)
                        if to_role == owner else _rollback_layout_problems(conn, runtime))
        if problems:
            raise MaintenanceError("privilege contract not met before commit; rolled back: %s"
                                   % "; ".join(problems[:10]))
        changed = diff(shared_before, shared_snapshot(conn, dbname))
        if changed:
            raise MaintenanceError("non-target shared state changed (%s); rolled back" % ", ".join(changed))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    after = full_snapshot(dbname)
    changed = diff(before["shared"], after["shared"]) + [
        "db:%s" % d for d in sorted(set(before["databases"]) | set(after["databases"]))
        if before["databases"].get(d) != after["databases"].get(d)]
    if changed:
        raise MaintenanceError("non-target state differs after commit: %s" % ", ".join(changed))
    report = {"database": dbname, "from": from_role, "to": to_role, "statements": len(stmts),
              "grant_statements": len(grants), "privileges_verified_before_commit": True,
              "non_target_digest": digest(after), "non_target_unchanged": True}
    if to_role == owner:
        probe = runtime_probe(dbname)
        report["runtime_probe"] = probe
        if not probe["ok"]:
            raise MaintenanceError("committed, but the fresh runtime connection check failed: %s" % probe)
    return report


def ownership_report(dbname):
    conn = connect_verified(dbname)
    try:
        return {
            "database_owner": _rows(conn, "SELECT pg_get_userbyid(datdba) FROM pg_database "
                                          "WHERE datname = current_database()")[0][0],
            "object_owners": sorted({r[0] for r in _rows(
                conn, "SELECT pg_get_userbyid(c.relowner) FROM pg_class c JOIN pg_namespace n "
                      "ON n.oid = c.relnamespace WHERE n.nspname = 'public' AND c.relkind IN ('r','S','v','m')")}),
            "function_owners": sorted({r[0] for r in _rows(
                conn, "SELECT pg_get_userbyid(p.proowner) FROM pg_proc p JOIN pg_namespace n "
                      "ON n.oid = p.pronamespace WHERE n.nspname = 'public'")}),
        }
    finally:
        conn.rollback()
        conn.close()


# --- disposable database lifecycle -------------------------------------------
def _require_test_env():
    if env() != "test":
        raise DatabaseTargetError("the disposable database is managed only with DEALRESCUE_ENV=test")


DATABASE_STATE_SQL = """
SELECT d.oid, pg_get_userbyid(d.datdba), d.datallowconn, d.datistemplate,
       (SELECT substr(cfg, length('dealrescue.purpose=') + 1)
          FROM pg_db_role_setting s, unnest(s.setconfig) AS cfg
         WHERE s.setdatabase = d.oid AND s.setrole = 0 AND cfg LIKE 'dealrescue.purpose=%%'),
       (SELECT count(*) FROM pg_db_role_setting s WHERE s.setdatabase = d.oid AND s.setrole <> 0),
       (SELECT count(*) FROM pg_stat_activity a WHERE a.datid = d.oid AND a.pid <> pg_backend_pid())
  FROM pg_database d WHERE d.datname = %(n)s
"""
STATE_KEYS = ("oid", "owner", "allow_connections", "is_template", "purpose", "role_settings", "other_sessions")


def database_state(conn, dbname):
    """Durable identity of one database, read from the shared catalogs on
    the verified maintenance connection (None if it does not exist)."""
    rows = _rows(conn, DATABASE_STATE_SQL, {"n": dbname})
    if len(rows) > 1:
        raise MaintenanceError("ambiguous database name %r" % dbname)
    return dict(zip(STATE_KEYS, rows[0])) if rows else None


def disposable_problems(state, expected_oid=None):
    runtime, owner = roles()
    problems = []
    if state is None:
        return ["%s does not exist" % DISPOSABLE_TEST_DB_NAME]
    if expected_oid is not None and state["oid"] != expected_oid:
        problems.append("database oid changed (%s -> %s)" % (expected_oid, state["oid"]))
    if state["owner"] not in (owner, runtime):
        problems.append("owner %r is not %s or %s" % (state["owner"], owner, runtime))
    if state["purpose"] != "test":
        problems.append("durable purpose marker %r is not 'test'" % (state["purpose"],))
    if state["role_settings"]:
        problems.append("role-specific settings exist for this database")
    if state["is_template"]:
        problems.append("database is marked as a template")
    if state["other_sessions"]:
        problems.append("%d other session(s) are connected; nothing is terminated" % state["other_sessions"])
    return problems


def template_problems(conn, template):
    """A clone source must be this environment's verified test database,
    idle, with its durable marker, owned by the owner role."""
    if env() != "test" or template != "dealrescue_test":
        return ["template %r not allowed (only dealrescue_test in env test)" % template]
    state = database_state(conn, template)
    if state is None:
        return ["template %r does not exist" % template]
    problems = []
    if state["owner"] != roles()[1]:
        problems.append("template owner %r is not %s" % (state["owner"], roles()[1]))
    if state["purpose"] != "test" or state["role_settings"]:
        problems.append("template durable purpose %r / role settings %d" % (state["purpose"], state["role_settings"]))
    if state["other_sessions"]:
        problems.append("template has %d other session(s)" % state["other_sessions"])
    return problems


def create_disposable(template=None, owner_role=None):
    _require_test_env()
    owner_role = owner_role or roles()[1]
    if owner_role not in roles():
        raise MaintenanceError("owner must be %s or %s" % roles())
    if template:
        # Full identity contract on the template's own connection (closed
        # again before cloning: CREATE DATABASE needs it idle).
        connect_verified(template).close()
    with connect_verified("postgres", allow_postgres=True) as conn:
        conn.autocommit = True
        if database_state(conn, DISPOSABLE_TEST_DB_NAME) is not None:
            raise MaintenanceError("%s already exists; drop it first" % DISPOSABLE_TEST_DB_NAME)
        stmt = sql.SQL("CREATE DATABASE {} OWNER {}").format(sql.Identifier(DISPOSABLE_TEST_DB_NAME),
                                                            sql.Identifier(owner_role))
        if template:
            # Our own verification session may take a moment to disappear
            # from pg_stat_activity after close(); wait for it, bounded.
            deadline = time.monotonic() + 3
            problems = template_problems(conn, template)
            while problems and time.monotonic() < deadline and all("session" in p for p in problems):
                time.sleep(0.1)
                problems = template_problems(conn, template)
            if problems:
                raise DatabaseTargetError("template refused: %s" % "; ".join(problems))
            # PostgreSQL itself refuses the clone if a session appears
            # between this check and CREATE DATABASE.
            stmt = stmt + sql.SQL(" TEMPLATE {}").format(sql.Identifier(template))
        try:
            conn.execute(stmt)
        except psycopg.errors.ObjectInUse as exc:
            raise MaintenanceError("template became busy; nothing created: %s" % str(exc).splitlines()[0])
        conn.execute(sql.SQL("ALTER DATABASE {} SET dealrescue.purpose = 'test'").format(
            sql.Identifier(DISPOSABLE_TEST_DB_NAME)))
        # Database-level contract (pg_dump without --create does not carry
        # database ACLs, owner or settings, so a restore relies on this).
        conn.execute(sql.SQL("REVOKE ALL ON DATABASE {} FROM PUBLIC").format(sql.Identifier(DISPOSABLE_TEST_DB_NAME)))
        conn.execute(sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(
            sql.Identifier(DISPOSABLE_TEST_DB_NAME), sql.Identifier(roles()[0])))


def drop_disposable():
    """Drop the disposable database only after validating its durable
    identity (purpose, owner, not a template, no role overrides) on the
    verified maintenance connection. New connections are blocked first, the
    identity is re-read (same oid, no other session) immediately before
    DROP DATABASE, and no session is ever terminated (no FORCE)."""
    _require_test_env()
    ident = sql.Identifier(DISPOSABLE_TEST_DB_NAME)
    with connect_verified("postgres", allow_postgres=True) as conn:
        conn.autocommit = True
        state = database_state(conn, DISPOSABLE_TEST_DB_NAME)
        if state is None:
            return {"dropped": None, "reason": "%s does not exist" % DISPOSABLE_TEST_DB_NAME}
        problems = disposable_problems(state)
        if problems:
            raise DatabaseTargetError("drop refused: %s" % "; ".join(problems))
        conn.execute(sql.SQL("ALTER DATABASE {} ALLOW_CONNECTIONS false").format(ident))
        try:
            final = database_state(conn, DISPOSABLE_TEST_DB_NAME)
            problems = disposable_problems(final, expected_oid=state["oid"])
            if problems:
                raise DatabaseTargetError("drop refused at final check: %s" % "; ".join(problems))
            conn.execute(sql.SQL("DROP DATABASE {}").format(ident))
        except Exception:
            if database_state(conn, DISPOSABLE_TEST_DB_NAME) is not None:
                conn.execute(sql.SQL("ALTER DATABASE {} ALLOW_CONNECTIONS {}").format(
                    ident, sql.SQL("true" if state["allow_connections"] else "false")))
            raise
    return {"dropped": DISPOSABLE_TEST_DB_NAME, "oid": state["oid"], "owner": state["owner"]}


# --- backup and restore ------------------------------------------------------
# Procedure (env test only):
#   backup dealrescue_test        pg_dump -Fc + manifest (sha256, source, digest
#                                 computed in the dump's own snapshot)
#   restore-disposable <dump>     trusted dump only; creates a fresh, empty,
#                                 connection-blocked dealrescue_test_run and
#                                 restores in ONE transaction on ONE verified
#                                 session, as the owner role (SET ROLE), then
#                                 verifies privileges before COMMIT and the
#                                 digest, a fresh runtime connection and the
#                                 non-target snapshot after
#   drop-disposable
RESTORE_SOURCES = ("dealrescue_test", DISPOSABLE_TEST_DB_NAME)


def backup_dir():
    path = Path(settings.BASE_DIR) / ".local" / "backups"
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    os.chmod(path, 0o700)
    return path


def _sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def manifest_path(dump):
    return Path(dump).with_name(Path(dump).name + ".manifest.json")


def backup(dbname, label=None):
    """pg_dump -Fc of a verified target through the absolute socket path.
    The digest stored in the manifest is computed inside the snapshot that
    pg_dump uses (exported from the verified connection), so it describes
    exactly the dumped state."""
    from datetime import datetime, timezone

    from psycopg import IsolationLevel

    if label and not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", label):
        raise MaintenanceError("label must be 1-40 characters of [A-Za-z0-9_-]")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out = backup_dir() / ("%s-%s%s.dump" % (dbname, stamp, ("-" + label) if label else ""))
    conn = connect_verified(dbname)
    old = os.umask(0o077)
    try:
        conn.isolation_level = IsolationLevel.REPEATABLE_READ
        conn.read_only = True
        snapshot = _rows(conn, "SELECT pg_export_snapshot()")[0][0]
        body = _digest_body(conn)
        source_oid = _rows(conn, "SELECT oid FROM pg_database WHERE datname = current_database()")[0][0]
        subprocess.run([str(PG_BIN / "pg_dump"), "-h", str(socket_dir()), "-p", str(port()), "-U", maintenance_user(),
                        "-w", "-Fc", "--snapshot", snapshot, "-d", dbname, "-f", str(out)], check=True, env=child_env())
        version = subprocess.run([str(PG_BIN / "pg_dump"), "--version"], check=True, capture_output=True, text=True,
                                 env=child_env()).stdout.strip()
        manifest = {"dump": out.name, "sha256": _sha256(out), "bytes": out.stat().st_size, "format": "custom",
                    "source_db": dbname, "source_oid": source_oid, "env": env(), "created_utc": stamp,
                    "pg_dump": version, "identity_verified": True, "digest": _summarise(body)}
        manifest_path(out).write_text(json.dumps(manifest, indent=2, sort_keys=True, default=str))
    finally:
        os.umask(old)
        conn.rollback()
        conn.close()
    return out


def _private_regular_file(path):
    st = os.lstat(path)
    import stat

    if not stat.S_ISREG(st.st_mode):
        return "not a regular file (symlinks are refused)"
    if st.st_uid != os.getuid():
        return "not owned by the invoking user"
    if st.st_mode & 0o077:
        return "readable or writable by others (mode %o)" % (st.st_mode & 0o777)
    return None


def trusted_backup(dump_path):
    """Return the manifest of a project backup this tool wrote, or raise.
    Requirements: inside .local/backups (no symlink), private regular file,
    a private manifest next to it whose sha256 and size match, written for
    the test environment from a test-environment source database."""
    _require_test_env()
    directory = backup_dir().resolve()
    given = Path(dump_path)
    if not given.is_absolute():
        given = Path(settings.BASE_DIR) / given
    if given.parent.resolve() != directory or given.name in ("", ".", ".."):
        raise MaintenanceError("backup must be a file directly inside %s" % directory)
    path = directory / given.name
    for p in (path, manifest_path(path)):
        if not os.path.lexists(p):
            raise MaintenanceError("untrusted backup: %s is missing" % p.name)
        problem = _private_regular_file(p)
        if problem:
            raise MaintenanceError("untrusted backup: %s %s" % (p.name, problem))
    try:
        manifest = json.loads(manifest_path(path).read_text())
    except ValueError:
        raise MaintenanceError("untrusted backup: manifest is not valid JSON")
    problems = []
    if manifest.get("dump") != path.name:
        problems.append("manifest names a different dump")
    if manifest.get("format") != "custom" or not isinstance(manifest.get("digest"), dict):
        problems.append("manifest lacks format or digest")
    if manifest.get("env") != "test" or manifest.get("source_db") not in RESTORE_SOURCES:
        problems.append("source %r/%r is not a test-environment database"
                        % (manifest.get("env"), manifest.get("source_db")))
    if manifest.get("bytes") != path.stat().st_size or manifest.get("sha256") != _sha256(path):
        problems.append("checksum or size does not match the manifest")
    if problems:
        raise MaintenanceError("untrusted backup: %s" % "; ".join(problems))
    return path, manifest


ALLOWED_META = re.compile(r"^\\(\.|restrict [A-Za-z0-9]+|unrestrict [A-Za-z0-9]+)\s*$")
FORBIDDEN_SQL = [
    re.compile(r"\b(CREATE|ALTER|DROP)\s+(DATABASE|ROLE|USER|GROUP|TABLESPACE)\b", re.I),
    re.compile(r"\b(REASSIGN|DROP)\s+OWNED\b", re.I),
    re.compile(r"\bALTER\s+SYSTEM\b", re.I),
    re.compile(r"\b(SET|RESET)\s+(LOCAL\s+|SESSION\s+)?(ROLE|SESSION\s+AUTHORIZATION)\b", re.I),
    re.compile(r"\bset_config\s*\(\s*'(role|session_authorization)'", re.I),
    re.compile(r"\bCOPY\b.*\b(PROGRAM|TO\s+'|FROM\s+')", re.I),
    re.compile(r"\bCOPY\b.*\bTO\s+(STDOUT|PROGRAM)\b", re.I),
    re.compile(r"\bdblink\b|\bpg_terminate_backend\b|\bpg_cancel_backend\b|\blo_import\b|\blo_export\b"
               r"|\bpg_read_(binary_)?file\b|\bpg_ls_dir\b", re.I),
    re.compile(r"\bCREATE\s+(EXTENSION|SERVER|FOREIGN|PUBLICATION|SUBSCRIPTION|EVENT\s+TRIGGER|"
               r"USER\s+MAPPING|LANGUAGE)\b", re.I),
    re.compile(r"^\s*LOAD\b", re.I),
    re.compile(r"\bSECURITY\s+DEFINER\b", re.I),
]
OWNER_TO = re.compile(r"\bOWNER\s+TO\s+\"?([A-Za-z0-9_]+)\"?", re.I)
FOR_ROLE = re.compile(r"\bFOR\s+(?:ROLE|USER)\s+\"?([A-Za-z0-9_]+)\"?", re.I)
GRANT_TO = re.compile(r"^\s*(?P<verb>GRANT|REVOKE)\b(?P<body>.*)\b(TO|FROM)\s+(?P<who>[^;]+);\s*$", re.I)
COPY_FROM_STDIN = re.compile(r"^COPY\s.*\bFROM\s+stdin;\s*$")


def parse_restore_script(text, allowed_roles):
    """Validate a pg_restore plain script and split it into executable
    chunks: ("sql", text) runs as one multi-statement simple query,
    ("copy", statement, data) streams one COPY block. psql meta-commands are
    never executed (only \\restrict/\\unrestrict are tolerated and skipped).
    Rejected: database/role/tablespace DDL, role or session-authorization
    switching (SET/RESET/set_config), extensions, foreign servers,
    SECURITY DEFINER, file/program access, ownership or default privileges
    for roles outside this environment, role membership grants, and any
    GRANT to PUBLIC or to a role outside this environment."""
    problems, chunks, buf = [], [], []
    copy_stmt, copy_data = None, []
    for n, line in enumerate(text.splitlines(), 1):
        if copy_stmt is not None:
            if line == "\\.":
                chunks.append(("copy", copy_stmt, "".join(copy_data)))
                copy_stmt, copy_data = None, []
            else:
                copy_data.append(line + "\n")
            continue
        if line.startswith("\\"):
            if not ALLOWED_META.match(line):
                problems.append("line %d: psql meta-command %r" % (n, line[:40]))
            continue
        if COPY_FROM_STDIN.match(line):
            if buf:
                chunks.append(("sql", "\n".join(buf)))
                buf = []
            copy_stmt, copy_data = line.rstrip().rstrip(";"), []
            continue
        for pattern in FORBIDDEN_SQL:
            if pattern.search(line):
                problems.append("line %d: forbidden statement %r" % (n, line[:60]))
        for role in OWNER_TO.findall(line):
            if role not in allowed_roles:
                problems.append("line %d: ownership to %r" % (n, role))
        for role in FOR_ROLE.findall(line):
            if role not in allowed_roles:
                problems.append("line %d: default privileges for %r" % (n, role))
        if re.match(r"^\s*(GRANT|REVOKE)\b", line, re.I) or re.search(r"\bIN\s+SCHEMA\b.*\b(GRANT|REVOKE)\b", line, re.I):
            m = GRANT_TO.match(line) or re.match(r"^.*\b(?P<verb>GRANT|REVOKE)\b(?P<body>.*)\b(TO|FROM)\s+"
                                                 r"(?P<who>[^;]+);\s*$", line, re.I)
            if not m:
                problems.append("line %d: grant/revoke not on one line" % n)
            else:
                if " ON " not in (" %s " % m.group("body").upper()):
                    problems.append("line %d: role membership grant" % n)
                for who in re.split(r"\s*,\s*", m.group("who")):
                    who = who.strip().strip('"')
                    if who.upper() == "PUBLIC":
                        if m.group("verb").upper() == "GRANT":
                            problems.append("line %d: grant to PUBLIC" % n)
                    elif who not in allowed_roles:
                        problems.append("line %d: grant to %r" % (n, who))
        buf.append(line)
    if copy_stmt is not None:
        problems.append("unterminated COPY block")
    if buf:
        chunks.append(("sql", "\n".join(buf)))
    for number, chunk in enumerate(c for c in chunks if c[0] == "sql"):
        for label in statement_problems(chunk[1]):
            problems.append("SQL chunk %d: forbidden %s" % (number + 1, label))
    return problems, chunks


_BLOCK_COMMENT = re.compile(r"/\*[^*]*\*+(?:[^/*][^*]*\*+)*/")
_LINE_COMMENT = re.compile(r"--[^\n]*")
# Checked on each SQL chunk with comments removed and whitespace collapsed,
# so a statement split across lines or around comments is still seen.
STATEMENT_FORBIDDEN = [
    (re.compile(r"\b(SET|RESET)\s+(LOCAL\s+|SESSION\s+)?(ROLE|SESSION\s+AUTHORIZATION)\b", re.I),
     "role or session-authorization switching"),
    (re.compile(r"\bRESET\s+ALL\b", re.I), "RESET ALL"),
    (re.compile(r"\bset_config\s*\(\s*'(role|session_authorization)'", re.I), "set_config of role"),
    (re.compile(r"(^|;)\s*DO\s*(\$|'|LANGUAGE\b)", re.I), "DO block (dynamic SQL)"),
    (re.compile(r"\bALTER\s+SYSTEM\b", re.I), "ALTER SYSTEM"),
]


def statement_problems(chunk_text):
    """Defense in depth only: the restoring session has no superuser
    authority to regain (it is authenticated as the owner role)."""
    text = chunk_text
    while True:
        stripped = _BLOCK_COMMENT.sub(" ", text)
        if stripped == text:
            break
        text = stripped
    text = re.sub(r"\s+", " ", _LINE_COMMENT.sub(" ", text))
    return sorted({label for pattern, label in STATEMENT_FORBIDDEN if pattern.search(text)})


def validate_restore_script(text, allowed_roles):
    return parse_restore_script(text, allowed_roles)[0]


INVENTORY_SQL = """
SELECT (SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
         WHERE n.nspname NOT IN ('pg_catalog', 'information_schema', 'pg_toast')),
       (SELECT count(*) FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
         WHERE n.nspname NOT IN ('pg_catalog', 'information_schema')),
       (SELECT count(*) FROM pg_namespace WHERE nspname NOT LIKE 'pg\\_%%' AND nspname NOT IN ('public',
         'information_schema')),
       (SELECT count(*) FROM pg_extension WHERE extname <> 'plpgsql'),
       (SELECT count(*) FROM pg_type t JOIN pg_namespace n ON n.oid = t.typnamespace
         WHERE n.nspname = 'public'),
       (SELECT count(*) FROM pg_stat_activity WHERE datid = (SELECT oid FROM pg_database
         WHERE datname = current_database()) AND pid <> pg_backend_pid())
"""


def owner_credentials():
    """The test owner role's credentials, read in-process from
    .env.test.owner (private regular file). Never placed in os.environ."""
    _require_test_env()
    owner = roles()[1]
    path = Path(settings.BASE_DIR) / (".env.%s.owner" % env())
    if not os.path.lexists(path):
        raise MaintenanceError("%s is missing" % path.name)
    problem = _private_regular_file(path)
    if problem:
        raise MaintenanceError("%s %s" % (path.name, problem))
    values = {}
    for raw in path.read_text().splitlines():
        key, sep, value = raw.strip().partition("=")
        if sep and not key.startswith("#"):
            values[key.strip()] = value.strip()
    if values.get("DB_OWNER_USER") != owner or not values.get("DB_OWNER_PASSWORD"):
        raise MaintenanceError("%s must define DB_OWNER_USER=%s and DB_OWNER_PASSWORD" % (path.name, owner))
    return owner, values["DB_OWNER_PASSWORD"]


def connect_owner(dbname):
    """Loopback TCP (scram-sha-256) session authenticated directly as the
    environment's owner role (NOSUPERUSER). The unix socket uses peer
    authentication and is reserved for the superuser maintenance session."""
    owner, password = owner_credentials()
    db = settings.DATABASES["default"]
    return psycopg.connect(host=db["HOST"], port=port(), user=owner, password=password, dbname=dbname,
                           autocommit=False, connect_timeout=5)


def session_authority(conn):
    return tuple(_rows(conn, "SELECT session_user::text, current_user::text, r.rolsuper FROM pg_roles r "
                             "WHERE r.rolname = current_user")[0])


def _restore_owner_guard(conn, target):
    """Inside the restore transaction, on the restoring session itself: the
    exact target with its durable purpose, authenticated as the owner role
    without superuser authority, connections blocked, nobody else connected,
    nothing in it yet."""
    owner = roles()[1]
    identity = db_guard.fetch_identity(conn)
    problems = db_guard.evaluate_identity(identity, dict(settings.DEALRESCUE_EXPECTED, role=owner, db_name=target,
                                                         allow_maintenance_db=False))
    if identity.get("database") != target or identity.get("purpose") != "test":
        problems.append("target %r with durable purpose %r is not %s with purpose 'test'"
                        % (identity.get("database"), identity.get("purpose"), target))
    who = session_authority(conn)
    if who != (owner, owner, False):
        problems.append("restoring session is %r, expected (%s, %s, superuser False)" % (who, owner, owner))
    allow = _rows(conn, "SELECT datallowconn FROM pg_database WHERE datname = current_database()")[0][0]
    if allow:
        problems.append("new connections to the target are not blocked")
    relations, functions, schemas, extensions, types, others = _rows(conn, INVENTORY_SQL)[0]
    if relations or functions or schemas or extensions or types:
        problems.append("target is not empty (relations %d, functions %d, schemas %d, extensions %d, types %d)"
                        % (relations, functions, schemas, extensions, types))
    if others:
        problems.append("%d other session(s) connected to the target" % others)
    return problems


def _drop_failed_restore(oid):
    """Remove the disposable database this restore created (same oid), once
    its sessions are gone; never FORCE, never another database."""
    ident = sql.Identifier(DISPOSABLE_TEST_DB_NAME)
    with connect_verified("postgres", allow_postgres=True) as pg:
        pg.autocommit = True
        deadline = time.monotonic() + 5
        while True:
            state = database_state(pg, DISPOSABLE_TEST_DB_NAME)
            if state is None or state["oid"] != oid:
                return "not present"
            if not state["other_sessions"] or time.monotonic() > deadline:
                break
            time.sleep(0.1)
        pg.execute(sql.SQL("ALTER DATABASE {} ALLOW_CONNECTIONS false").format(ident))
        pg.execute(sql.SQL("DROP DATABASE {}").format(ident))
        return "dropped"


def restore_into_disposable(dump_path):
    """Full restore of a trusted test-environment backup into a fresh
    dealrescue_test_run (see the procedure above). Returns the verification
    report. Any failure after the target was created removes it again."""
    path, manifest = trusted_backup(dump_path)
    target = DISPOSABLE_TEST_DB_NAME
    runtime, owner = roles()
    owner_credentials()  # fail before creating anything if they are unusable
    ident = sql.Identifier(target)
    before = full_snapshot(target)
    with tempfile.TemporaryDirectory() as tmp:
        script = Path(tmp) / "restore.sql"
        subprocess.run([str(PG_BIN / "pg_restore"), "--no-comments", "-f", str(script), str(path)], check=True,
                       env=child_env())
        problems, chunks = parse_restore_script(script.read_text(), {runtime, owner})
    if problems:
        raise MaintenanceError("restore script rejected: %s" % "; ".join(problems[:10]))

    created_oid = None
    try:
        pg = connect_verified("postgres", allow_postgres=True)
        pg.autocommit = True
        try:
            if database_state(pg, target) is not None:
                raise MaintenanceError("%s already exists; a restore needs a fresh target (drop-disposable first)"
                                       % target)
            pg.execute(sql.SQL("CREATE DATABASE {} OWNER {} TEMPLATE template0").format(ident, sql.Identifier(owner)))
            created_oid = database_state(pg, target)["oid"]
            pg.execute(sql.SQL("ALTER DATABASE {} SET dealrescue.purpose = 'test'").format(ident))
            pg.execute(sql.SQL("REVOKE ALL ON DATABASE {} FROM PUBLIC").format(ident))
            owner_conn = connect_owner(target)
            try:
                # No new session can reach the target from here until the
                # restore is committed and verified; the guard below proves
                # that no other session got in before.
                pg.execute(sql.SQL("ALTER DATABASE {} ALLOW_CONNECTIONS false").format(ident))
                with owner_conn.transaction():
                    problems = _restore_owner_guard(owner_conn, target)
                    if problems:
                        raise DatabaseTargetError("restore target refused: %s" % "; ".join(problems))
                    with owner_conn.cursor() as cur:
                        for chunk in chunks:
                            if chunk[0] == "sql":
                                cur.execute(chunk[1])
                            else:
                                with cur.copy(chunk[1]) as copy:
                                    copy.write(chunk[2])
                    # dealrescue_test_owner is datdba and may grant CONNECT on its database.
                    owner_conn.execute(sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(
                        ident, sql.Identifier(runtime)))
                    who = session_authority(owner_conn)
                    if who != (owner, owner, False):
                        raise MaintenanceError("restoring session became %r; refusing to commit" % (who,))
                    with owner_conn.cursor() as cur:
                        report = privilege_report(cur, runtime, owner)
                    problems = privilege_problems(report, runtime, owner)
                    if problems:
                        raise MaintenanceError("restored privileges refused before commit: %s"
                                               % "; ".join(problems[:10]))
            finally:
                owner_conn.close()
            pg.execute(sql.SQL("ALTER DATABASE {} ALLOW_CONNECTIONS true").format(ident))
        finally:
            pg.close()

        probe = runtime_probe(target)
        restored = data_digest(target)
        expected = manifest["digest"]
        mismatched = sorted(k for k in set(expected["structure_parts"]) | set(restored["structure_parts"])
                            if expected["structure_parts"].get(k) != restored["structure_parts"].get(k))
        if expected["content_digest"] != restored["content_digest"]:
            mismatched.append("content")
        after = full_snapshot(target)
        non_target = diff(before["shared"], after["shared"]) + [
            "db:%s" % d for d in sorted(set(before["databases"]) | set(after["databases"]))
            if before["databases"].get(d) != after["databases"].get(d)]
        result = {
            "restored_into": target, "backup": path.name, "source_db": manifest["source_db"],
            "statement_chunks": sum(1 for c in chunks if c[0] == "sql"),
            "copy_blocks": sum(1 for c in chunks if c[0] == "copy"),
            "restoring_session": {"session_user": who[0], "current_user": who[1], "superuser": who[2]},
            "privileges_verified_before_commit": True, "runtime_probe": probe,
            "database_owner": restored["database_owner"], "purpose": restored["purpose"],
            "rows_total": restored["rows_total"], "digest_matches_backup": not mismatched,
            "digest_mismatches": mismatched, "non_target_unchanged": not non_target, "non_target_digest": digest(after),
        }
        if (mismatched or non_target or not probe["ok"] or restored["database_owner"] != owner
                or restored["purpose"] != "test"):
            raise MaintenanceError("restore verification failed: %s" % json.dumps(result, sort_keys=True, default=str))
        return result
    except Exception as exc:
        if created_oid is not None:
            try:
                outcome = _drop_failed_restore(created_oid)
            except Exception as drop_exc:  # noqa: BLE001 - report both
                outcome = "drop failed (%s)" % type(drop_exc).__name__
            raise MaintenanceError("%s [failed restore target: %s]" % (exc, outcome)) from exc
        raise


_ANY_ARRAY_RELOADED = re.compile(r"ANY \(ARRAY\[((?:\('(?:[^']|'')*'::character varying\)::text(?:, )?)+)\]\)")
_RELOADED_ELEMENT = re.compile(r"\('((?:[^']|'')*)'::character varying\)::text")


def canonical_constraintdef(text):
    """Undo the one deparse difference a dump/reload introduces in Django's
    choices CHECK constraints: PostgreSQL re-parses
        x::text = ANY ((ARRAY['a'::character varying, ...])::text[])
    into the equivalent
        x::text = ANY (ARRAY[('a'::character varying)::text, ...])
    Only that exact form is rewritten (back to the original spelling); every
    other definition is compared verbatim."""
    def back(match):
        literals = _RELOADED_ELEMENT.findall(match.group(1))
        return "ANY ((ARRAY[%s])::text[])" % ", ".join("'%s'::character varying" % lit for lit in literals)

    return _ANY_ARRAY_RELOADED.sub(back, text)


def _digest_body(conn):
    """Content and structure of the public schema, on an open connection
    (inside whatever snapshot the caller holds)."""
    tables = [r[0] for r in _rows(conn, "SELECT c.relname FROM pg_class c JOIN pg_namespace n "
                                        "ON n.oid = c.relnamespace WHERE n.nspname = 'public' "
                                        "AND c.relkind = 'r' ORDER BY 1")]
    content = {}
    for table in tables:
        count, md5 = _rows(conn, sql.SQL("SELECT count(*), md5(coalesce(string_agg(t::text, '|' ORDER BY "
                                         "t::text), '')) FROM {} AS t").format(sql.Identifier(table)))[0]
        content[table] = [count, md5]
    sorted_acl = "array_to_string(ARRAY(SELECT x::text FROM unnest({}) AS x ORDER BY 1), ',')"
    return {
        "content": content,
        "columns": _rows(conn, "SELECT c.relname, a.attname, format_type(a.atttypid, a.atttypmod), a.attnotnull, "
                               "coalesce(pg_get_expr(d.adbin, d.adrelid), ''), a.attidentity FROM pg_attribute a "
                               "JOIN pg_class c ON c.oid = a.attrelid JOIN pg_namespace n ON n.oid = c.relnamespace "
                               "LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum "
                               "WHERE n.nspname = 'public' AND c.relkind = 'r' AND a.attnum > 0 "
                               "AND NOT a.attisdropped ORDER BY 1, 2"),
        "constraints": [row[:4] + [canonical_constraintdef(row[4])] for row in _rows(
            conn, "SELECT conrelid::regclass::text, conname, contype, convalidated, pg_get_constraintdef(c.oid) "
                  "FROM pg_constraint c JOIN pg_namespace n ON n.oid = c.connamespace "
                  "WHERE n.nspname = 'public' ORDER BY 1, 2")],
        "indexes": _rows(conn, "SELECT tablename, indexname, indexdef FROM pg_indexes WHERE schemaname = 'public' "
                               "ORDER BY 1, 2"),
        "triggers": _rows(conn, "SELECT tgrelid::regclass::text, tgname, tgenabled, pg_get_triggerdef(oid) "
                                "FROM pg_trigger WHERE NOT tgisinternal ORDER BY 1, 2"),
        "functions": _rows(conn, "SELECT p.oid::regprocedure::text, md5(pg_get_functiondef(p.oid)), "
                                 "pg_get_userbyid(p.proowner), p.prosecdef, " + sorted_acl.format("p.proacl") +
                                 " FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace "
                                 "WHERE n.nspname = 'public' ORDER BY 1"),
        "sequences": _rows(conn, "SELECT sequencename, last_value, start_value, increment_by, min_value, max_value, "
                                 "cycle FROM pg_sequences WHERE schemaname = 'public' ORDER BY 1"),
        "object_owners": _rows(conn, "SELECT c.relname, c.relkind, pg_get_userbyid(c.relowner) FROM pg_class c "
                                     "JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = 'public' "
                                     "AND c.relkind IN ('r','S','v','m') ORDER BY 1"),
        # ACL entries compared as sorted sets: a restore may emit the same
        # grants in a different array order.
        "table_acls": _rows(conn, "SELECT c.relname, " + sorted_acl.format("c.relacl") + " FROM pg_class c "
                                  "JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = 'public' "
                                  "AND c.relkind IN ('r','S') ORDER BY 1"),
        "schema_acl": _rows(conn, "SELECT nspname, pg_get_userbyid(nspowner), " + sorted_acl.format("nspacl") +
                                  " FROM pg_namespace WHERE nspname = 'public'"),
        "default_acl": _rows(conn, "SELECT pg_get_userbyid(defaclrole), defaclobjtype::text, " +
                                   sorted_acl.format("defaclacl") + " FROM pg_default_acl ORDER BY 1, 2"),
        "migrations": _rows(conn, "SELECT app, name FROM django_migrations ORDER BY 1, 2"),
        "database": _rows(conn, "SELECT pg_get_userbyid(datdba), " + sorted_acl.format("datacl") + ", "
                                "(SELECT substr(cfg, length('dealrescue.purpose=') + 1) FROM pg_db_role_setting s, "
                                "unnest(s.setconfig) cfg WHERE s.setdatabase = d.oid AND s.setrole = 0 "
                                "AND cfg LIKE 'dealrescue.purpose=%%') FROM pg_database d "
                                "WHERE datname = current_database()"),
    }


def _summarise(body):
    content = body["content"]
    return {
        "tables": len(content), "rows_total": sum(v[0] for v in content.values()),
        "rows": {k: v[0] for k, v in content.items() if v[0]},
        "table_md5": {k: v[1] for k, v in content.items()},
        "constraints": len(body["constraints"]),
        "constraints_not_validated": sum(1 for c in body["constraints"] if not c[3]),
        "triggers": [t[1] for t in body["triggers"]], "triggers_disabled": [t[1] for t in body["triggers"] if t[2] == "D"],
        "sequences": {s[0]: s[1] for s in body["sequences"]},
        "object_owners": sorted({o[2] for o in body["object_owners"]}), "migrations": len(body["migrations"]),
        "database_owner": body["database"][0][0], "database_acl": body["database"][0][1],
        "purpose": body["database"][0][2],
        "content_digest": digest(content), "structure_digest": digest({k: v for k, v in body.items()
                                                                       if k not in ("content", "database")}),
        "structure_parts": {k: digest(v) for k, v in body.items() if k not in ("content", "database")},
    }


def data_digest(dbname):
    """Read-only content and structure digest of a verified target: per-table
    row count and content hash; column, constraint, index, trigger and
    function definitions; sequence state; object owners; table, sequence,
    schema, default and database ACLs; migrations; database owner and
    durable purpose marker."""
    conn = connect_verified(dbname)
    try:
        conn.execute("SET TRANSACTION READ ONLY")
        summary = _summarise(_digest_body(conn))
    finally:
        conn.rollback()
        conn.close()
    return dict(summary, database=dbname)

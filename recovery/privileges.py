"""The runtime privilege contract (migration 0010), in one place.

``runtime_grant_statements`` is the exact statement list migration 0010
executes (a test compares them). Maintenance re-executes it inside the
ownership transfer transaction whenever ownership moves to the owner role,
because ALTER ... OWNER rewrites every ACL entry that names the old owner:
after a rollback (owner -> runtime) the runtime grants merge into the new
owner's entry and a later re-apply (runtime -> owner) would leave the runtime
role without CONNECT or DML. Migration 0010 is not assumed to run again.

``privilege_problems`` is the read-only catalog check shared by
``manage.py check_db_privileges`` and maintenance (before COMMIT). It uses
only has_*_privilege/pg_has_role/ownership and works on any DB-API cursor.
"""


def runtime_grant_statements(qdb, owner, runtime):
    """Arguments are already-quoted identifiers."""
    return [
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
    ]


def quote_ident(name):
    return '"%s"' % name.replace('"', '""')


def _one(cur, query, params=None):
    cur.execute(query, params or {})
    return cur.fetchone()


def _all(cur, query, params=None):
    cur.execute(query, params or {})
    return cur.fetchall()


def privilege_report(cur, runtime, owner):
    """Catalog facts for the connected database (no restricted operation is
    attempted, so it is safe on permanent databases)."""
    db, current, db_owner = _one(cur, "SELECT current_database(), current_user, pg_get_userbyid(datdba) "
                                      "FROM pg_database WHERE datname = current_database()")
    p = {"r": runtime, "o": owner}
    tables = _all(cur, """
        SELECT c.relname, pg_get_userbyid(c.relowner),
               has_table_privilege(%(r)s, c.oid, 'SELECT'), has_table_privilege(%(r)s, c.oid, 'INSERT'),
               has_table_privilege(%(r)s, c.oid, 'UPDATE'), has_table_privilege(%(r)s, c.oid, 'DELETE'),
               has_table_privilege(%(r)s, c.oid, 'TRUNCATE'), has_table_privilege(%(r)s, c.oid, 'TRIGGER'),
               has_table_privilege(%(r)s, c.oid, 'REFERENCES')
          FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
         WHERE n.nspname = 'public' AND c.relkind = 'r' ORDER BY 1""", p)
    sequences = _all(cur, """
        SELECT c.relname, pg_get_userbyid(c.relowner), has_sequence_privilege(%(r)s, c.oid, 'USAGE'),
               has_sequence_privilege(%(r)s, c.oid, 'SELECT'), has_sequence_privilege(%(r)s, c.oid, 'UPDATE')
          FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
         WHERE n.nspname = 'public' AND c.relkind = 'S' ORDER BY 1""", p)
    fn_owners = sorted(r[0] for r in _all(cur, "SELECT DISTINCT pg_get_userbyid(p.proowner) FROM pg_proc p "
                                               "JOIN pg_namespace n ON n.oid = p.pronamespace "
                                               "WHERE n.nspname = 'public'"))
    db_connect, schema_usage, schema_create, db_create, db_temp, member, usage = _one(cur, """
        SELECT has_database_privilege(%(r)s, current_database(), 'CONNECT'),
               has_schema_privilege(%(r)s, 'public', 'USAGE'), has_schema_privilege(%(r)s, 'public', 'CREATE'),
               has_database_privilege(%(r)s, current_database(), 'CREATE'),
               has_database_privilege(%(r)s, current_database(), 'TEMP'),
               pg_has_role(%(r)s, %(o)s, 'MEMBER'), pg_has_role(%(r)s, %(o)s, 'USAGE')""", p)
    attrs = dict(zip(("super", "createdb", "createrole", "replication", "bypassrls"), _one(
        cur, "SELECT rolsuper, rolcreatedb, rolcreaterole, rolreplication, rolbypassrls FROM pg_roles "
             "WHERE rolname = %(r)s", p)))
    memberships = _one(cur, "SELECT string_agg(m.rolname, ',' ORDER BY m.rolname) FROM pg_auth_members am "
                            "JOIN pg_roles r ON r.oid = am.member JOIN pg_roles m ON m.oid = am.roleid "
                            "WHERE r.rolname = %(r)s", p)[0] or ""
    public_db = _one(cur, "SELECT has_database_privilege('public', current_database(), 'CONNECT') "
                          "OR has_database_privilege('public', current_database(), 'TEMP') "
                          "OR has_database_privilege('public', current_database(), 'CREATE')")[0]
    public_tables = _one(cur, """
        SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace,
               aclexplode(coalesce(c.relacl, acldefault('r', c.relowner))) a
         WHERE n.nspname = 'public' AND c.relkind IN ('r', 'S', 'v', 'm') AND a.grantee = 0""")[0]
    public_schema_create = _one(cur, "SELECT has_schema_privilege('public', 'public', 'CREATE')")[0]
    # A SECURITY DEFINER function owned by the owner role would let any
    # caller act with the owner's authority.
    security_definer = _one(cur, "SELECT count(*) FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace "
                                 "WHERE n.nspname = 'public' AND p.prosecdef")[0]
    default_acl = sorted(r[0] for r in _all(cur, """
        SELECT d.defaclobjtype::text || ':' || array_to_string(ARRAY(SELECT x::text FROM unnest(d.defaclacl) x ORDER BY 1), ',')
          FROM pg_default_acl d WHERE d.defaclrole = %(o)s::regrole""", p))
    return {
        "database": db, "connected_as": current, "db_owner": db_owner, "tables": tables, "sequences": sequences,
        "function_owners": fn_owners, "runtime_connect": db_connect, "runtime_schema_usage": schema_usage,
        "runtime_schema_create": schema_create, "runtime_db_create": db_create, "runtime_temp": db_temp,
        "runtime_member_of_owner": member or usage, "runtime_attributes": attrs, "runtime_memberships": memberships,
        "public_database_access": public_db, "public_object_grants": public_tables, "owner_default_acl": default_acl,
        "public_schema_create": public_schema_create, "security_definer_functions": security_definer,
    }


def privilege_problems(report, runtime, owner):
    """Every deviation from the runtime contract; empty means it holds."""
    problems = []
    tables, sequences = report["tables"], report["sequences"]
    owners = sorted({t[1] for t in tables} | {s[1] for s in sequences})
    if report["db_owner"] != owner:
        problems.append("database owner is %s, expected %s" % (report["db_owner"], owner))
    if owners != [owner]:
        problems.append("table/sequence owners %s, expected only %s" % (owners, owner))
    if report["function_owners"] and report["function_owners"] != [owner]:
        problems.append("function owners %s, expected only %s" % (report["function_owners"], owner))
    if not tables:
        problems.append("no application tables found")
    for name, _o, sel, ins, upd, dele, trunc, trig, refs in tables:
        if trunc or trig or refs:
            problems.append("%s: runtime has TRUNCATE/TRIGGER/REFERENCES" % name)
        expected_dml = (True, False, False, False) if name == "django_migrations" else (True, True, True, True)
        if (sel, ins, upd, dele) != expected_dml:
            problems.append("%s: runtime DML %s, expected %s" % (name, (sel, ins, upd, dele), expected_dml))
    for name, _o, use, sel, upd in sequences:
        if not (use and sel) or upd:
            problems.append("%s: runtime sequence access %s, expected USAGE+SELECT only" % (name, (use, sel, upd)))
    if not report["runtime_connect"]:
        problems.append("runtime lacks CONNECT on the database")
    if not report["runtime_schema_usage"]:
        problems.append("runtime lacks USAGE on schema public")
    if report["runtime_schema_create"] or report["runtime_db_create"] or report["runtime_temp"]:
        problems.append("runtime can CREATE in schema/database or use TEMP")
    if report["runtime_member_of_owner"]:
        problems.append("runtime is a member of the owner role (SET ROLE possible)")
    if any(report["runtime_attributes"].values()):
        problems.append("runtime role attributes %s" % report["runtime_attributes"])
    if report["public_database_access"]:
        problems.append("PUBLIC has CONNECT/TEMP/CREATE on the database")
    if report["public_object_grants"]:
        problems.append("PUBLIC holds %d grants on tables/sequences" % report["public_object_grants"])
    if report["public_schema_create"]:
        problems.append("PUBLIC can CREATE in schema public")
    if report["security_definer_functions"]:
        problems.append("%d SECURITY DEFINER function(s) in schema public" % report["security_definer_functions"])
    expected_default = ["S:%s=rU/%s" % (runtime, owner), "r:%s=arwd/%s" % (runtime, owner)]
    if report["owner_default_acl"] != expected_default:
        problems.append("default privileges for %s are %s, expected %s"
                        % (owner, report["owner_default_acl"], expected_default))
    return problems

"""Fail-closed database target verification.

Every new database connection is checked against the expected identity of the
project-specific PostgreSQL cluster. Port 5433 alone is not identity: the
check also covers server major version, data directory, a cluster marker set
with ALTER SYSTEM, the connected role, the database name and a per-database
purpose marker. Any mismatch raises ``DatabaseTargetError`` before the
connection is used, so migrate, test and seed cannot touch an unexpected
target. Passwords are never read or reported here.
"""
import os

from django.conf import settings

LOOPBACK = {"127.0.0.1", "::1"}

# The purpose marker is read from the durable catalog (pg_db_role_setting,
# written by ALTER DATABASE ... SET), not only from current_setting(): a
# client can set any custom GUC for its own session (libpq "options" or
# PGOPTIONS "-c dealrescue.purpose=..."). The session value is reported
# separately and must equal the durable one. Role-specific or cluster-wide
# (ALTER ROLE ... SET) dealrescue.* settings that apply to this session are
# counted and refused. data_directory and port are postmaster-level settings a
# client cannot override; the cluster marker (ALTER SYSTEM) is read from the
# configuration files where the caller may read them (maintenance, superuser),
# and libpq environment variables are refused at settings load.
IDENTITY_SQL = """
SELECT current_database(),
       current_user,
       host(inet_server_addr()),
       current_setting('server_version_num')::int,
       current_setting('data_directory'),
       current_setting('port')::int,
       current_setting('dealrescue.cluster_id', true),
       (SELECT substr(cfg, length('dealrescue.purpose=') + 1)
          FROM pg_db_role_setting s, unnest(s.setconfig) AS cfg
         WHERE s.setdatabase = (SELECT oid FROM pg_database WHERE datname = current_database())
           AND s.setrole = 0 AND cfg LIKE 'dealrescue.purpose=%%'),
       current_setting('dealrescue.purpose', true),
       (SELECT count(*)
          FROM pg_db_role_setting s, unnest(s.setconfig) AS cfg
         WHERE cfg LIKE 'dealrescue.%%'
           AND s.setdatabase IN (0, (SELECT oid FROM pg_database WHERE datname = current_database()))
           AND s.setrole IN (0, (SELECT oid FROM pg_roles WHERE rolname = session_user),
                                (SELECT oid FROM pg_roles WHERE rolname = current_user))
           AND NOT (s.setrole = 0 AND s.setdatabase <> 0 AND cfg LIKE 'dealrescue.purpose=%%'))::int
"""
IDENTITY_KEYS = ("database", "role", "server_addr", "version_num", "data_dir", "port", "cluster_id", "purpose",
                 "session_purpose", "marker_overrides")


class DatabaseTargetError(RuntimeError):
    pass


def fetch_identity(connection):
    with connection.cursor() as cur:
        cur.execute(IDENTITY_SQL)
        row = cur.fetchone()
    identity = dict(zip(IDENTITY_KEYS, row))
    # Empty custom-GUC values mean "not set".
    for k in ("cluster_id", "purpose", "session_purpose"):
        if not identity[k]:
            identity[k] = None
    return identity


def evaluate_identity(identity, expected):
    """Return a list of human-readable problems; empty means the target matches."""
    problems = []
    env = expected["env"]

    if identity.get("version_num") is None or identity["version_num"] // 10000 != expected["pg_major"]:
        problems.append("server major version is not %s" % expected["pg_major"])
    if identity.get("port") != expected["port"]:
        problems.append("server port %r is not expected %r" % (identity.get("port"), expected["port"]))

    actual_dir = identity.get("data_dir")
    if not actual_dir or os.path.realpath(actual_dir) != os.path.realpath(expected["data_dir"]):
        problems.append("data directory does not match the project cluster")

    marker = identity.get("cluster_id")
    if not marker or not expected.get("cluster_id") or marker != expected["cluster_id"]:
        problems.append("cluster identity marker missing or different")

    if identity.get("role") != expected["role"]:
        problems.append("connected role %r is not expected %r" % (identity.get("role"), expected["role"]))

    addr = identity.get("server_addr")
    if addr is not None and addr not in LOOPBACK:
        problems.append("server address is not loopback")

    database = identity.get("database")
    purpose = identity.get("purpose")  # durable (catalog) value
    if "session_purpose" not in identity or "marker_overrides" not in identity:
        problems.append("identity lacks the session marker checks; refusing")
    else:
        if identity["session_purpose"] != purpose:
            problems.append("purpose marker overridden for this session (%r, durable %r)"
                            % (identity["session_purpose"], purpose))
        if identity["marker_overrides"]:
            problems.append("role-specific or cluster-wide dealrescue.* settings apply to this session")
    allowed = {expected["db_name"]}
    if env == "test":
        allowed.add(expected["test_db_name"])
        if expected.get("allow_maintenance_db"):
            # Only the test runner (to create the disposable database) and
            # maintenance pass this; runtime processes never reach "postgres".
            allowed.add("postgres")
    if database not in allowed:
        problems.append("database %r is not an allowed target for env %r" % (database, env))
    elif database == "postgres":
        if purpose is not None:
            problems.append("maintenance database carries purpose marker %r" % (purpose,))
    elif env == "test" and database == DISPOSABLE_TEST_DB_NAME == expected["test_db_name"]:
        # Only the fixed disposable database may lack the marker (reached via
        # TEST NAME or an explicit DB_NAME): a non-superuser owner cannot set
        # it when Django's runner creates it. Any other configured test
        # database must carry purpose=test like every named database.
        if purpose not in (None, "test"):
            problems.append("test database carries purpose marker %r" % (purpose,))
    elif purpose != env:
        problems.append("database purpose marker %r is not %r" % (purpose, env))
    return problems


def check_connection(connection, expected=None):
    expected = expected or settings.DEALRESCUE_EXPECTED
    identity = fetch_identity(connection)
    problems = evaluate_identity(identity, expected)
    if problems:
        raise DatabaseTargetError(
            "Database target verification failed (%s); refusing to continue: %s"
            % (expected["env"], "; ".join(problems))
        )
    return identity


def assert_destructive_allowed(identity, expected):
    """Destructive operations (reset/reseed) only on the isolated demo target."""
    if expected["env"] != "demo" or identity.get("purpose") != "demo":
        raise DatabaseTargetError(
            "Destructive operation refused: only the isolated demo database "
            "(env=demo, purpose=demo) may be reset."
        )


DISPOSABLE_TEST_DB_NAME = "dealrescue_test_run"
ALWAYS_PROTECTED = frozenset(
    {"postgres", "template0", "template1", "dealrescue_dev", "dealrescue_test", "dealrescue_demo"}
)


def protected_names():
    from django.db import connections

    names = set(ALWAYS_PROTECTED)
    for conn in connections.all(initialized_only=False):
        name = conn.settings_dict.get("NAME")
        if name and name != DISPOSABLE_TEST_DB_NAME:
            names.add(name)
    configured = getattr(settings, "DB_NAME", None)
    if configured:
        names.add(configured)
    return names


def assert_disposable_test_db_name(name, alias="default"):
    """Raise unless this is the test environment and ``name`` is exactly the
    designated disposable test database. Called before any test-database
    CREATE, DROP or clone, whichever runner or command triggered it."""
    if getattr(settings, "DEALRESCUE_ENV", None) != "test":
        raise DatabaseTargetError(
            "Refusing test database operation on alias %r: DEALRESCUE_ENV is not 'test'." % alias
        )
    if (
        name != DISPOSABLE_TEST_DB_NAME
        or getattr(settings, "TEST_DB_NAME", None) != DISPOSABLE_TEST_DB_NAME
        or name in protected_names()
    ):
        raise DatabaseTargetError(
            "Refusing test database operation on alias %r: %r is not the designated "
            "disposable test database %r." % (alias, name, DISPOSABLE_TEST_DB_NAME)
        )
    return name


def guard_on_connection(sender, connection, **kwargs):
    check_connection(connection)

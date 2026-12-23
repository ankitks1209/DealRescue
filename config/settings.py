"""DealRescue settings.

The environment purpose is selected with DEALRESCUE_ENV (dev, test or demo)
and has no default: a missing or unknown value fails closed. Values are read
from the process environment first; ``.env.<purpose>`` in the project root
fills in anything not already set. Secrets never live in this file.
"""
import os
from pathlib import Path

from django.core.exceptions import ImproperlyConfigured
from psycopg import IsolationLevel

from config.hostcheck import require_local_db_host

BASE_DIR = Path(__file__).resolve().parent.parent

ALLOWED_ENVS = ("dev", "test", "demo")
DEALRESCUE_ENV = os.environ.get("DEALRESCUE_ENV", "")
if DEALRESCUE_ENV not in ALLOWED_ENVS:
    raise ImproperlyConfigured(
        "DEALRESCUE_ENV must be one of %s (got %r). Failing closed."
        % (", ".join(ALLOWED_ENVS), DEALRESCUE_ENV)
    )


def _read_env_file(path):
    values = {}
    if path.is_file():
        for raw in path.read_text().splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            values[key.strip()] = value.strip()
    return values


for _key, _value in _read_env_file(BASE_DIR / (".env.%s" % DEALRESCUE_ENV)).items():
    os.environ.setdefault(_key, _value)

# Owner (maintenance) credentials live only in .env.<env>.owner and are read
# into this module, never into os.environ, so child processes cannot inherit
# them. Their presence in the process environment (inherited, or left in the
# runtime env file) is refused outright.
if any(k.startswith("DB_OWNER_") for k in os.environ):
    raise ImproperlyConfigured(
        "Owner credentials must not be present in the process environment or in .env.%s; "
        "they belong only in .env.%s.owner. Failing closed." % (DEALRESCUE_ENV, DEALRESCUE_ENV)
    )


# libpq reads PG* environment variables for anything a connection does not
# set explicitly: PGOPTIONS can set session GUCs (including the identity
# markers), PGHOSTADDR/PGSERVICE can redirect a connection, PGDATABASE/PGUSER
# change the defaults of the maintenance tools. Every process started through
# these settings (all manage.py commands, including db_maintenance, and
# WSGI/ASGI) refuses them instead of letting them alter the target.
_LIBPQ_ENV = sorted(k for k in os.environ if k.startswith("PG"))
if _LIBPQ_ENV:
    raise ImproperlyConfigured(
        "libpq environment variables are not allowed (%s); they can redirect connections or override "
        "identity markers. Unset them (e.g. start with env -i). Failing closed." % ", ".join(_LIBPQ_ENV)
    )


def _required(name):
    value = os.environ.get(name, "")
    if not value:
        raise ImproperlyConfigured("Required environment variable %s is not set." % name)
    return value


SECRET_KEY = _required("DJANGO_SECRET_KEY")
DEBUG = os.environ.get("DJANGO_DEBUG", "") == "1" and DEALRESCUE_ENV != "demo"
ALLOWED_HOSTS = ["localhost", "127.0.0.1"] + [
    h.strip() for h in os.environ.get("DEALRESCUE_EXTRA_ALLOWED_HOSTS", "").split(",") if h.strip()
]
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")

# Live provider mutation is disabled in M1. This is a constant, not an
# environment toggle: enabling it needs a reviewed code change and author
# authorization (restricted qualification run, M4).
LIVE_MODE_ENABLED = False

# Separate explicit enablement boundary for Kipps CMS/Contacts sync (Q5).
# Independent of Meta WhatsApp template approval; disabled by default and
# strictly forbidden from making live network calls in demo/test environments.
KIPPS_CONTACTS_SYNC_ENABLED = False
KIPPS_CONTACTS_ALLOWED_DEALS = ()

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "recovery.apps.RecoveryConfig",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "config.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ]
        },
    }
]

WSGI_APPLICATION = "config.wsgi.application"
ASGI_APPLICATION = "config.asgi.application"

DB_NAME = _required("DB_NAME")
TEST_DB_NAME = _required("TEST_DB_NAME")
# Databases a test run may never create, drop or treat as its test database
# (mirrors recovery.db_guard.ALWAYS_PROTECTED; a test asserts they match).
PERMANENT_DB_NAMES = ("postgres", "template0", "template1", "dealrescue_dev", "dealrescue_test", "dealrescue_demo")
# DB_NAME may equal TEST_DB_NAME only when a child process is pointed at the
# disposable test database itself (test-suite subprocesses do this).
if TEST_DB_NAME in PERMANENT_DB_NAMES or (TEST_DB_NAME == DB_NAME and DB_NAME != "dealrescue_test_run"):
    raise ImproperlyConfigured(
        "TEST_DB_NAME %r collides with a permanent database or DB_NAME. Failing closed." % TEST_DB_NAME
    )

# Two database roles per environment (least privilege):
#   runtime  dealrescue_<env>        DML only (no TRUNCATE/TRIGGER/DDL, owns nothing)
#   owner    dealrescue_<env>_owner  owns the database and schema objects
# Owner authority is granted only to an allowlisted maintenance entrypoint:
# "manage.py <migrate|showmigrations|sqlmigrate|makemigrations>" with an
# explicit DEALRESCUE_DB_ROLE=owner, or "manage.py test" in the test
# environment (the runner creates and migrates the disposable database).
# Every other process (runserver, WSGI/ASGI, the recovery worker, shell,
# demo/seed commands, python -c ...) is runtime-only; asking such a process
# for owner authority fails closed instead of being silently honoured.
DEALRESCUE_RUNTIME_ROLE = "dealrescue_%s" % DEALRESCUE_ENV
DEALRESCUE_OWNER_ROLE = "dealrescue_%s_owner" % DEALRESCUE_ENV
MAINTENANCE_COMMANDS = ("migrate", "showmigrations", "sqlmigrate", "makemigrations")


def _entrypoint():
    import sys

    argv = getattr(sys, "argv", None) or [""]
    script = os.path.basename(argv[0] or "")
    return script, (argv[1] if script == "manage.py" and len(argv) > 1 else "")


_SCRIPT, _SUBCOMMAND = _entrypoint()
_TEST_RUNNER_ENTRY = DEALRESCUE_ENV == "test" and _SUBCOMMAND == "test"
_REQUESTED_ROLE = os.environ.get("DEALRESCUE_DB_ROLE", "owner" if _TEST_RUNNER_ENTRY else "runtime")
if _REQUESTED_ROLE not in ("runtime", "owner"):
    raise ImproperlyConfigured("DEALRESCUE_DB_ROLE must be 'runtime' or 'owner'. Failing closed.")
if _REQUESTED_ROLE == "owner" and not (_TEST_RUNNER_ENTRY or _SUBCOMMAND in MAINTENANCE_COMMANDS):
    raise ImproperlyConfigured(
        "Refusing owner (maintenance) database authority for %r: only manage.py %s (and manage.py test in "
        "the test environment) may use it. Unset DEALRESCUE_DB_ROLE for runtime processes. Failing closed."
        % (" ".join(filter(None, (_SCRIPT, _SUBCOMMAND))) or "this process", "/".join(MAINTENANCE_COMMANDS))
    )
DEALRESCUE_DB_ROLE = _REQUESTED_ROLE
if _required("DB_USER") != DEALRESCUE_RUNTIME_ROLE:
    raise ImproperlyConfigured("DB_USER must be %s. Failing closed." % DEALRESCUE_RUNTIME_ROLE)
DEALRESCUE_RUNTIME_DB = {"USER": DEALRESCUE_RUNTIME_ROLE, "PASSWORD": _required("DB_PASSWORD")}
if DEALRESCUE_DB_ROLE == "owner":
    _owner = _read_env_file(BASE_DIR / (".env.%s.owner" % DEALRESCUE_ENV))
    if _owner.get("DB_OWNER_USER") != DEALRESCUE_OWNER_ROLE or not _owner.get("DB_OWNER_PASSWORD"):
        raise ImproperlyConfigured(
            ".env.%s.owner must define DB_OWNER_USER=%s and DB_OWNER_PASSWORD. Failing closed."
            % (DEALRESCUE_ENV, DEALRESCUE_OWNER_ROLE))
    _DB_USER, _DB_PASSWORD = DEALRESCUE_OWNER_ROLE, _owner["DB_OWNER_PASSWORD"]
    del _owner
else:
    _DB_USER, _DB_PASSWORD = DEALRESCUE_RUNTIME_DB["USER"], DEALRESCUE_RUNTIME_DB["PASSWORD"]

DATABASES = {
    "default": {
        # Django's PostgreSQL backend plus a guarded test-database creation
        # layer (recovery/db_backend). Not configurable from the environment.
        "ENGINE": "recovery.db_backend",
        "NAME": DB_NAME,
        "USER": _DB_USER,
        "PASSWORD": _DB_PASSWORD,
        "HOST": require_local_db_host(_required("DB_HOST")),
        "PORT": os.environ.get("DB_PORT", "5433"),
        "TEST": {"NAME": TEST_DB_NAME},
        # Supported isolation contract (F4): the integrity triggers refuse
        # sensitive mutations under any other level.
        "OPTIONS": {"isolation_level": IsolationLevel.READ_COMMITTED},
    }
}

# Expected identity of the project-specific PostgreSQL cluster. Checked on
# every new connection by recovery.db_guard (port alone is not identity).
DEALRESCUE_EXPECTED = {
    "env": DEALRESCUE_ENV,
    "pg_major": int(_required("DEALRESCUE_EXPECTED_PG_MAJOR")),
    "data_dir": _required("DEALRESCUE_EXPECTED_DATA_DIR"),
    "cluster_id": _required("DEALRESCUE_EXPECTED_CLUSTER_ID"),
    "port": int(os.environ.get("DB_PORT", "5433")),
    "db_name": DB_NAME,
    "test_db_name": TEST_DB_NAME,
    "role": _DB_USER,  # exactly the selected runtime or owner role
    # Only "manage.py test" may connect to the cluster maintenance database
    # (Django creates and drops the disposable test database from there).
    "allow_maintenance_db": _TEST_RUNNER_ENTRY,
}

TEST_RUNNER = "recovery.runner.GuardedTestRunner"

# M2 recovery scheduling (P4.3/P4.5 approved bounds). The 15 s idle threshold
# and 5 s cadence apply only to the isolated demo environment.
_DEMO = DEALRESCUE_ENV == "demo"
RECOVERY = {
    "IDLE_SECONDS": 15 if _DEMO else 24 * 3600,
    "SCAN_INTERVAL_SECONDS": 5 if _DEMO else 60,
    "BATCH_SIZE": 5,
    "MAX_ACTIVE": 20,
    "ORIGINAL_QUOTE_SECONDS": 72 * 3600,
    "REVISED_QUOTE_SECONDS": 24 * 3600,  # approved: revised validity 24 h
    "RESERVATION_REVIEW_SECONDS": 24 * 3600,  # approved: review flag 24 h after confirmation
    "SEARCH_MAX_COMBINATIONS": 10_000,  # approved search bound
    "SEARCH_MAX_SECONDS": 2.0,  # approved search wall clock
    "LOOKUP_MAX": 3,
    "LOOKUP_INTERVAL_SECONDS": 5 if _DEMO else 200,  # 3 lookups over ~10 min
    "SEND_STALE_SECONDS": 30,  # > 10 s outbound deadline; then "sending" is uncertain
}

# Kipps-facing function credentials (never committed). The live credential
# authenticates the caller only; with M1-K unqualified it can never resolve a
# trusted customer context. The simulator credential works only with
# server-created simulated conversations.
INTEGRATION_LIVE_SECRET = os.environ.get("KIPPS_FUNCTION_SECRET", "")
INTEGRATION_SIMULATOR_SECRET = os.environ.get("SIMULATOR_FUNCTION_SECRET", "")
INTEGRATION_RATE_PER_MINUTE = 120
CONVERSATION_RATE_PER_MINUTE = 30

LOGIN_URL = "login"
LOGIN_REDIRECT_URL = "recovery:dashboard"
SESSION_COOKIE_HTTPONLY = True
CSRF_COOKIE_HTTPONLY = False

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

LANGUAGE_CODE = "en-in"
TIME_ZONE = "UTC"  # stored in UTC; display in IST is a presentation concern
USE_I18N = True
USE_TZ = True

STATIC_URL = "static/"
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

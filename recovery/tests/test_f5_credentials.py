"""F5: runtime processes never load or use owner (maintenance) credentials.

Every subprocess runs with a minimal, explicit environment (no inheritance
from the test runner) and against the disposable test database only.
Secrets are never printed: values are compared by SHA-256 hash.
"""
import hashlib
import json
import os
import subprocess
import sys

from django.conf import settings
from django.db import connection
from django.test import TransactionTestCase

REFUSAL = "Refusing owner (maintenance) database authority"
CRED_REFUSAL = "Owner credentials must not be present"

DUMP = r"""
import hashlib, json, os, sys
import django
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings')
django.setup()
from django.conf import settings
values = set()
def walk(v):
    if isinstance(v, str):
        values.add(hashlib.sha256(v.encode()).hexdigest())
    elif isinstance(v, dict):
        for x in v.values(): walk(x)
    elif isinstance(v, (list, tuple, set)):
        for x in v: walk(x)
for name in dir(settings._wrapped):
    if name.isupper():
        walk(getattr(settings, name))
walk(dict(os.environ))
print(json.dumps({"db_user": settings.DATABASES['default']['USER'],
                  "owner_keys_in_environ": sorted(k for k in os.environ if k.startswith('DB_OWNER')),
                  "hashes": sorted(values)}))
"""


def owner_password():
    return settings.DATABASES["default"]["PASSWORD"]  # the runner itself uses the owner role


def run(args, timeout=30, **extra):
    env = {"PATH": "/usr/bin:/bin:/opt/homebrew/bin", "HOME": os.environ.get("HOME", ""),
           "DEALRESCUE_ENV": "test", "DB_NAME": connection.settings_dict["NAME"]}
    env.update(extra)
    try:
        p = subprocess.run([sys.executable, *args], cwd=settings.BASE_DIR, env=env, capture_output=True,
                           text=True, timeout=timeout)
        return p.returncode, p.stdout + p.stderr
    except subprocess.TimeoutExpired as exc:
        out = (exc.stdout or b"").decode() + (exc.stderr or b"").decode()
        return "timeout", out


class CredentialIsolation(TransactionTestCase):
    def test_runner_itself_uses_owner_role(self):
        self.assertEqual(settings.DATABASES["default"]["USER"], settings.DEALRESCUE_OWNER_ROLE)

    def test_runtime_process_never_loads_owner_credentials(self):
        code, out = run(["-c", DUMP])
        self.assertEqual(code, 0, out[-2000:])
        report = json.loads(out.strip().splitlines()[-1])
        self.assertEqual(report["db_user"], settings.DEALRESCUE_RUNTIME_ROLE)
        self.assertEqual(report["owner_keys_in_environ"], [])
        self.assertNotIn(hashlib.sha256(owner_password().encode()).hexdigest(), report["hashes"])

    def test_runtime_env_file_holds_no_owner_credentials(self):
        # Compare key names only; never put file content into an assertion message.
        keys = [line.partition("=")[0] for line in (settings.BASE_DIR / ".env.test").read_text().splitlines()]
        self.assertEqual([k for k in keys if k.startswith("DB_OWNER_")], [])
        owner_file = settings.BASE_DIR / ".env.test.owner"
        self.assertTrue(owner_file.is_file())
        self.assertEqual(oct(owner_file.stat().st_mode & 0o777), "0o600")

    def test_inherited_owner_credentials_refused(self):
        code, out = run(["-c", "import django,os;os.environ.setdefault('DJANGO_SETTINGS_MODULE','config.settings');"
                               "django.setup()"], DB_OWNER_PASSWORD="TEST-ONLY-not-a-real-password")
        self.assertNotEqual(code, 0)
        self.assertIn(CRED_REFUSAL, out)


class AccidentalPrivilegedStartup(TransactionTestCase):
    """An inherited DEALRESCUE_DB_ROLE=owner must not start runtime processes."""

    CASES = {
        "worker": ["manage.py", "process_recoveries", "--once"],
        "runserver": ["manage.py", "runserver", "127.0.0.1:18766", "--noreload"],
        "wsgi": ["-c", "import config.wsgi"],
        "asgi": ["-c", "import config.asgi"],
        "shell": ["manage.py", "shell", "-c", "print('started')"],
        "demo_m2": ["manage.py", "demo_m2", "--status"],
        "seed_demo": ["manage.py", "seed_demo"],
        "check_db_target": ["manage.py", "check_db_target"],
    }

    def test_runtime_entrypoints_refuse_owner_role(self):
        for name, args in self.CASES.items():
            with self.subTest(entrypoint=name):
                code, out = run(args, timeout=20, DEALRESCUE_DB_ROLE="owner")
                self.assertNotEqual(code, "timeout", "%s started and kept running with owner authority" % name)
                self.assertNotEqual(code, 0, out[-1500:])
                self.assertIn(REFUSAL, out)

    def test_default_for_runtime_entrypoints_is_runtime_role(self):
        code, out = run(["manage.py", "check_db_target"], DEALRESCUE_DB_ROLE="runtime")
        self.assertEqual(code, 0, out[-1500:])
        self.assertEqual(json.loads(out[out.index("{"):])["identity"]["role"], settings.DEALRESCUE_RUNTIME_ROLE)
        code, out = run(["manage.py", "check_db_target"])
        self.assertEqual(json.loads(out[out.index("{"):])["identity"]["role"], settings.DEALRESCUE_RUNTIME_ROLE)


class LegitimateMaintenance(TransactionTestCase):
    def test_migrate_check_as_owner(self):
        code, out = run(["manage.py", "migrate", "--check"], DEALRESCUE_DB_ROLE="owner")
        self.assertEqual(code, 0, out[-1500:])

    def test_showmigrations_as_owner(self):
        code, out = run(["manage.py", "showmigrations", "recovery"], DEALRESCUE_DB_ROLE="owner")
        self.assertEqual(code, 0, out[-1500:])
        self.assertIn("[X] 0010_runtime_role_privileges", out)

    def test_unknown_role_value_fails_closed(self):
        code, out = run(["manage.py", "showmigrations"], DEALRESCUE_DB_ROLE="superuser")
        self.assertNotEqual(code, 0)
        self.assertIn("DEALRESCUE_DB_ROLE", out)

"""Guarded Django test runner.

Tests may only run with DEALRESCUE_ENV=test. The runner also validates every
alias against the designated disposable database before Django's setup and
teardown run, and refuses parallel test databases.

The binding protection for CREATE/DROP/clone does not depend on this runner.
It lives in the database backend (``recovery.db_backend``), so alternative
runners (``--testrunner``) and ``testserver`` are refused as well. The
cluster-identity guard (recovery.db_guard) still runs on every connection.
"""
from django.conf import settings
from django.db import connections
from django.test.runner import DiscoverRunner

from .db_guard import (  # noqa: F401 - re-exported for existing callers
    ALWAYS_PROTECTED,
    DISPOSABLE_TEST_DB_NAME,
    DatabaseTargetError,
    assert_disposable_test_db_name,
    protected_names,
)


class GuardedTestRunner(DiscoverRunner):
    """Tests may only run with DEALRESCUE_ENV=test (isolated test credentials
    and the designated disposable test database). Anything else fails closed."""

    def __init__(self, *args, **kwargs):
        if settings.DEALRESCUE_ENV != "test":
            raise RuntimeError(
                "Refusing to run tests: DEALRESCUE_ENV is %r, not 'test'."
                % settings.DEALRESCUE_ENV
            )
        super().__init__(*args, **kwargs)

    def _check_parallel(self):
        if self.parallel and self.parallel > 1:
            raise DatabaseTargetError("Refusing parallel test databases (parallel=%s)." % self.parallel)

    def setup_databases(self, **kwargs):
        self._check_parallel()
        for conn in connections.all(initialized_only=False):
            assert_disposable_test_db_name(conn.creation._get_test_db_name(), conn.alias)
        return super().setup_databases(**kwargs)

    def teardown_databases(self, old_config, **kwargs):
        self._check_parallel()
        for conn, _old_name, _destroy in old_config:
            assert_disposable_test_db_name(conn.settings_dict.get("NAME"), conn.alias)
        return super().teardown_databases(old_config, **kwargs)

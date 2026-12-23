"""M1-G1: permanent databases stay owned by dealrescue_<env>_owner.

The owner -> runtime rollback is refused for every permanent database before
any connection that could mutate is opened. Every database access is mocked:
the refusal must happen before ``full_snapshot`` or ``connect_verified`` run,
so these tests cannot touch dealrescue_dev, dealrescue_test or
dealrescue_demo even when the protection is missing.
"""
import io
from unittest import mock

from django.core.management import CommandError, call_command
from django.test import SimpleTestCase

from recovery import maintenance
from recovery.db_guard import DISPOSABLE_TEST_DB_NAME, DatabaseTargetError


class MutationAttempted(Exception):
    pass


def env_roles(env):
    return "dealrescue_%s" % env, "dealrescue_%s_owner" % env


class RollbackRefusedForPermanentDatabases(SimpleTestCase):
    def guarded(self, env):
        stack = [
            mock.patch.object(maintenance, "env", return_value=env),
            mock.patch.object(maintenance, "roles", return_value=env_roles(env)),
            mock.patch.object(maintenance, "full_snapshot", side_effect=MutationAttempted("snapshot")),
            mock.patch.object(maintenance, "connect_verified", side_effect=MutationAttempted("connect")),
            mock.patch.object(maintenance, "connect", side_effect=MutationAttempted("connect")),
        ]
        for p in stack:
            p.start()
            self.addCleanup(p.stop)

    def test_rollback_refused_on_each_permanent_database(self):
        for env in ("dev", "test", "demo"):
            with self.subTest(env=env):
                self.guarded(env)
                runtime, owner = env_roles(env)
                with self.assertRaises(DatabaseTargetError) as ctx:
                    maintenance.transfer_ownership("dealrescue_%s" % env, owner, runtime)
                self.assertIn("permanent", str(ctx.exception))

    def test_rollback_command_refused_before_mutation(self):
        self.guarded("test")
        with self.assertRaises(CommandError) as ctx:
            call_command("db_maintenance", "rollback", "dealrescue_test", stdout=io.StringIO())
        self.assertIn("permanent", str(ctx.exception))

    def test_rollback_still_reaches_the_disposable_database(self):
        # Allowed target: the refusal must not trigger; the (mocked) snapshot is reached.
        self.guarded("test")
        runtime, owner = env_roles("test")
        with self.assertRaises(MutationAttempted):
            maintenance.transfer_ownership(DISPOSABLE_TEST_DB_NAME, owner, runtime)

    def test_disposable_rollback_only_in_the_test_environment(self):
        self.guarded("dev")
        runtime, owner = env_roles("dev")
        with self.assertRaises(DatabaseTargetError):
            maintenance.transfer_ownership(DISPOSABLE_TEST_DB_NAME, owner, runtime)

    def test_apply_to_owner_is_still_permitted_on_permanent_databases(self):
        # apply (runtime -> owner) reconciles grants idempotently; it reaches the snapshot.
        for env in ("dev", "test", "demo"):
            with self.subTest(env=env):
                self.guarded(env)
                runtime, owner = env_roles(env)
                with self.assertRaises(MutationAttempted):
                    maintenance.transfer_ownership("dealrescue_%s" % env, runtime, owner)

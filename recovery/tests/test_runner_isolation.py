"""R1: test database creation/destruction may only target the designated
disposable test database.

No test here performs a real CREATE/DROP. Every database-level entry point is
replaced with a mock, and each test asserts that the refusal happens *before*
the mocked operation would be reached. Protected names are only ever passed
to the guard, never to PostgreSQL.
"""
from unittest import mock

from django.conf import settings
from django.db import connection
from django.test import SimpleTestCase

from recovery.db_guard import DatabaseTargetError
from recovery.runner import GuardedTestRunner

DESIGNATED = "dealrescue_test_run"

UNSAFE_NAMES = [
    "dealrescue_test",      # permanent test DB, owned by the test role
    "dealrescue_dev",
    "dealrescue_demo",
    "postgres",
    "template0",
    "template1",
    "test_dealrescue_test",  # Django's default when TEST NAME is missing
    "dealrescue_test_run_extra",
    "DEALRESCUE_TEST_RUN",
    "",
]


def runner():
    with mock.patch.object(settings, "DEALRESCUE_ENV", "test"):
        return GuardedTestRunner(verbosity=0, interactive=False)


class SetupRefusesUnsafeTestDatabase(SimpleTestCase):
    def test_designated_name_is_the_configured_one(self):
        self.assertEqual(settings.TEST_DB_NAME, DESIGNATED)
        self.assertEqual(connection.creation._get_test_db_name(), DESIGNATED)

    def test_unsafe_test_names_refused_before_any_database_operation(self):
        for name in UNSAFE_NAMES:
            with self.subTest(name=name), mock.patch(
                "django.test.runner._setup_databases"
            ) as setup, mock.patch.dict(connection.settings_dict["TEST"], {"NAME": name}):
                with self.assertRaises(DatabaseTargetError):
                    runner().setup_databases()
                setup.assert_not_called()

    def test_missing_test_name_refused(self):
        with mock.patch("django.test.runner._setup_databases") as setup, mock.patch.dict(
            connection.settings_dict["TEST"], {"NAME": None}
        ):
            with self.assertRaises(DatabaseTargetError):
                runner().setup_databases()
            setup.assert_not_called()

    def test_unsafe_environment_test_db_name_refused(self):
        with mock.patch("django.test.runner._setup_databases") as setup, mock.patch.object(
            settings, "TEST_DB_NAME", "dealrescue_test"
        ):
            with self.assertRaises(DatabaseTargetError):
                runner().setup_databases()
            setup.assert_not_called()

    def test_parallel_clones_refused(self):
        r = runner()
        r.parallel = 2
        with mock.patch("django.test.runner._setup_databases") as setup:
            with self.assertRaises(DatabaseTargetError):
                r.setup_databases()
            setup.assert_not_called()

    def test_designated_name_proceeds_to_setup(self):
        with mock.patch("django.test.runner._setup_databases", return_value=[]) as setup:
            runner().setup_databases()
            setup.assert_called_once()


class TeardownRefusesUnsafeTestDatabase(SimpleTestCase):
    def test_unsafe_names_refused_before_teardown(self):
        for name in UNSAFE_NAMES:
            with self.subTest(name=name), mock.patch(
                "django.test.runner._teardown_databases"
            ) as teardown, mock.patch.dict(connection.settings_dict, {"NAME": name}):
                with self.assertRaises(DatabaseTargetError):
                    runner().teardown_databases([(connection, "dealrescue_test", True)])
                teardown.assert_not_called()

    def test_designated_name_proceeds_to_teardown(self):
        with mock.patch("django.test.runner._teardown_databases") as teardown, mock.patch.dict(
            connection.settings_dict, {"NAME": DESIGNATED}
        ):
            runner().teardown_databases([(connection, "dealrescue_test", True)])
            teardown.assert_called_once()


class MaintenanceOperationsRefuseUnsafeNames(SimpleTestCase):
    """The creation layer runs CREATE/DROP DATABASE over a maintenance
    connection to the 'postgres' database. Those calls must refuse unsafe
    names even when reached without the runner's setup/teardown checks."""

    def patched_creation(self):
        creation = connection.creation
        return (
            mock.patch.object(creation, "_nodb_cursor"),
            mock.patch.object(creation.connection, "close"),
            mock.patch.object(creation.connection, "close_pool"),
        )

    def test_destroy_refuses_unsafe_names_before_opening_maintenance_cursor(self):
        for name in UNSAFE_NAMES:
            nodb, close, pool = self.patched_creation()
            with self.subTest(name=name), nodb as cursor, close, pool:
                with self.assertRaises(DatabaseTargetError):
                    connection.creation._destroy_test_db(name, 0)
                cursor.assert_not_called()

    def test_create_refuses_unsafe_names_before_opening_maintenance_cursor(self):
        for name in UNSAFE_NAMES:
            nodb, close, pool = self.patched_creation()
            with self.subTest(name=name), nodb as cursor, close, pool, mock.patch.dict(
                connection.settings_dict["TEST"], {"NAME": name}
            ):
                with self.assertRaises(DatabaseTargetError):
                    connection.creation._create_test_db(0, autoclobber=True, keepdb=False)
                cursor.assert_not_called()

    def test_clone_is_refused_before_opening_maintenance_cursor(self):
        nodb, close, pool = self.patched_creation()
        with nodb as cursor, close, pool:
            with self.assertRaises(DatabaseTargetError):
                connection.creation._clone_test_db("1", 0, keepdb=False)
            cursor.assert_not_called()

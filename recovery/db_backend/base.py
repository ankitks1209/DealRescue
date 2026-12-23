"""PostgreSQL backend with a guarded test-database creation layer.

This is Django's own PostgreSQL backend with one change: its creation class
refuses to create, destroy or clone any database other than the designated
disposable test database. Because the guard lives on the backend class, it
applies to every connection object on every thread and to every caller
(any --testrunner, testserver, direct create_test_db), not only to
GuardedTestRunner.
"""
from django.db.backends.postgresql import base as postgresql_base
from django.db.backends.postgresql.creation import DatabaseCreation as PostgresCreation

from recovery.db_guard import DatabaseTargetError, assert_disposable_test_db_name


class GuardedDatabaseCreation(PostgresCreation):
    def _create_test_db(self, verbosity, autoclobber, keepdb=False):
        # Checked before the maintenance cursor exists, so neither CREATE nor
        # the autoclobber DROP in Django's implementation can be reached.
        assert_disposable_test_db_name(self._get_test_db_name(), self.connection.alias)
        return super()._create_test_db(verbosity, autoclobber, keepdb)

    def _destroy_test_db(self, test_database_name, verbosity):
        assert_disposable_test_db_name(test_database_name, self.connection.alias)
        return super()._destroy_test_db(test_database_name, verbosity)

    def _clone_test_db(self, suffix, verbosity, keepdb=False):
        raise DatabaseTargetError(
            "Refusing test database cloning: parallel test databases are not allowed."
        )


class DatabaseWrapper(postgresql_base.DatabaseWrapper):
    creation_class = GuardedDatabaseCreation

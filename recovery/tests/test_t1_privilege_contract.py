"""Targeted finding 1: the runtime privilege contract survives ownership
rollback and re-application.

The transfer itself is qualified on the disposable database outside the
suite (scripts/qualify_ownership_cycle.sh), because the suite runs inside
that database. These tests pin the pieces the transfer relies on:
  * maintenance restores exactly migration 0010's statement list;
  * the shared catalog check accepts the real migrated database and rejects
    each way the contract can be lost (CONNECT, DML, sequences, PUBLIC,
    default privileges, ownership).
"""
import copy
import importlib
from contextlib import contextmanager

from django.conf import settings
from django.db import connection
from django.test import SimpleTestCase, TransactionTestCase

from recovery import privileges
from recovery.privileges import privilege_problems, privilege_report, quote_ident, runtime_grant_statements

m0010 = importlib.import_module("recovery.migrations.0010_runtime_role_privileges")
RUNTIME, OWNER = settings.DEALRESCUE_RUNTIME_ROLE, settings.DEALRESCUE_OWNER_ROLE


class FakeCursor:
    def __init__(self, db):
        self.db, self.calls = db, 0

    def execute(self, sql, params=None):
        self.calls += 1

    def fetchone(self):
        return OWNER, self.db

    def fetchall(self):
        return []  # no foreign-owned objects


class FakeEditor:
    def __init__(self, db):
        self.executed = []

        class Conn:
            class ops:
                @staticmethod
                def quote_name(name):
                    return '"%s"' % name

            @contextmanager
            def cursor(self):
                yield FakeCursor(db)

        self.connection = Conn()

    def execute(self, sql):
        self.executed.append(sql)


class SameStatementsAsMigration0010(SimpleTestCase):
    def test_maintenance_restores_exactly_0010_statements(self):
        editor = FakeEditor("dealrescue_test_run")
        m0010.apply(None, editor)
        self.assertEqual(editor.executed, runtime_grant_statements(
            quote_ident("dealrescue_test_run"), quote_ident(OWNER), quote_ident(RUNTIME)))

    def test_quote_ident_escapes_quotes(self):
        self.assertEqual(quote_ident('a"b'), '"a""b"')


class LiveContract(TransactionTestCase):
    def report(self):
        with connection.cursor() as cur:
            return privilege_report(cur, RUNTIME, OWNER)

    def test_migrated_disposable_database_meets_the_contract(self):
        report = self.report()
        self.assertEqual(report["database"], "dealrescue_test_run")
        self.assertEqual(privilege_problems(report, RUNTIME, OWNER), [])
        self.assertGreaterEqual(len(report["sequences"]), 20)

    def test_each_lost_privilege_is_detected(self):
        good = self.report()

        def broken(mutate):
            report = copy.deepcopy(good)
            mutate(report)
            return privilege_problems(report, RUNTIME, OWNER)

        def drop_dml(r):
            name = r["tables"][0]
            r["tables"][0] = (name[0], name[1], True, False, False, False, False, False, False)

        cases = {
            "connect": lambda r: r.update(runtime_connect=False),
            "schema usage": lambda r: r.update(runtime_schema_usage=False),
            "table dml": drop_dml,
            "no tables": lambda r: r.update(tables=[]),
            "sequence": lambda r: r["sequences"].__setitem__(0, (r["sequences"][0][0], OWNER, False, False, False)),
            "public db": lambda r: r.update(public_database_access=True),
            "public grants": lambda r: r.update(public_object_grants=1),
            "default acl": lambda r: r.update(owner_default_acl=[]),
            "db owner": lambda r: r.update(db_owner=RUNTIME),
            "member": lambda r: r.update(runtime_member_of_owner=True),
            "public schema create": lambda r: r.update(public_schema_create=True),
            "security definer": lambda r: r.update(security_definer_functions=1),
            "truncate": lambda r: r["tables"].__setitem__(0, r["tables"][0][:6] + (True, False, False)),
        }
        for name, mutate in cases.items():
            with self.subTest(case=name):
                self.assertTrue(broken(mutate))


class ModuleSurface(SimpleTestCase):
    def test_check_command_uses_the_shared_contract(self):
        from recovery.management.commands import check_db_privileges

        self.assertIs(check_db_privileges.privilege_problems, privileges.privilege_problems)

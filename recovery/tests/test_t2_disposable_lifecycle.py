"""Targeted finding 2: destroying or cloning the disposable database is
gated on its durable identity (pure logic; the live behaviour is qualified on
the disposable database by scripts/qualify_disposable_lifecycle.sh, because
the suite itself runs inside that database)."""
from unittest import mock

from django.test import SimpleTestCase

from recovery import maintenance

GOOD = {"oid": 42, "owner": "dealrescue_test_owner", "allow_connections": True, "is_template": False,
        "purpose": "test", "role_settings": 0, "other_sessions": 0}


class DisposableIdentity(SimpleTestCase):
    def test_valid_disposable_passes_for_either_environment_role(self):
        self.assertEqual(maintenance.disposable_problems(GOOD), [])
        self.assertEqual(maintenance.disposable_problems(dict(GOOD, owner="dealrescue_test")), [])

    def test_each_identity_deviation_refuses(self):
        cases = {
            "missing": None,
            "no purpose": dict(GOOD, purpose=None),
            "other purpose": dict(GOOD, purpose="dev"),
            "foreign owner": dict(GOOD, owner="dealrescue_dev_owner"),
            "superuser owner": dict(GOOD, owner="postgres"),
            "role override": dict(GOOD, role_settings=1),
            "template": dict(GOOD, is_template=True),
            "in use": dict(GOOD, other_sessions=1),
        }
        for name, state in cases.items():
            with self.subTest(case=name):
                self.assertTrue(maintenance.disposable_problems(state))

    def test_final_check_requires_the_same_database_oid(self):
        self.assertTrue(maintenance.disposable_problems(dict(GOOD, oid=43), expected_oid=42))
        self.assertEqual(maintenance.disposable_problems(GOOD, expected_oid=42), [])


class TemplateIdentity(SimpleTestCase):
    def problems(self, template, state):
        with mock.patch.object(maintenance, "database_state", return_value=state):
            return maintenance.template_problems(None, template)

    def test_only_the_permanent_test_database_can_be_cloned(self):
        for name in ("dealrescue_dev", "dealrescue_demo", "postgres", "template1", "dealrescue_test_run"):
            with self.subTest(template=name):
                self.assertTrue(self.problems(name, GOOD))
        self.assertEqual(self.problems("dealrescue_test", GOOD), [])

    def test_template_identity_and_idleness_required(self):
        for state in (None, dict(GOOD, purpose=None), dict(GOOD, owner="dealrescue_test"),
                      dict(GOOD, other_sessions=2), dict(GOOD, role_settings=1)):
            with self.subTest(state=state):
                self.assertTrue(self.problems("dealrescue_test", state))

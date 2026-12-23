"""Unit tests for the stop-intent classifier, the shared reference
validator and migration 0017 (backfill and reversal, disposable DB only)."""
from django.db import connection
from django.test import SimpleTestCase, TransactionTestCase

from recovery.db_guard import DISPOSABLE_TEST_DB_NAME
from recovery.references import valid_reference
from recovery.services.stop_intent import DECLINE, OPT_OUT, classify
from recovery.tests.helpers import DAY, M2_NOW, m2_deal


class Classifier(SimpleTestCase):
    def test_stop_instructions(self):
        for text in ("STOP", "stop.", " Stop ", "UNSUBSCRIBE", "Opt-out", "opt out please", "Please stop messaging me",
                     "Do not contact me", "don\u2019t message me", "No thanks. Stop", "stop, thanks", "Remove me from your list"):
            with self.subTest(text=text):
                self.assertEqual(classify(text), OPT_OUT)

    def test_decline_instructions(self):
        for text in ("Not interested", "no thanks", "No thank you!", "I'm not interested, thank you", "not buying",
                     "No thanks, not buying", "I'll pass", "Not interested in this offer"):
            with self.subTest(text=text):
                self.assertEqual(classify(text), DECLINE)

    def test_everything_else_authorizes_nothing(self):
        for text in ("", "   ", "ok", "thanks", "no", "yes", "What is the price?", "stop?", "Can I stop later",
                     "don't stop", "not stop", "please don't unsubscribe me", "stop the old quote", "STOP wrong number",
                     "maybe not interested", "not interested?", "I am interested", "cancel", "end", "quit",
                     "st op", "stopp", "\u0441top", "रुको", "stop " * 17, None, 5):
            with self.subTest(text=text):
                self.assertIsNone(classify(text))


class ReferenceContract(SimpleTestCase):
    def test_accepts_generated_references(self):
        for ref in ("SIM-CONV-0123456789ab", "SIM-CONV-0123456789ab-IN-12", "SIM-IN-1", "A", "a" * 48, "x.y_z:1"):
            with self.subTest(ref=ref):
                self.assertEqual(valid_reference(ref), ref)

    def test_rejects_everything_else_without_raising(self):
        for ref in (None, "", " ", "a" * 49, "-lead", "SIM\x00x", "SIM-\ud800", "\udfff", "SIM-\u00e9", "SIM IN",
                    "SIM-IN-1\n", "x' OR 1=1 --", 5, 5.0, True, ["SIM-IN-1"], {"r": 1}, b"SIM-IN-1"):
            with self.subTest(ref=repr(ref)):
                self.assertIsNone(valid_reference(ref))


class Migration0017(TransactionTestCase):
    def test_backfill_marks_previously_used_evidence_and_reversal_drops_the_columns(self):
        from recovery.tests.test_migration_reversal import columns, leaf, migrate_to

        self.assertEqual(connection.settings_dict["NAME"], DISPOSABLE_TEST_DB_NAME)
        head = leaf()[1]
        deal = m2_deal(M2_NOW - DAY)
        try:
            migrate_to("0016_catalogue_identity_and_revision")
            self.assertNotIn("consumed_action", columns("recovery_simulatedinboundmessage"))
            with connection.cursor() as cur:
                cur.execute("INSERT INTO recovery_simulatedconversation (reference, deal_id, customer_id, created_at) "
                            "VALUES ('SIM-CONV-backfill', %s, %s, now()) RETURNING id", [deal.pk, deal.customer_id])
                conv = cur.fetchone()[0]
                for ref in ("BF-STOP", "BF-DECLINE", "BF-UNUSED"):
                    cur.execute("INSERT INTO recovery_simulatedinboundmessage (reference, conversation_id, author, "
                                "text, received_at) VALUES (%s, %s, 'customer', 'x', now())", [ref, conv])
                cur.execute("INSERT INTO recovery_consentrecord (customer_id, kind, source, evidence_ref, actor, "
                            "recorded_at) VALUES (%s, 'opt_out', 'customer_event', 'simulated-inbound:BF-STOP', '', "
                            "now())", [deal.customer_id])
                cur.execute("INSERT INTO recovery_businessevent (kind, deal_id, customer_id, source, correlation_id, "
                            "is_simulated, detail, created_at) VALUES ('deal.declined', %s, %s, 'customer_event', '', "
                            "true, '{\"evidence_ref\": \"simulated-inbound:BF-DECLINE\"}', now())",
                            [deal.pk, deal.customer_id])
            migrate_to("0017_inbound_evidence_consumption")
            with connection.cursor() as cur:
                cur.execute("SELECT reference, consumed_action, consumed_at IS NOT NULL FROM "
                            "recovery_simulatedinboundmessage WHERE reference LIKE 'BF-%%' ORDER BY 1")
                self.assertEqual(cur.fetchall(), [("BF-DECLINE", "decline", True), ("BF-STOP", "opt_out", True),
                                                  ("BF-UNUSED", "", False)])
            migrate_to("0016_catalogue_identity_and_revision")
            self.assertNotIn("consumed_action", columns("recovery_simulatedinboundmessage"))
        finally:
            migrate_to(head)
        self.assertIn("consumed_action", columns("recovery_simulatedinboundmessage"))

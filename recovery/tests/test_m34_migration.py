"""Migration 0021 reverse guard (disposable test database only).

Reversing must be refused while orders, reservations, revised quotations,
candidates, requirement sets or confirmed deals exist, and must work (and
re-apply) once they are gone.
"""
from datetime import timedelta

from django.db import connection
from django.test import TransactionTestCase

from recovery.db_guard import DISPOSABLE_TEST_DB_NAME
from recovery.models import (
    Deal, Order, Quote, QuoteCandidate, QuoteRequirements, Reservation,
)
from recovery.services import orders, release
from recovery.tests.m34_support import Journey
from recovery.tests.test_migration_reversal import columns, leaf, migrate_to, tables


class Migration0021Reverse(TransactionTestCase):
    def test_reverse_is_refused_with_data_and_works_without(self):
        self.assertEqual(connection.settings_dict["NAME"], DISPOSABLE_TEST_DB_NAME)
        head = leaf()[1]
        # Pickup and no verified address (integrity cycle): 0022's own reverse guard is tested separately.
        j = Journey(address=False)
        quote = j.offer(fulfilment="pickup", destination_pin=None)
        orders.confirm_order(j.deal.pk, offer_ref=quote.reference, customer_event_ref=j.accept(quote).reference,
                             now=j.t + timedelta(minutes=10))
        try:
            # Corrected (release closure): 0023's reverse guard is now the first to refuse (it protects the
            # confirmed brief and the acceptance evidence); 0021's own guard is still exercised below.
            with self.assertRaisesRegex(RuntimeError, r"0023 reverse: 1 confirmed requirement brief\(s\), 1 order"):
                migrate_to("0020_stop_screening")
            from recovery.models import QuoteRequirements as QR

            QR.objects.update(status="proposed", confirmed_event=None, confirmed_at=None)
            Order.objects.update(evidence_version=0)
            with self.assertRaisesRegex(RuntimeError, r"0021 reverse: .*1 order\(s\).*1 confirmed deal\(s\)"):
                migrate_to("0020_stop_screening")  # 0023 and 0022 (no new-table rows) unapply; 0021 refuses
            self.assertIn("recovery_order", tables())  # nothing of 0021 was dropped
            migrate_to(head)  # 0022 re-applies: the stock still matches the active reservation
            self.assertEqual(Order.objects.count(), 1)
            # Cleanup through the services (integrity cycle: holds are released, never overwritten).
            release.release_reservation(Order.objects.get().pk, actor="test", reason="migration test", now=j.t)
            Reservation.objects.all().delete()
            Order.objects.all().delete()
            Deal.objects.filter(pk=j.deal.pk).update(status="issued", closed_at=None)
            Quote.objects.filter(kind="revised").delete()
            QuoteCandidate.objects.all().delete()
            QuoteRequirements.objects.all().delete()
            migrate_to("0020_stop_screening")
            self.assertNotIn("recovery_order", tables())
            self.assertNotIn("status", columns("recovery_quote"))
        finally:
            migrate_to(head)
        self.assertIn("recovery_order", tables())
        self.assertIn("status", columns("recovery_quote"))


class Migration0022Reverse(TransactionTestCase):
    def test_reverse_is_refused_with_new_records_and_drops_the_inventory_triggers(self):
        from recovery.models import DeliveryAddress
        from recovery.tests.test_migration_reversal import function_source

        head = leaf()[1]
        j = Journey()  # records a verified delivery address
        self.assertIsNotNone(function_source("inventory_holds_dealrescue_check"))
        try:
            with self.assertRaisesRegex(RuntimeError, r"0022 reverse: 1 DeliveryAddress"):
                migrate_to("0021_quotes_orders_reservations")
            self.assertIn("recovery_deliveryaddress", tables())
            DeliveryAddress.objects.all().delete()
            migrate_to("0021_quotes_orders_reservations")
            self.assertNotIn("recovery_deliveryaddress", tables())
            self.assertIsNone(function_source("inventory_holds_dealrescue_check"))
        finally:
            migrate_to(head)
        self.assertIsNotNone(function_source("inventory_holds_dealrescue_check"))

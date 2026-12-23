"""Stage 2 customer authority: each defect reproduced through the supported
entry points (find_alternatives, record_verified_requirements, confirm_order)
against real PostgreSQL. Written and run RED against e9080f5 before any
production change; tests that pass there are labelled CONTROL.
"""
from datetime import timedelta

from django.test import TestCase

from recovery.models import (
    Deal, DealStatus, DeliveryZone, EscalationCase, Order, Product, QuoteCandidate, QuoteRequirements, SimulatedMessage,
)
from recovery.services import delivery, quoting, terms
from recovery.tests.m34_support import DEMO_REQ, Journey, RUPEE, verify_address
from recovery.tests.test_release_closure import confirm, refused


def req(**override):
    return {k: v for k, v in dict(DEMO_REQ, **override).items() if v is not None}


def propose(j, offset=0, **override):
    event = j.say("It is too expensive for me", j.t + timedelta(seconds=offset))
    return quoting.find_alternatives(j.deal.pk, requirements=req(**override), source_event_ref=event.reference,
                                     now=j.t + timedelta(seconds=offset), transport=j.transport)


def reply_confirm(j, brief_ref, offset, **override):
    event = j.say("CONFIRM %s" % brief_ref, j.t + timedelta(seconds=offset))
    return quoting.find_alternatives(j.deal.pk, requirements=req(**override), source_event_ref=event.reference,
                                     now=j.t + timedelta(seconds=offset + 1), transport=j.transport)


def move_address(j, text="SYNTHETIC test address, other flat in the same PIN"):
    return delivery.verify_address(j.cid, address_text=text, pin_code="999001", verified_by="test-staff",
                                   evidence_ref="TEST-ONLY phone call")


def bodies():
    return " ".join(SimulatedMessage.objects.values_list("body", flat=True))


# --- 1. requirement authority and address binding ---------------------------------------
class UnconfirmedProposal(TestCase):
    def test_s1a_unsupported_delivery_proposal_does_not_escalate_or_block_the_deal(self):
        j = Journey(address=False)
        verify_address(j.cid, pin="999002")  # staff-verified address in a disabled delivery zone
        self.assertFalse(DeliveryZone.objects.get(pin_code="999002").enabled)
        code, data = propose(j, destination_pin="999002")
        self.assertEqual(code, "DELIVERY_UNSUPPORTED")
        self.assertEqual(data["candidates"], [])
        self.assertEqual(EscalationCase.objects.count(), 0, "a model proposal blocked the deal")
        self.assertEqual(Deal.objects.get(pk=j.deal.pk).status, DealStatus.RECOVERY_ACTIVE)
        self.assertNotIn("999002", bodies(), "unsupported delivery was promised to the customer")
        self.assertEqual(QuoteRequirements.objects.filter(status="confirmed").count(), 0)

    def test_s1a_staff_recorded_unsupported_delivery_is_not_promised_either(self):
        j = Journey(address=False)
        verify_address(j.cid, pin="999002")
        event = j.say("please deliver to my address")
        brief = quoting.record_verified_requirements(
            j.deal.pk, requirements=req(destination_pin="999002"), source_event_ref=event.reference,
            authorized_by="staff-a", now=j.t, transport=j.transport)
        self.assertIsNone(brief.presented_message_id)
        self.assertNotIn("999002", bodies())

    def test_control_supported_delivery_proposal_is_presented_and_waits_for_confirmation(self):
        j = Journey()
        code, data = propose(j)
        self.assertEqual((code, data["presented"], data["candidates"]), ("REQUIREMENTS_UNCONFIRMED", True, []))
        self.assertEqual(QuoteCandidate.objects.count(), 0)
        self.assertEqual(EscalationCase.objects.count(), 0)


class AddressBinding(TestCase):
    def test_s1b_address_changed_after_the_brief_was_shown_needs_a_fresh_brief(self):
        j = Journey()
        code, shown = propose(j)
        self.assertIn("block 999001", bodies())
        move_address(j)
        code, data = reply_confirm(j, shown["brief_ref"], 10)
        self.assertEqual(code, "REQUIREMENTS_UNCONFIRMED", "confirming address A authorized address B")
        self.assertNotEqual(data["brief_ref"], shown["brief_ref"])
        self.assertEqual(QuoteCandidate.objects.count(), 0)
        self.assertEqual(QuoteRequirements.objects.filter(status="confirmed").count(), 0)
        self.assertIn("other flat in the same PIN", bodies())
        # the fresh brief, genuinely confirmed, authorizes the new address
        code, data = reply_confirm(j, data["brief_ref"], 30)
        self.assertEqual(code, "OK")
        self.assertEqual(QuoteCandidate.objects.first().delivery_address.address_text,
                         "SYNTHETIC test address, other flat in the same PIN")

    def test_s1b_confirmed_brief_does_not_authorize_a_search_after_the_address_changed(self):
        j = Journey()
        code, shown = propose(j)
        code, data = reply_confirm(j, shown["brief_ref"], 10)
        self.assertEqual(code, "OK")
        move_address(j)
        event = j.say("show me options again", j.t + timedelta(seconds=40))
        code, data = quoting.find_alternatives(j.deal.pk, requirements=req(), source_event_ref=event.reference,
                                               now=j.t + timedelta(seconds=41), transport=j.transport)
        self.assertEqual(code, "REQUIREMENTS_UNCONFIRMED")
        self.assertNotEqual(data["brief_ref"], shown["brief_ref"])

    def test_control_unchanged_address_confirms_and_searches(self):
        j = Journey()
        code, shown = propose(j)
        code, data = reply_confirm(j, shown["brief_ref"], 10)
        self.assertEqual((code, data["candidates"][0]["total_payable_paise"]), ("OK", 53_750 * RUPEE))


# --- 2. mandatory-item retention ---------------------------------------------------------
class MandatoryRetention(TestCase):
    def test_s2_non_optional_monitor_cannot_be_removed_by_a_customer_permission(self):
        for override in ({"permitted_removals": ["MON-1"]}, {"remove_items": ["MON-1"]}, {"owned_roles": ["monitor"]}):
            with self.subTest(override=override):
                j = Journey()
                Product.objects.filter(sku="MON-1").update(is_optional=False)
                code, data = j.find(**override)
                self.assertEqual(code, "NEED_CLARIFICATION")
                self.assertEqual(QuoteCandidate.objects.count(), 0)

    def test_s2_non_optional_monitor_stays_in_every_candidate(self):
        j = Journey()
        Product.objects.filter(sku="MON-1").update(is_optional=False)
        code, data = j.find(permitted_removals=None, budget_paise=80_000 * RUPEE)
        self.assertEqual(code, "OK")
        for cand in data["candidates"]:
            self.assertIn("MON-1", [l["sku"] for l in cand["lines"]])

    def test_control_optional_monitor_removal_in_the_approved_scenario(self):
        j = Journey()
        code, data = j.find()
        self.assertEqual((code, data["candidates"][0]["total_payable_paise"]), ("OK", 53_750 * RUPEE))
        self.assertNotIn("MON-1", [l["sku"] for l in data["candidates"][0]["lines"]])

    def test_s2_final_validation_refuses_a_version_missing_an_unauthorized_item(self):
        j = Journey()
        quote = j.offer()
        event = j.accept(quote)
        brief = terms.latest_confirmed(j.deal)
        QuoteRequirements.objects.filter(pk=brief.pk).update(data=dict(brief.data, permitted_removals=[]))
        exc = refused(lambda: confirm(j, quote, event))
        self.assertEqual(exc.code, "OFFER_EXPIRED_OR_SUPERSEDED")
        self.assertIn("retained", exc.data["unmet"])
        self.assertEqual(Order.objects.count(), 0)

    def test_control_authorized_optional_removal_confirms(self):
        j = Journey()
        quote = j.offer()
        code, data = confirm(j, quote, j.accept(quote))
        self.assertEqual(code, "CONFIRMED")
        self.assertEqual(Order.objects.get().total_payable_paise, 53_750 * RUPEE)


# --- 3. legacy requirement records -------------------------------------------------------
class LegacyRecords(TestCase):
    def test_s3_legacy_record_without_a_reference_does_not_block_a_referenced_proposal(self):
        j = Journey()
        event = j.say("hello")
        data, _missing = quoting.normalize_requirements(req())
        legacy = QuoteRequirements.objects.create(deal=j.deal, revision=1, data=data, source_event=event,
                                                  created_at=j.t, status="proposed", reference=None)
        code, shown = propose(j, 5)
        self.assertEqual((code, shown["presented"]), ("REQUIREMENTS_UNCONFIRMED", True))
        self.assertTrue(shown["brief_ref"])
        self.assertGreater(shown["requirements_revision"], 1)
        code, data = reply_confirm(j, shown["brief_ref"], 20)
        self.assertEqual(code, "OK")
        legacy.refresh_from_db()
        self.assertEqual((legacy.status, legacy.reference, legacy.confirmed_event_id), ("proposed", None, None))
        self.assertEqual(QuoteRequirements.objects.filter(status="confirmed").count(), 1)

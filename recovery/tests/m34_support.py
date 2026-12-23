"""Shared TEST-ONLY fixtures for the M3/M4 tests.

Compatibility evidence here is synthetic and labelled TEST-ONLY (the seed
never verifies anything). Expected amounts in the tests are derived by hand
from the fixture prices (paise), never from production helpers:

  CPU-A1 20,000  MB-A1 10,000  RAM-16 9,000  SSD-1T 8,000  PSU-1 6,000
  CASE-1 4,500   MON-1 7,500   CPU-B1 17,500 MB-B1 11,000  SSD-512 5,500
  RAM-8 4,500    (tax-inclusive rupees; the delivery service is 250)
"""
import json
from datetime import timedelta

from django.test import Client

from recovery import seeding
from recovery.models import CompatibilityConfiguration, Inventory, Product, Quote, SimulatedConversation
from recovery.providers.simulated import SimulatedTransport
from recovery.services import dispatch, presentation, quoting, stop_intent
from recovery.tests.helpers import DAY, M2_NOW, m2_deal, mark_verified_for_test

SIM = "TEST-ONLY-simulator-secret-0123456789"
CORE = ("PSU-1", "CASE-1")
CONFIGS = {
    "A": ("CPU-A1", "MB-A1", "RAM-16", "SSD-1T"),
    "A512": ("CPU-A1", "MB-A1", "RAM-16", "SSD-512"),
    "B": ("CPU-B1", "MB-B1", "RAM-16", "SSD-512"),
    "B8": ("CPU-B1", "MB-B1", "RAM-8", "SSD-512"),
}
RUPEE = 100  # paise
TOTAL = {  # hand-derived delivered totals (paise) for the demo brief
    "A": 57_750 * RUPEE, "A512": 55_250 * RUPEE, "B": 53_750 * RUPEE, "B8": 49_250 * RUPEE,
}
DEMO_REQ = {"fulfilment": "delivery", "destination_pin": "999001", "budget_paise": 54_000 * RUPEE,
            "min_ram_gb": 16, "permitted_removals": ["MON-1"]}


def config_key(name):
    return CompatibilityConfiguration.build_canonical_key([(s, 1) for s in CONFIGS[name] + CORE])


def ensure_catalogue(verify=("A", "A512", "B", "B8")):
    if not Product.objects.filter(sku="CPU-A1").exists():
        seeding.load_all()
    for name in verify:
        cfg = CompatibilityConfiguration.objects.get(canonical_key=config_key(name))
        if cfg.status != "verified":
            mark_verified_for_test(cfg)


def stock(sku, on_hand=None, reserved=None):
    """Set a SKU's physical stock through the guarded inventory service.
    ``reserved`` is refused: holds belong to orders (integrity cycle, I1).
    To make units unavailable, lower ``on_hand`` (stock sold or lost)."""
    from recovery.services import inventory

    if reserved is not None:
        raise AssertionError("reservations are created only by confirmed orders; lower on_hand instead")
    return inventory.set_on_hand(sku, on_hand, actor="test-staff", reason="TEST-ONLY stock count")


class Journey:
    """A synthetic customer whose original quotation has been recovered by the
    M2 worker, ready for M3/M4 steps. All timestamps are explicit."""

    def __init__(self, phone=None, verify=("A", "A512", "B", "B8"), base=M2_NOW, address=True, real_clock=False):
        """``base`` is the worker's clock. Journeys driven through the HTTP
        functions (which read the real clock) pass ``real_clock=True``: their
        customer messages are then stamped with the real time too."""
        if real_clock:
            from django.utils import timezone

            base = timezone.now()
        self.real_clock = real_clock
        ensure_catalogue(verify)
        self.deal = m2_deal(base - DAY, phone=phone)
        self.transport = SimulatedTransport()
        dispatch.run_cycle(transport=self.transport, now=base)
        self.conv = SimulatedConversation.objects.get(deal=self.deal)
        self.cid = self.deal.customer_id
        self._t = base + timedelta(hours=1)
        self.n = 0
        if address:
            verify_address(self.cid)

    @property
    def t(self):
        if self.real_clock:
            from django.utils import timezone

            return timezone.now()
        return self._t


    def say(self, text, now=None, author="customer"):
        self.n += 1
        return stop_intent.receive_inbound(self.conv, reference="J%d-%d-%s" % (self.deal.pk, self.n, author[:1]),
                                           author=author, text=text, now=now or self.t)

    def find(self, now=None, verified=False, **override):
        """Search through the supported customer-authority path (release
        closure §1): the model hint is proposed as a brief, the customer
        replies CONFIRM <brief>, and the call with that confirmation runs the
        search. A proposal that relaxes the confirmed requirements is confirmed
        only with ``verified=True`` (the customer explicitly confirms the
        relaxation); otherwise its REQUIREMENT_CHANGE_UNVERIFIED is returned."""
        req = dict(DEMO_REQ, **override)
        req = {k: v for k, v in req.items() if v is not None}
        base = None if self.real_clock else (now or self.t)
        event = self.say("It is too expensive for me", now)
        code, data = quoting.find_alternatives(self.deal.pk, requirements=req, source_event_ref=event.reference,
                                               now=base, transport=self.transport)
        if (code == "REQUIREMENTS_UNCONFIRMED" or (verified and code == "REQUIREMENT_CHANGE_UNVERIFIED")) \
                and data.get("presented"):
            later = None if self.real_clock else base + timedelta(seconds=1)
            ok = self.say("CONFIRM %s" % data["brief_ref"], later)
            code, data = quoting.find_alternatives(self.deal.pk, requirements=req, source_event_ref=ok.reference,
                                                   now=None if self.real_clock else base + timedelta(seconds=2),
                                                   transport=self.transport)
        return code, data

    def offer(self, now=None, rank=0, **override):
        """Search, prepare and present the ranked candidate; returns the Quote."""
        code, data = self.find(now, **override)
        assert code == "OK", (code, data)
        when = None if self.real_clock else (now or self.t)
        _code, quote = quoting.create_revised_quote(self.deal.pk, candidate_ref=data["candidates"][rank]["candidate_ref"],
                                                    now=when)
        code, quote = presentation.present_quote(quote.pk, transport=self.transport, now=when)
        assert code == "OK", code
        return Quote.objects.get(pk=quote.pk)

    def accept(self, quote, now=None, text=None):
        if self.real_clock:
            return self.say(text or "CONFIRM %s" % quote.reference, now)
        return self.say(text or "CONFIRM %s" % quote.reference, now or self.t + timedelta(minutes=5))

    def api(self, name, payload, secret=SIM, conv=None):
        return Client().post("/api/v1/kipps/%s" % name, data=json.dumps(payload), content_type="application/json",
                             HTTP_AUTHORIZATION="Bearer %s" % secret,
                             HTTP_X_DEALRESCUE_SIMULATED_CONVERSATION=(conv or self.conv).reference)


def verify_address(customer_id, pin="999001"):
    """Staff-verified SYNTHETIC delivery address (integrity cycle, F20). A
    no-op before the address model exists (the RED run)."""
    from recovery import models

    if hasattr(models, "DeliveryAddress"):
        from recovery.services import delivery

        return delivery.verify_address(customer_id, address_text="SYNTHETIC test address, block %s" % pin,
                                       pin_code=pin, verified_by="test-staff", evidence_ref="TEST-ONLY phone call")

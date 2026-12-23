"""Database-backed recovery worker.

Runs independently of inbound messages and dashboard actions. Each cycle:
mark stale in-flight sends uncertain, reconcile, expire, claim/authorize due
deals, then send authorized attempts outside any transaction. Safe to run
several copies and to kill at any point: state is durable and an ambiguous
send is never repeated.
"""
import json
import signal
import time

from django.conf import settings
from django.core.management.base import BaseCommand

from recovery.providers import get_transport
from recovery.services import dispatch, kipps_contacts


class Command(BaseCommand):
    help = "Process due recoveries (simulated transport while live mode is disabled)."

    def add_arguments(self, parser):
        parser.add_argument("--once", action="store_true", help="Run a single cycle and exit.")
        parser.add_argument("--max-cycles", type=int, default=0, help="Stop after N cycles (0 = run forever).")
        parser.add_argument("--interval", type=float, default=None,
                            help="Seconds between cycles (default from settings: 60, or 5 in demo).")

    def handle(self, *args, **options):
        interval = options["interval"] or settings.RECOVERY["SCAN_INTERVAL_SECONDS"]
        max_cycles = 1 if options["once"] else options["max_cycles"]
        transport = get_transport()
        stop = {"flag": False}

        def request_stop(signum, frame):
            stop["flag"] = True

        signal.signal(signal.SIGTERM, request_stop)
        signal.signal(signal.SIGINT, request_stop)
        cycles = 0
        while not stop["flag"]:
            summary = dispatch.run_cycle(transport=transport)
            contacts_sync = kipps_contacts.process_pending_contact_syncs()
            cycles += 1
            self.stdout.write(json.dumps(dict(summary, contacts_sync=contacts_sync, cycle=cycles,
                                              transport=transport.name,
                                              simulated=transport.is_simulated), sort_keys=True, default=str))
            self.stdout.flush()
            if max_cycles and cycles >= max_cycles:
                break
            slept = 0.0
            while slept < interval and not stop["flag"]:
                time.sleep(min(0.5, interval - slept))
                slept += 0.5

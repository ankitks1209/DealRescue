"""Non-destructive loader for the genuine (is_synthetic=False) cross-platform
AMD AM4 + Intel LGA1700 hardware catalogue (Stage 7.5).

Refuses destructive updates: existing products, inventory counts/reservations,
and verified configurations are never overwritten. Supports ``--dry-run`` to
inspect exact GST-recalculated prices and OEM provenance before any DB write.
"""
import json

from django.core.management.base import BaseCommand

from recovery.live_catalogue import load_genuine_catalogue, preview_genuine_catalogue


class Command(BaseCommand):
    help = "Non-destructively load the OEM-sourced genuine (is_synthetic=False) AMD + Intel PC catalogue."

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Print exact GST-recalculated retail prices and configurations without writing to PostgreSQL.",
        )
        parser.add_argument(
            "--verified-by",
            default="retailer-tech-lead",
            help="Non-synthetic verifier identity recorded on newly verified configurations.",
        )

    def handle(self, *args, **options):
        if options["dry_run"]:
            self.stdout.write(json.dumps(preview_genuine_catalogue(), indent=2))
            return
        summary = load_genuine_catalogue(verified_by=options["verified_by"])
        self.stdout.write(json.dumps(summary, indent=2, sort_keys=True))

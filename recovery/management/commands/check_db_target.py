import json

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import connection

from recovery import db_guard


class Command(BaseCommand):
    help = "Verify and print the redacted identity of the connected database target."

    def handle(self, *args, **options):
        identity = db_guard.fetch_identity(connection)
        problems = db_guard.evaluate_identity(identity, settings.DEALRESCUE_EXPECTED)
        identity["cluster_id"] = "match" if not any("cluster" in p for p in problems) else "MISMATCH"
        report = {"env": settings.DEALRESCUE_ENV, "identity": identity, "problems": problems,
                  "verdict": "PASS" if not problems else "FAIL"}
        self.stdout.write(json.dumps(report, indent=2, sort_keys=True))
        if problems:
            raise CommandError("database target verification failed")

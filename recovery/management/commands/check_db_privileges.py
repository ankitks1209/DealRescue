"""Read-only effective-privilege report for the connected database.

Uses only catalog functions (has_*_privilege, pg_has_role, ownership); it
never attempts a restricted operation, so it is safe on permanent databases.
Exit status is non-zero if the runtime contract (recovery.privileges) does
not hold. Maintenance applies the same check before committing an ownership
transfer.
"""
import json

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import connection

from recovery.privileges import privilege_problems, privilege_report


class Command(BaseCommand):
    help = "Report effective runtime/owner privileges (read-only) and fail on violations."

    def handle(self, *args, **options):
        runtime, owner = settings.DEALRESCUE_RUNTIME_ROLE, settings.DEALRESCUE_OWNER_ROLE
        with connection.cursor() as cur:
            facts = privilege_report(cur, runtime, owner)
        problems = privilege_problems(facts, runtime, owner)
        tables = facts.pop("tables")
        sequences = facts.pop("sequences")
        report = dict(facts, runtime=runtime, tables=len(tables), sequences=len(sequences),
                      table_owners=sorted({t[1] for t in tables}),
                      runtime_truncate_any=any(t[6] for t in tables), runtime_trigger_any=any(t[7] for t in tables),
                      problems=problems, verdict="PASS" if not problems else "FAIL")
        self.stdout.write(json.dumps(report, indent=2, sort_keys=True))
        if problems:
            raise CommandError("privilege verification failed")

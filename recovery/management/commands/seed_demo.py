import json

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError, connection, transaction

from recovery import db_guard, seeding


class _DigestFailed(Exception):
    def __init__(self, cause):
        super().__init__(str(cause))
        self.cause = cause


class Command(BaseCommand):
    help = (
        "Load the deterministic SYNTHETIC catalogue/policy/scenario fixtures. "
        "Runs only with DEALRESCUE_ENV=demo against the verified demo database. "
        "With --reset, deletion and replacement loading are one transaction: "
        "any failure leaves the previous data untouched."
    )

    def add_arguments(self, parser):
        parser.add_argument("--reset", action="store_true",
                            help="Delete seed-managed rows first (demo database only).")
        parser.add_argument("--force-discard-evidence", action="store_true",
                            help="Allow --reset even if verified compatibility evidence exists.")

    def handle(self, *args, **options):
        if settings.DEALRESCUE_ENV != "demo":
            raise CommandError(
                "seed_demo runs only with DEALRESCUE_ENV=demo (current: %s)." % settings.DEALRESCUE_ENV
            )
        identity = db_guard.check_connection(connection)  # fail closed
        if options["reset"]:
            db_guard.assert_destructive_allowed(identity, settings.DEALRESCUE_EXPECTED)
        try:
            with transaction.atomic():
                if options["reset"]:
                    seeding.reset_and_reload(force_discard_evidence=options["force_discard_evidence"])
                else:
                    seeding.load_all()
                # The digest is part of the result: compute it before COMMIT so
                # a digest failure rolls back instead of reporting a failure
                # for changes that were already committed.
                try:
                    digest = seeding.snapshot()
                except Exception as exc:  # noqa: BLE001 - any failure must roll back
                    raise _DigestFailed(exc) from exc
        except seeding.SeedError as exc:
            raise CommandError("Seed rejected (%s); no changes were committed." % exc)
        except DatabaseError as exc:
            raise CommandError(
                "Seed failed in the database (%s); no changes were committed."
                % exc.__class__.__name__
            )
        except _DigestFailed as exc:
            raise CommandError(
                "Seed digest failed (%s); no changes were committed." % exc.cause.__class__.__name__
            )
        self.stdout.write(json.dumps(digest, sort_keys=True))

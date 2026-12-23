"""Overrides Django's ``testserver``, which is unsupported in DealRescue.

The core command creates a test database outside the test runner and serves
it. Even if this override were bypassed, the guarded database backend would
still refuse any non-designated database.
"""
import sys

from django.core.management.base import BaseCommand, CommandError

MESSAGE = (
    "testserver is disabled for DealRescue: it creates a test database outside "
    "the guarded test runner. Use 'manage.py test' (DEALRESCUE_ENV=test)."
)


class Command(BaseCommand):
    help = MESSAGE

    def run_from_argv(self, argv):
        # Refuse before argument parsing so no option combination can proceed.
        sys.stderr.write("CommandError: %s\n" % MESSAGE)
        sys.exit(1)

    def handle(self, *args, **options):
        raise CommandError(MESSAGE)

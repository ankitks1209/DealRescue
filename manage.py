#!/usr/bin/env python
"""Django command-line utility for DealRescue."""
import os
import sys


def main():
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
    from django.conf import settings
    from django.core.management import execute_from_command_line

    # Evaluate settings before dispatch. Django tolerates a settings error for
    # some commands (e.g. shell) and would continue unconfigured; DealRescue
    # fails closed for every command instead.
    settings.DATABASES  # noqa: B018 - raises ImproperlyConfigured on any refusal
    execute_from_command_line(sys.argv)


if __name__ == "__main__":
    main()

"""Shared validation of externally supplied record references.

Every reference that arrives from an integration caller (a conversation
reference header, a customer event reference) is checked here before it is
used in any database lookup. The contract is the one the application itself
generates (``SIM-CONV-<hex>``, ``SIM-CONV-<hex>-IN-<n>``): 1-48 ASCII letters,
digits, '.', '_', ':' or '-', starting with a letter or digit. That excludes,
by construction, NUL and other control characters, isolated surrogates and
any other non-ASCII text, whitespace, and values longer than the columns
(max_length=48), so a lookup can never raise a database or encoding error.
"""
import re

REFERENCE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,47}", re.ASCII)


def valid_reference(value):
    """The reference if it meets the contract, else None (never raises)."""
    if type(value) is not str or not REFERENCE_RE.fullmatch(value):
        return None
    return value

"""Guarded compatibility verification and revocation (M1-G5).

Both services lock the configuration row (SELECT ... FOR UPDATE) under READ
COMMITTED, check the caller's precondition against the locked row (the
revision, and for verification optionally the status, the caller's form was
based on), write, and record a BusinessEvent in the same transaction. A
caller working from a stale view gets VerificationConflict and nothing is
written. The database triggers (migration 0016) enforce the same revision
rules for every other client.
"""
from django.db import connection, transaction
from django.utils import timezone

from ..models import CompatibilityConfiguration, ConfigStatus
from ._hooks import checkpoint
from .events import record_event


class VerificationConflict(Exception):
    """The configuration changed since the caller read it."""


def _require_read_committed():
    with connection.cursor() as cur:
        cur.execute("SELECT current_setting('transaction_isolation')")
        level = cur.fetchone()[0]
    if level != "read committed":
        raise VerificationConflict("verification services require READ COMMITTED (current: %s)" % level)


def _locked(config_id):
    _require_read_committed()
    cfg = CompatibilityConfiguration.objects.select_for_update().get(pk=config_id)
    checkpoint("verification.locked")
    return cfg


def verify_configuration(config_id, *, expected_previous_revision, evidence_reference, evidence_revision, verified_by,
                         coverage, verified_component_fingerprint, verified_at=None, source="staff",
                         expected_previous_status=None):
    """Record retailer verification evidence. ``expected_previous_revision``
    is the revision the caller saw (None for a never-verified row);
    ``evidence_revision`` must be higher than the stored revision."""
    now = verified_at or timezone.now()
    with transaction.atomic():
        cfg = _locked(config_id)
        if cfg.evidence_revision != expected_previous_revision:
            raise VerificationConflict("configuration %s is at evidence revision %s, not the expected %s"
                                       % (cfg.pk, cfg.evidence_revision, expected_previous_revision))
        if expected_previous_status is not None and cfg.status != expected_previous_status:
            raise VerificationConflict("configuration %s is %s, not the expected %s"
                                       % (cfg.pk, cfg.status, expected_previous_status))
        if not isinstance(evidence_revision, int) or evidence_revision <= (cfg.evidence_revision or 0):
            raise VerificationConflict("evidence_revision %r must be higher than the stored %s"
                                       % (evidence_revision, cfg.evidence_revision))
        previous = (cfg.status, cfg.evidence_revision)
        cfg.status = ConfigStatus.VERIFIED
        cfg.evidence_reference, cfg.evidence_revision = evidence_reference, evidence_revision
        cfg.verified_by, cfg.verified_at, cfg.coverage = verified_by, now, coverage
        cfg.verified_component_key = cfg.canonical_key
        cfg.verified_component_fingerprint = verified_component_fingerprint
        cfg.full_clean()  # Python mirror first: clear messages; the triggers decide
        cfg.save()
        record_event("compatibility.verified", source=source, now=now, detail={
            "configuration": cfg.pk, "canonical_key": cfg.canonical_key, "evidence_revision": evidence_revision,
            "previous_status": previous[0], "previous_revision": previous[1], "verified_by": verified_by})
    return cfg


def revoke_configuration(config_id, *, expected_revision, actor, reason="", now=None, source="staff"):
    """Revoke a verified configuration. The evidence and its revision are
    kept, so any later re-verification must use a higher revision."""
    now = now or timezone.now()
    with transaction.atomic():
        cfg = _locked(config_id)
        if cfg.status != ConfigStatus.VERIFIED:
            raise VerificationConflict("configuration %s is %s, not verified" % (cfg.pk, cfg.status))
        if cfg.evidence_revision != expected_revision:
            raise VerificationConflict("configuration %s is at evidence revision %s, not the expected %s"
                                       % (cfg.pk, cfg.evidence_revision, expected_revision))
        cfg.status = ConfigStatus.UNVERIFIED
        cfg.save(update_fields=["status"])
        record_event("compatibility.revoked", source=source, now=now, detail={
            "configuration": cfg.pk, "canonical_key": cfg.canonical_key, "evidence_revision": cfg.evidence_revision,
            "actor": actor, "reason": reason})
    return cfg

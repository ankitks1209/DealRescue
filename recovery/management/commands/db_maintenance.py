"""Privileged maintenance entrypoint (cluster superuser over the project socket).

Runs as a runtime-mode Django process (no owner credentials are loaded); the
privileged connection is made by recovery.maintenance with peer
authentication as the invoking OS user, after identity verification.

  identity <db>                 verify and print the maintenance identity of <db>
  snapshot                      print the digest of all non-target cluster state
  ownership <db>                print database/object/function owners
  backup <db>                   pg_dump -Fc to .local/backups (0700/0600)
  apply <db>                    scoped ownership transfer runtime -> owner
  rollback dealrescue_test_run  scoped ownership transfer owner -> runtime; refused for every
                                permanent database (their ownership is one-way, owner role)
  create-disposable [--template dealrescue_test] [--owner runtime|owner]
  drop-disposable
  restore-disposable <dump>     trusted test backup -> fresh disposable database (one guarded
                                transaction as the owner role, verified before and after COMMIT)
"""
import json

from django.core.management.base import BaseCommand, CommandError

from recovery import maintenance
from recovery.db_guard import DatabaseTargetError


class Command(BaseCommand):
    help = __doc__

    def add_arguments(self, parser):
        parser.add_argument("action", choices=["identity", "snapshot", "ownership", "backup", "apply", "rollback",
                                               "create-disposable", "drop-disposable", "restore-disposable",
                                               "data-digest"])
        parser.add_argument("target", nargs="?")
        parser.add_argument("--template")
        parser.add_argument("--owner", choices=["runtime", "owner"], default="owner")
        parser.add_argument("--label")

    def handle(self, *args, **o):
        action, target = o["action"], o["target"]
        runtime, owner = maintenance.roles()
        try:
            if action == "identity":
                with maintenance.connect_verified(self._need(target), allow_postgres=True) as conn:
                    identity = maintenance.db_guard.fetch_identity(conn)
                identity["cluster_id"] = "match"
                out = {"verdict": "PASS", "identity": identity}
            elif action == "snapshot":
                snap = maintenance.full_snapshot(target or "")
                out = {"non_target_digest": maintenance.digest(snap), "databases": sorted(snap["databases"])}
            elif action == "ownership":
                out = maintenance.ownership_report(self._need(target))
            elif action == "backup":
                path = maintenance.backup(self._need(target), label=o["label"])
                manifest = __import__("json").loads(maintenance.manifest_path(path).read_text())
                out = {"backup": str(path.relative_to(maintenance.backup_dir().parent.parent)),
                       "manifest": maintenance.manifest_path(path).name, "bytes": manifest["bytes"],
                       "sha256": manifest["sha256"], "source_db": manifest["source_db"],
                       "content_digest": manifest["digest"]["content_digest"],
                       "structure_digest": manifest["digest"]["structure_digest"]}
            elif action == "apply":
                out = maintenance.transfer_ownership(self._need(target), runtime, owner)
            elif action == "rollback":
                # Refused inside transfer_ownership for anything but the
                # disposable database in the test environment (M1-G1).
                out = maintenance.transfer_ownership(self._need(target), owner, runtime)
            elif action == "create-disposable":
                maintenance.create_disposable(template=o["template"], owner_role=owner if o["owner"] == "owner"
                                              else runtime)
                out = {"created": maintenance.DISPOSABLE_TEST_DB_NAME, "owner": o["owner"]}
            elif action == "drop-disposable":
                out = maintenance.drop_disposable()
            elif action == "data-digest":
                out = maintenance.data_digest(self._need(target))
            else:
                out = maintenance.restore_into_disposable(self._need(target))
        except (DatabaseTargetError, maintenance.MaintenanceError) as exc:
            raise CommandError(str(exc))
        self.stdout.write(json.dumps(out, indent=2, sort_keys=True, default=str))

    def _need(self, target):
        if not target:
            raise CommandError("a target database is required")
        return target

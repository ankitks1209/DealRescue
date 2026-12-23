"""Bounded CLI command for Kipps CMS/Contacts synchronization & follow-up
segmentation (Q5).

Safety guards:
- Default mode is --dry-run (computes authoritative projection locally; ZERO
  external network calls).
- --preflight-readonly performs read-only GET inspection only (zero writes).
- --execute-live strictly refuses in demo/test environments and requires either
  KIPPS_CONTACTS_SYNC_ENABLED=True or explicit --confirm-scoped-qualification
  for one named non-synthetic deal.
- Never sends WhatsApp messages and never modifies commercial records.
"""
import json

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from recovery.models import Deal
from recovery.providers.kipps_contacts import KippsContactsClient
from recovery.services import kipps_contacts


class Command(BaseCommand):
    help = "Dry-run, inspect, sync, or query Kipps CMS/Contacts for DealRescue (Q5)."

    def add_arguments(self, parser):
        parser.add_argument("--deal", help="Deal reference to inspect or sync (e.g. DEAL-LIVE-002).")
        parser.add_argument("--preflight-readonly", action="store_true",
                            help="Read-only GET check of existing Kipps contact, custom fields, and tags.")
        parser.add_argument("--execute-live", action="store_true",
                            help="Execute live Kipps Contacts PATCH for the named deal (strictly guarded).")
        parser.add_argument("--confirm-scoped-qualification", action="store_true",
                            help="Explicitly confirm single-deal scoped Q5 qualification when KIPPS_CONTACTS_SYNC_ENABLED is False.")
        parser.add_argument("--run-pending", action="store_true",
                            help="Run automated pending contact syncs (requires KIPPS_CONTACTS_SYNC_ENABLED=True).")
        parser.add_argument("--segment", choices=["stalled", "escalated", "order_pending"],
                            help="Query Kipps Contacts follow-up filter and revalidate locally.")

    def handle(self, *args, **options):
        if options["run_pending"]:
            out = kipps_contacts.process_pending_contact_syncs()
            self.stdout.write(json.dumps(out, indent=2))
            return

        if options["segment"]:
            if settings.DEALRESCUE_ENV in ("demo", "test"):
                raise CommandError("Live Contacts segment queries are forbidden in demo/test environments.")
            res = kipps_contacts.query_followup_segment(options["segment"])
            self.stdout.write(json.dumps(res, indent=2))
            return

        deal_ref = (options.get("deal") or "").strip()
        if not deal_ref:
            raise CommandError("Pass --deal <REFERENCE>, --segment <NAME>, or --run-pending.")

        deal = Deal.objects.select_related("customer").filter(reference=deal_ref).first()
        if deal is None:
            raise CommandError(f"Deal {deal_ref!r} not found.")

        proj = kipps_contacts.build_customer_projection(deal.customer)
        if proj is None:
            raise CommandError(f"No authoritative projection available for {deal_ref!r}.")

        if options["preflight_readonly"]:
            if settings.DEALRESCUE_ENV in ("demo", "test"):
                raise CommandError("Live Contacts preflight is forbidden in demo/test environments.")
            client = KippsContactsClient(allow_live=False)
            contact = client.find_contact_by_phone(deal.customer.phone_e164)
            cfs = client.list_custom_fields()
            tags = client.list_tags()
            existing_cf_names = {str(c.get("name") or "").strip().lower() for c in cfs if isinstance(c, dict)}
            existing_tag_names = {str(t.get("name") or "").strip() for t in tags if isinstance(t, dict)}
            out = {
                "mode": "preflight_readonly",
                "deal_ref": proj["deal"].reference,
                "masked_phone": deal.customer.masked_phone,
                "contact_found": contact is not None,
                "contact_id": str(contact.get("id")) if contact else None,
                "existing_contact_tags": [t.get("name") if isinstance(t, dict) else str(t) for t in (contact.get("tags") or [])] if contact else [],
                "existing_contact_custom_fields": dict(contact.get("custom_fields") or {}) if contact else {},
                "existing_assignee": contact.get("assignee") if contact else None,
                "custom_fields_to_create": [s["name"] for s in kipps_contacts.CUSTOM_FIELD_SPECS if s["name"].lower() not in existing_cf_names],
                "tags_to_create": [t for t in kipps_contacts.LIFECYCLE_TAGS if t not in existing_tag_names],
                "planned_tag": proj["tag"],
                "planned_custom_fields": proj["custom_fields"],
            }
            self.stdout.write(json.dumps(out, indent=2))
            return

        if options["execute_live"]:
            if settings.DEALRESCUE_ENV in ("demo", "test"):
                raise CommandError("Live Contacts sync is strictly forbidden in demo/test environments.")
            if deal.is_synthetic or deal.customer.is_synthetic:
                raise CommandError("Refusing live Kipps Contacts sync for synthetic customer/deal records.")
            allow_live = bool(options["confirm_scoped_qualification"])
            if not (getattr(settings, "KIPPS_CONTACTS_SYNC_ENABLED", False) or allow_live):
                raise CommandError(
                    "KIPPS_CONTACTS_SYNC_ENABLED is False; pass --confirm-scoped-qualification only when explicitly authorized."
                )
            client = KippsContactsClient(allow_live=allow_live)
            res = kipps_contacts.sync_deal_contact(deal.pk, client=client, source="staff")
            self.stdout.write(json.dumps(res, indent=2))
            return

        # Default: local dry-run (zero external network calls)
        self.stdout.write(json.dumps({
            "mode": "dry_run",
            "deal_ref": proj["deal"].reference,
            "masked_phone": deal.customer.masked_phone,
            "stage": proj["stage"],
            "tag": proj["tag"],
            "custom_fields": proj["custom_fields"],
            "state_hash": proj["state_hash"],
        }, indent=2))

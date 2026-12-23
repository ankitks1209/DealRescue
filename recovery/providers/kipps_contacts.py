"""Kipps CMS / Contacts REST API adapter (Q5).

Implements ONLY documented endpoints from the archived Kipps OpenAPI 3.0.3
specification (``kipps_schema.json``):
  - GET  /api/v1/contacts/contacts/              (paginated search / list)
  - GET  /api/v1/contacts/contacts/{id}/         (contact read-back)
  - PATCH /api/v1/contacts/contacts/{id}/        (scoped tags/custom_fields update)
  - GET  /api/v1/contacts/view-details/{phone}/  (phone metadata lookup)
  - GET/POST /api/v1/contacts/custom-fields/     (custom field discovery & creation)
  - GET/POST /api/v1/contacts/tags/              (tag discovery & creation)
  - POST /api/v1/contacts/filter/                (structured follow-up segmentation)

Safety boundaries:
- Strictly refuses external network calls inside any open PostgreSQL transaction.
- Strictly refuses live network calls in ``demo`` / ``test`` environments (unless
  an explicit mocked ``http_client`` + ``allow_in_test=True`` is injected by tests).
- Independent of ``LIVE_MODE_ENABLED`` (which governs WhatsApp messaging); gated
  separately by ``KIPPS_CONTACTS_SYNC_ENABLED`` or explicit scoped CLI authorization.
- Exact normalized phone matching; rejects ambiguous matches and never blindly
  creates duplicate contacts.
"""
import os

import httpx
from django.conf import settings
from django.db import connection

from ..services.kipps_evidence import normalize_phone
from .kipps import CONNECT_TIMEOUT, DEFAULT_BASE_URL, TOTAL_TIMEOUT, _read_local_kipps_env


class ContactsSyncDisabled(Exception):
    pass


class ContactsApiError(Exception):
    def __init__(self, message, *, status_code=None, error_code="provider_error"):
        super().__init__(message)
        self.status_code = status_code
        self.error_code = error_code


class AmbiguousContactMatch(ContactsApiError):
    def __init__(self, count):
        super().__init__(f"Ambiguous Kipps contact match ({count} contacts matched phone)",
                         error_code="ambiguous_contact_match")
        self.count = count


class ContactNotFound(ContactsApiError):
    def __init__(self):
        super().__init__("No existing Kipps contact matched normalized phone",
                         error_code="contact_not_found")


def _extract_contact_phones(contact):
    """Return normalized E.164 candidates from a Kipps Contact record."""
    out = set()
    raw_phone = normalize_phone(contact.get("phone_number"))
    if raw_phone:
        out.add(raw_phone)
    cc = str(contact.get("country_code") or "").strip()
    nat = str(contact.get("national_number") or "").strip()
    if cc and nat:
        combined = normalize_phone(f"{cc}{nat}")
        if combined:
            out.add(combined)
    return out


class KippsContactsClient:
    def __init__(self, *, api_key=None, org_id=None, base_url=DEFAULT_BASE_URL,
                 http_client=None, allow_live=False, allow_in_test=False):
        local = _read_local_kipps_env() if (api_key is None or org_id is None) else {}
        self.api_key = api_key or os.environ.get("KIPPS_API_KEY") or local.get("KIPPS_API_KEY", "")
        self.org_id = org_id or os.environ.get("KIPPS_ORG_ID") or local.get("KIPPS_ORG_ID", "")
        self.base_url = base_url.rstrip("/")
        self._http = http_client
        self._allow_live = bool(allow_live)
        self._allow_in_test = bool(allow_in_test)

    def _guard_network(self, *, write=False):
        if connection.in_atomic_block:
            raise RuntimeError("Kipps Contacts network calls are forbidden inside PostgreSQL transactions.")
        if self._http is not None and self._allow_in_test:
            if not self.api_key or not self.org_id:
                raise ContactsSyncDisabled("Kipps Contacts credentials incomplete.")
            return
        if settings.DEALRESCUE_ENV in ("demo", "test"):
            raise ContactsSyncDisabled(
                f"External Kipps Contacts calls are forbidden in DEALRESCUE_ENV={settings.DEALRESCUE_ENV!r}."
            )
        if write and not (getattr(settings, "KIPPS_CONTACTS_SYNC_ENABLED", False) or self._allow_live):
            raise ContactsSyncDisabled(
                "Kipps Contacts writes disabled (KIPPS_CONTACTS_SYNC_ENABLED is False)."
            )
        if not self.api_key or not self.org_id:
            raise ContactsSyncDisabled("Kipps Contacts API key or organization ID missing.")

    def _headers(self):
        return {
            "Authorization": f"Api-Key {self.api_key}",
            "X-Organization-ID": self.org_id,
            "Accept": "application/json",
            "Content-Type": "application/json",
        }

    def _request(self, method, path, *, params=None, json_body=None, write=False):
        self._guard_network(write=write)
        url = f"{self.base_url}{path}"
        if self._http is not None:
            client, should_close = self._http, False
        else:
            timeout = httpx.Timeout(TOTAL_TIMEOUT, connect=CONNECT_TIMEOUT)
            client, should_close = httpx.Client(timeout=timeout, follow_redirects=False), True
        try:
            resp = client.request(method, url, headers=self._headers(), params=params, json=json_body)
        except Exception as exc:  # noqa: BLE001
            raise ContactsApiError(
                f"Kipps Contacts transport error: {exc.__class__.__name__}",
                error_code="transport_error",
            ) from exc
        finally:
            if should_close:
                client.close()

        if resp.status_code >= 400:
            raise ContactsApiError(
                f"Kipps Contacts {method} {path} returned HTTP {resp.status_code}",
                status_code=resp.status_code,
                error_code=f"http_{resp.status_code}",
            )
        if not resp.content:
            return {}
        try:
            return resp.json()
        except ValueError as exc:
            raise ContactsApiError(
                f"Kipps Contacts {method} {path} returned invalid JSON",
                status_code=resp.status_code,
                error_code="invalid_json",
            ) from exc

    def list_contacts(self, *, search=None, page=1, page_size=50):
        params = {"page": page, "page_size": page_size}
        if search:
            params["search"] = search
        return self._request("GET", "/api/v1/contacts/contacts/", params=params, write=False)

    def find_contact_by_phone(self, phone_e164, *, max_pages=5):
        """Exact normalized E.164 phone match across existing Kipps contacts.
        Never creates duplicates; raises AmbiguousContactMatch if >1 match."""
        target = normalize_phone(phone_e164)
        if not target:
            raise ContactNotFound()
        digits = target.lstrip("+")
        # Search using the last 10 digits (covers both +91XXXXXXXXXX and national formats)
        query = digits[-10:] if len(digits) > 10 else digits
        matches_by_id = {}
        page = 1
        while page <= max_pages:
            data = self.list_contacts(search=query, page=page, page_size=50)
            results = data.get("results") if isinstance(data, dict) else (data if isinstance(data, list) else [])
            for item in results:
                if not isinstance(item, dict):
                    continue
                if target in _extract_contact_phones(item):
                    cid = str(item.get("id") or "")
                    if cid:
                        matches_by_id[cid] = item
            if not isinstance(data, dict) or not data.get("next"):
                break
            page += 1
        if not matches_by_id:
            return None
        if len(matches_by_id) > 1:
            raise AmbiguousContactMatch(len(matches_by_id))
        return next(iter(matches_by_id.values()))

    def get_contact(self, contact_id):
        return self._request("GET", f"/api/v1/contacts/contacts/{contact_id}/", write=False)

    def get_contact_details_by_phone(self, phone_e164):
        digits = normalize_phone(phone_e164).lstrip("+")
        return self._request("GET", f"/api/v1/contacts/view-details/{digits}/", write=False)

    def patch_contact(self, contact_id, *, tags=None, custom_fields=None):
        body = {}
        if tags is not None:
            body["tags"] = list(tags)
        if custom_fields is not None:
            body["custom_fields"] = dict(custom_fields)
        if not body:
            return self.get_contact(contact_id)
        return self._request("PATCH", f"/api/v1/contacts/contacts/{contact_id}/", json_body=body, write=True)

    def list_custom_fields(self):
        data = self._request("GET", "/api/v1/contacts/custom-fields/", write=False)
        if isinstance(data, dict) and "results" in data:
            return list(data["results"])
        return list(data) if isinstance(data, list) else []

    def create_custom_field(self, *, name, field_type, options=None):
        body = {"name": name, "type": field_type}
        if options is not None:
            body["options"] = options
        return self._request("POST", "/api/v1/contacts/custom-fields/", json_body=body, write=True)

    def ensure_custom_fields(self, specs):
        """Discover existing custom fields and create only missing ones."""
        existing = self.list_custom_fields()
        existing_names = {str(cf.get("name") or "").strip().lower() for cf in existing if isinstance(cf, dict)}
        created = []
        for spec in specs:
            name = spec["name"]
            if name.strip().lower() not in existing_names:
                created.append(self.create_custom_field(
                    name=name, field_type=spec["type"], options=spec.get("options"),
                ))
                existing_names.add(name.strip().lower())
        return {"existing_count": len(existing), "created": created}

    def list_tags(self):
        data = self._request("GET", "/api/v1/contacts/tags/", write=False)
        if isinstance(data, dict) and "results" in data:
            return list(data["results"])
        return list(data) if isinstance(data, list) else []

    def create_tag(self, *, name):
        return self._request("POST", "/api/v1/contacts/tags/", json_body={"name": name}, write=True)

    def ensure_tags(self, names):
        """Discover existing tags and create only missing DealRescue lifecycle tags."""
        existing = self.list_tags()
        existing_names = {str(t.get("name") or "").strip() for t in existing if isinstance(t, dict)}
        created = []
        for name in names:
            if name not in existing_names:
                created.append(self.create_tag(name=name))
                existing_names.add(name)
        return {"existing_count": len(existing), "created": created}

    def filter_contacts(self, *, tags=None, tag_logic="AND", filters=None,
                        filter_logic="AND", exclude_values=None, page=1, page_size=100):
        body = {
            "filters": list(filters or []),
            "filter_logic": filter_logic,
            "tags": list(tags or []),
            "tag_logic": tag_logic,
            "exclude_values": list(exclude_values or []),
        }
        return self._request(
            "POST", "/api/v1/contacts/filter/",
            params={"page": page, "page_size": page_size},
            json_body=body,
            write=False,
        )

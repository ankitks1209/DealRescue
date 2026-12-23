"""Kipps live WhatsApp transport adapter (Stage 7.2).

Fail-closed whenever ``LIVE_MODE_ENABLED`` is False or credentials are absent.
Implements ONLY endpoints observed in the official Kipps OpenAPI 3.0.3 schema
and verified during Q0/Q1:
  - POST /integrations/whatsapp-agent/send-template/
  - GET  /integrations/whatsapp-conversation-by-number/
Never treats HTTP 200 or ``delivery_status == "sent"`` as verified delivery.
"""
import os
import pathlib
from datetime import timedelta

import httpx
from django.conf import settings
from django.utils import timezone

from ..models import ProviderConversation, ProviderOutboundMessage
from ..services import qualification
from ..services.kipps_evidence import (
    DELIVERED_STATUSES, FAILED_STATUSES, normalize_phone, normalize_rendered_text, parse_kipps_timestamp,
    parse_run_conversation_scope,
)
from . import HandoffResult, LookupResult, ProviderUnavailable, SendResult, Transport

DEFAULT_BASE_URL = "https://backend.kipps.ai"
CONNECT_TIMEOUT = 3.0
TOTAL_TIMEOUT = 10.0


def _read_local_kipps_env():
    path = pathlib.Path(settings.BASE_DIR) / ".env.kipps.local"
    out = {}
    if path.is_file():
        for line in path.read_text().splitlines():
            s = line.strip()
            if s and not s.startswith("#") and "=" in s:
                k, _, v = s.partition("=")
                out[k.strip()] = v.strip().strip('"').strip("'")
    return out


class KippsTransport(Transport):
    name = "kipps"
    is_simulated = False

    def __init__(self, *, api_key=None, org_id=None, agent_uuid=None, business_number=None,
                 base_url=DEFAULT_BASE_URL, http_client=None):
        local = _read_local_kipps_env() if (api_key is None or org_id is None or agent_uuid is None) else {}
        self.api_key = api_key or os.environ.get("KIPPS_API_KEY") or local.get("KIPPS_API_KEY", "")
        self.org_id = org_id or os.environ.get("KIPPS_ORG_ID") or local.get("KIPPS_ORG_ID", "")
        self.agent_uuid = agent_uuid or os.environ.get("KIPPS_WHATSAPP_AGENT_UUID") or local.get("KIPPS_WHATSAPP_AGENT_UUID", "")
        self.business_number = normalize_phone(
            business_number or os.environ.get("KIPPS_WHATSAPP_NUMBER") or local.get("KIPPS_WHATSAPP_NUMBER", "")
        )
        self.base_url = base_url.rstrip("/")
        self._http = http_client

    def _require_live(self):
        if not settings.LIVE_MODE_ENABLED:
            raise ProviderUnavailable("Kipps live transport disabled (LIVE_MODE_ENABLED is False).")
        if not self.api_key or not self.org_id or not self.agent_uuid:
            raise ProviderUnavailable("Kipps live credentials/agent configuration incomplete.")

    def _headers(self):
        return {
            "Authorization": f"Api-Key {self.api_key}",
            "X-Organization-ID": self.org_id,
            "Accept": "application/json",
            "Content-Type": "application/json",
        }

    def _client(self):
        if self._http is not None:
            return self._http, False
        timeout = httpx.Timeout(TOTAL_TIMEOUT, connect=CONNECT_TIMEOUT)
        return httpx.Client(timeout=timeout, follow_redirects=False), True

    def fetch_conversations(self, agent_uuid=None, *, search=None, page_size=20):
        self._require_live()
        params = {"agent": agent_uuid or self.agent_uuid, "page": 1, "page_size": page_size}
        if search:
            params["search"] = search
        client, should_close = self._client()
        try:
            resp = client.get(
                f"{self.base_url}/integrations/whatsapp-conversation-by-number/",
                headers=self._headers(),
                params=params,
            )
            if resp.status_code != 200:
                raise RuntimeError(f"Kipps conversation fetch HTTP {resp.status_code}")
            return resp.json()
        finally:
            if should_close:
                client.close()

    def _resolve_or_bind_conversation(self, message, now):
        conv = ProviderConversation.objects.filter(deal_id=message.deal_id).first()
        if conv is not None:
            return conv
        run = qualification.active_run_for_deal(message.deal_id, now)
        if run is None:
            raise ProviderUnavailable("No ProviderConversation or open QualificationRun for deal %s." % message.deal_id)
        agent_uuid, expected_customer = parse_run_conversation_scope(run)
        expected_sender = normalize_phone(run.sender)
        to_e164 = normalize_phone(message.to_phone)
        if (run.provider_account != self.org_id or agent_uuid != self.agent_uuid
                or expected_customer != to_e164
                or (self.business_number and expected_sender != self.business_number)):
            raise ProviderUnavailable("QualificationRun scope does not match outbound recipient/agent.")
        conv, _ = ProviderConversation.objects.get_or_create(
            deal_id=message.deal_id,
            defaults={
                "provider": "kipps",
                "provider_account": run.provider_account,
                "agent_id": agent_uuid,
                "business_number": expected_sender,
                "customer_phone": expected_customer,
                "customer_id": message.customer_id,
                "created_at": now,
            },
        )
        return conv

    def _send_template(self, message):
        self._require_live()
        params = dict((message.meta or {}).get("parameters") or {})
        now = timezone.now()
        conv = self._resolve_or_bind_conversation(message, now)
        to_digits = normalize_phone(message.to_phone).lstrip("+")
        payload = {
            "agent_uuid": self.agent_uuid,
            "to": to_digits,
            "template_name": message.template,
            "parameters": params,
        }
        if self.business_number:
            payload["whatsapp_number"] = self.business_number
        row, _ = ProviderOutboundMessage.objects.get_or_create(
            attempt_key=message.attempt_key,
            defaults={
                "conversation": conv,
                "template_name": message.template,
                "template_parameters": params,
                "rendered_body": message.body,
                "delivery_status": "pending",
                "created_at": now,
            },
        )
        client, should_close = self._client()
        try:
            resp = client.post(
                f"{self.base_url}/integrations/whatsapp-agent/send-template/",
                headers=self._headers(),
                json=payload,
            )
        except Exception as exc:  # noqa: BLE001 - request may have reached provider
            return SendResult("uncertain", detail="Kipps transport error: %s" % exc.__class__.__name__)
        finally:
            if should_close:
                client.close()

        if 400 <= resp.status_code < 500:
            row.delivery_status = "rejected"
            row.error_message = f"HTTP {resp.status_code}"
            row.save(update_fields=["delivery_status", "error_message"])
            return SendResult("rejected", detail=f"Kipps HTTP {resp.status_code}")
        if resp.status_code >= 500:
            return SendResult("uncertain", detail=f"Kipps HTTP {resp.status_code}")

        data = resp.json() if "json" in resp.headers.get("content-type", "") else {}
        wamid = ""
        rec_id = None
        if isinstance(data, dict):
            wamid = str(data.get("message_id") or data.get("wamid") or data.get("provider_message_id") or "").strip()
            if isinstance(data.get("id"), int):
                rec_id = data["id"]
        row.provider_message_id = wamid[:160]
        row.provider_record_id = rec_id
        row.delivery_status = "sent"
        row.sent_at = now
        row.save(update_fields=["provider_message_id", "provider_record_id", "delivery_status", "sent_at"])
        if not wamid:
            # HTTP 200 without synchronous provider_message_id: reconcile via lookup()
            # (matches by rendered_body and fills in the real wamid without inventing one).
            return SendResult("uncertain", detail="Kipps HTTP 200 without provider_message_id; reconcile via lookup")
        # HTTP 200 proves provider acceptance only, NEVER customer delivery.
        return SendResult("accepted", provider_message_id=wamid)

    send_initial_outreach = _send_template
    send_offer = _send_template

    def lookup(self, attempt_key):
        self._require_live()
        row = ProviderOutboundMessage.objects.select_related("conversation").filter(attempt_key=attempt_key).first()
        if row is None:
            return None
        conv = row.conversation
        cust_digits = conv.customer_phone.lstrip("+")
        try:
            data = self.fetch_conversations(conv.agent_id, search=cust_digits, page_size=5)
        except Exception:  # noqa: BLE001
            return None

        thread = next(
            (t for t in (data.get("results") or [])
             if isinstance(t, dict) and normalize_phone(t.get("phone_number")) == conv.customer_phone),
            None,
        )
        if thread is None:
            return LookupResult(found=False)

        expected_body = normalize_rendered_text(row.rendered_body)
        candidates = []
        for m in (thread.get("messages") or []):
            if not isinstance(m, dict) or m.get("role") != "assistant":
                continue
            m_wamid = str(m.get("message_id") or "").strip()
            if row.provider_message_id and m_wamid == row.provider_message_id:
                candidates = [m]
                break
            m_biz = normalize_phone(m.get("whatsapp_number"))
            if m_biz and conv.business_number and m_biz != conv.business_number:
                continue
            m_ts = parse_kipps_timestamp(m.get("created_at"))
            if m_ts is not None and m_ts < row.created_at - timedelta(seconds=10):
                continue
            if normalize_rendered_text(m.get("content")) == expected_body:
                candidates.append(m)

        if not candidates:
            return LookupResult(found=False)
        if len(candidates) > 1:
            return LookupResult(found=True, provider_message_id=row.provider_message_id, delivery="pending")

        matched = candidates[0]
        raw_status = str(matched.get("delivery_status") or "").lower()
        actual_body = normalize_rendered_text(matched.get("content"))
        m_wamid = str(matched.get("message_id") or row.provider_message_id or "").strip()
        row.provider_message_id = m_wamid[:160]
        if isinstance(matched.get("id"), int):
            row.provider_record_id = matched["id"]
        row.provider_content = actual_body
        row.delivery_status = raw_status or row.delivery_status
        row.error_message = str(matched.get("error_message") or "")
        if raw_status in DELIVERED_STATUSES and actual_body == expected_body:
            row.delivered_at = parse_kipps_timestamp(matched.get("delivered_at")) or parse_kipps_timestamp(
                matched.get("seen_at")) or timezone.now()
            row.save(update_fields=[
                "provider_message_id", "provider_record_id", "provider_content",
                "delivery_status", "error_message", "delivered_at",
            ])
            return LookupResult(found=True, provider_message_id=m_wamid, delivery="delivered")
        row.save(update_fields=[
            "provider_message_id", "provider_record_id", "provider_content", "delivery_status", "error_message",
        ])
        if raw_status in FAILED_STATUSES:
            return LookupResult(found=True, provider_message_id=m_wamid, delivery="failed")
        # "sent" or content mismatch stays pending; never falsely promotes to delivered.
        return LookupResult(found=True, provider_message_id=m_wamid, delivery="pending")

    def request_handoff(self, case):
        """Kipps's 65-path OpenAPI exposes no per-conversation REST pause endpoint.
        Verifies live ``manual_reply_enabled`` status via read-only GET; returns
        ``confirmed`` only when actually observed True, else honest ``uncertain``."""
        self._require_live()
        conv = ProviderConversation.objects.filter(deal_id=case.deal_id).first()
        if conv is None:
            return HandoffResult("uncertain", detail="no bound ProviderConversation for handoff check")
        try:
            data = self.fetch_conversations(conv.agent_id, search=conv.customer_phone.lstrip("+"), page_size=5)
        except Exception as exc:  # noqa: BLE001
            return HandoffResult("uncertain", detail="handoff verification error: %s" % exc.__class__.__name__)
        thread = next(
            (t for t in (data.get("results") or [])
             if isinstance(t, dict) and normalize_phone(t.get("phone_number")) == conv.customer_phone),
            None,
        )
        if thread is not None and thread.get("manual_reply_enabled") is True:
            conv.manual_reply_enabled = True
            conv.save(update_fields=["manual_reply_enabled"])
            return HandoffResult("confirmed", evidence_ref=f"kipps:manual_reply:{conv.agent_id}",
                                 detail="Kipps conversation manual_reply_enabled verified True")
        return HandoffResult(
            "uncertain",
            detail="no Kipps REST pause endpoint; trigger built-in Assign to Human Agent or pause manually in Kipps Inbox",
        )

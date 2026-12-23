# DealRescue AI — Live Provider Qualification & Simulated Verification Summary

**As of:** 23 December 2026 | **Live Mode Default:** `LIVE_MODE_ENABLED = False`, `KIPPS_CONTACTS_SYNC_ENABLED = False` | **Total Spend:** `₹0` (`498.9` Kipps credits remaining out of `500.0` initial balance; `298.9` above the `200`-credit protected reserve)

---

## 1. Genuine Live Kipps / WhatsApp Qualification Status (M1-K)

All live provider runs used a connected spare WhatsApp Business number (`+91••••3304`) and consenting author test number (`+91••••1209`) with zero real customer outreach and zero paid operations.

| Gate | Scope | Status | Credits Used | Verified Provider / Backend Evidence |
|---|---|---|---|---|
| **Q0** | Authenticated read-only Kipps Developer API discovery | **`PASS`** | `0.0` | Verified organization (`f1884ff3-…`), WhatsApp agent (`e74608a1-…`), integration (`+91••••3304`, `status=active`), credit balance, and conversation/message endpoints ([docs/RELEASE_PROVENANCE.md](RELEASE_PROVENANCE.md)). |
| **Q1** | Live WhatsApp → Kipps API Function → HTTPS Bearer round trip | **`PASS`** | `0.1` | Real WhatsApp turn triggered isolated HTTPS diagnostic probe (`2.43 ms` backend processing); confirmed Bearer auth, integer/string/array/nested-object JSON serialization, and **zero** platform-injected caller/conversation/message metadata ([docs/RELEASE_PROVENANCE.md](RELEASE_PROVENANCE.md)). |
| **Q3 (Context-Only)** | Live customer WhatsApp message → Kipps AI → Cloudflare Tunnel HTTPS → Django `POST /api/v1/kipps/get_deal_context` | **`PASS`** | `0.1` | Under 15-minute `QualificationRun #2` (`DEAL-LIVE-002`, `Q-LIVE-002`, ₹65,000.00): `5/5` private routes (`404`), `6/6` other commercial functions unmounted (`404`), `get_deal_context` returned **`HTTP 200 1372`** (`14:17:25Z`), WhatsApp AI accurately reported `Q-LIVE-002` / `Issued` / `₹65,000`, persisted `ProviderConversation #1` and `ProviderInboundMessage #5` (`provider_record_id=314516`), `0` unauthorized commercial mutations, full teardown & `LIVE_MODE_ENABLED=False` restored ([q3_live_whatsapp_context.md](evidence/q3_live_whatsapp_context.md)). |
| **Q4** | Native `Assign to Human Agent` handoff, AI suspension & restoration | **`PASS`** | `0.1` | Real WhatsApp handoff request flipped `manual_reply_enabled: false → true` on test thread `***1209` only; second message received with **zero AI reply over `251.5 s`** (`0.0` credits); controlled dashboard restoration returned `manual_reply_enabled: true → false`; unrelated thread `***7641` untouched ([q4_live_native_handoff.md](evidence/q4_live_native_handoff.md)). |
| **Q5** | Live Kipps CMS/Contacts sync, idempotency & follow-up filtering | **`PASS`** | `0.0` | Provisioned 6 `dr_*` custom fields & 5 `dealrescue-*` tags in `Personal-••••`; exact-matched & patched `e6995cd1-••••-f667` (`DEAL-LIVE-002`, `Q-LIVE-002`, `₹65,000.00`, truthful `waiting_idle`, preserving existing identity/fields); verified `noop_already_synced` replay, dual read-back `HTTP 200`, positive custom-field filter (`count=1`, `target_matched=True`), stalled-segment exclusion (`HTTP 200`, `0` actionable), persisted `contacts.synced` audit events `#21`/`#22`, `0` commercial mutations & `0` WhatsApp sends ([q5_live_contacts_sync.md](evidence/q5_live_contacts_sync.md)). |
| **Q2** | Live proactive WhatsApp template dispatch & delivery reconciliation | **`BLOCKED`** | `0.0` | All 3 submitted Meta templates (`dealrescue_recovery_outreach_v1`, `dealrescue_requirement_brief_v1`, `dealrescue_offer_terms_v1`) remain **`PENDING` Meta review**; `₹0` Meta billing confirmation pending. |
| **Q3 (Transactional)** | Live WhatsApp end-to-end 7-function negotiation & order confirmation | **`BLOCKED`** | `0.0` | Depends on Q2 template approval (verified backend-rendered brief & offer presentation require approved Meta Utility templates). |

---

## 2. Controlled Simulated Commercial Verification (`dealrescue_demo`)

All commercial logic runs through the **exact same Django service layer and PostgreSQL 18.7 triggers/locks** (`SimulatedTransport` replaces only the external WhatsApp transport and persists strictly to `Simulated*` tables with persistent `SIMULATED` badges):

| Verification Milestone | Scope | Measured Outcome | Evidence |
|---|---|---|---|
| **M1–M4 Integrated Local MVP (Stage 6B)** | Full commercial engine, concurrency, mutation qualification, Mode C independent acceptance | **`ACCEPT LOCAL MVP`** (`927254f`, `761/761` PostgreSQL tests, `0` Cat 1, `0` Cat 2) | [docs/RELEASE_PROVENANCE.md](RELEASE_PROVENANCE.md) |
| **Stage 8B.2 Flagship Commercial Workspaces** | Operations Overview, Pipeline, Action Inbox, Deal Workspace, Catalogue | **`797/797` PostgreSQL tests**, `24/24` 4-viewport CDP fits (`0` overflow, `0` Impeccable findings) | [docs/RELEASE_PROVENANCE.md](RELEASE_PROVENANCE.md) |
| **Stage 8C.1–8C.2 Main Recovery Journey (`DR-OEM-STALLED`)** | Stalled `₹65,000` OEM build → outreach → brief confirmation → `#1 Intel i5-12400 ₹45,150` (`saves ₹19,850`) → `CONFIRM` → `Payment pending` order & 6-SKU reservation + `ALREADY_CONFIRMED` replay + `--reset` | Verified live in Chromium CDP (`1440×900` & `390×844`) + `58` focused tests | [docs/RELEASE_PROVENANCE.md](RELEASE_PROVENANCE.md), [docs/RELEASE_PROVENANCE.md](RELEASE_PROVENANCE.md) |
| **Stage 8C.3 Retailer Intervention (`DR-OEM-DISCOUNT`)** | Concession escalation (`0` autonomous discounts) → Action Inbox → `₹3,000` margin refusal (`403`) → `₹1,000` net staff discount → `₹43,970` replacement (`saves ₹21,030`) → `CONFIRM` → `Payment pending` order & 6-SKU hold + replay + `--reset` | Verified live in Chromium CDP (`0` console errors, `0` overflow) + `136/136` focused & commercial-integrity tests; Stage 8C.5 independent acceptance pending | [docs/RELEASE_PROVENANCE.md](RELEASE_PROVENANCE.md), [docs/RELEASE_PROVENANCE.md](RELEASE_PROVENANCE.md) |

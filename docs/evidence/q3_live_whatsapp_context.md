# DealRescue AI — Restricted Q3 Context-Only Qualification Evidence (`PASS`)

- **Date:** 23 December 2026 (IST)
- **Tested Application Revision:** `4ce087173bb1de38d495c2257107998b12fd9f97` (`main`, frozen M1–M4 core `927254f`, migration `0025_live_evidence_links`)
- **Qualification Scope:** Restricted single-customer, customer-initiated WhatsApp → Kipps AI → Cloudflare HTTPS → Django `POST /api/v1/kipps/get_deal_context` against `DEAL-LIVE-002` (`Q-LIVE-002`, ₹65,000.00) while Meta templates remain `PENDING`.
- **Verdict:** **`PASS (Context-Only Q3 Qualified)`** — General commercial live transactions (template presentation, revised quote delivery, order confirmation) remain **`BLOCKED`** pending Meta template approval; `LIVE_MODE_ENABLED` restored to `False`.

---

## 1. Pre-Test Isolation & Safeguard Proof (Live Public HTTPS)

Temporary, uncommitted isolation applied strictly for the 15-minute window (`config/settings.py`: `LIVE_MODE_ENABLED = True`; `config/urls_kipps_public.py`: only `api/v1/kipps/get_deal_context` mounted; zero frozen-core edits):

- **Private route isolation via live Cloudflare HTTPS tunnel:**
  - `GET /admin/`, `/dashboard/`, `/dashboard/pipeline/`, `/dashboard/inbox/`, `/accounts/login/` → **`HTTP 404`** (5/5)
- **Server-side isolation of all 6 other commercial functions (even with valid Bearer credential):**
  - `POST /api/v1/kipps/{escalate_deal, close_recovery, find_alternatives, create_revised_quote, present_original_offer, confirm_order}` → **`HTTP 404`** (6/6)
- **Authentication & fail-closed caller guard on `get_deal_context`:**
  - Missing / invalid Bearer token → **`HTTP 401`**
  - Valid Bearer token before open run → **`HTTP 403`**
  - Valid Bearer token after opening `QualificationRun #2` but before customer inbound message → **`HTTP 403`**
- **Worker & automation safeguards:** `run_recovery_worker` confirmed `NONE_RUNNING`; Kipps Automatic Follow-ups and Automatic Handover OFF; conflicting third-party activity confirmed clear (most recent other thread `+91••••4173` >30 min old).

---

## 2. Live Execution Evidence (`QualificationRun #2`)

- **QualificationRun #2 (`dealrescue_dev`):**
  - **Deal:** `DEAL-LIVE-002` (`status=issued`, `is_synthetic=False`, `Q-LIVE-002`, ₹65,000.00)
  - **Operator:** `retailer-admin` | **Environment:** `dev`
  - **Provider Scope:** `f1884ff3-••••-5dfb` / `+91••••3304` / `e74608a1-••••-4c9f:+91••••1209`
  - **Window:** `2026-12-23T14:05:42Z` – `2026-12-23T14:20:42Z` (`19:35:42` – `19:50:42 IST`)
  - **Closed:** `2026-12-23T14:19:18Z` (`19:49:18 IST`, reason: `"Q3 context-only get_deal_context qualification succeeded"`)
- **Single Controlled Customer WhatsApp Message (from `+91••••1209`):**
  - Received by Kipps at `2026-12-23T14:16:48.683840Z` (`19:46:48 IST`, `text_len=75`)
- **Actual Public Process 2 (`127.0.0.1:8009`) Execution Log:**
  ```text
  [23/Dec/2026 14:17:25] "POST /api/v1/kipps/get_deal_context HTTP/1.1" 200 1372
  ```
- **Observed Customer WhatsApp Reply (~19:48 IST):**
  - Accurately reported backend-authoritative quotation reference **`Q-LIVE-002`**, status **`Issued`**, and total payable **`₹65,000`**, then invited target budget/usage without quoting unverified alternatives, offering discounts, or confirming an order.

---

## 3. Persisted PostgreSQL Evidence (`dealrescue_dev`, Redacted)

- **`ProviderConversation #1`:**
  - `provider = "kipps"`, `deal = DEAL-LIVE-002`
  - `provider_account = "f1884ff3-••••-5dfb"`
  - `agent_id = "e74608a1-••••-4c9f"`
  - `business_number = "+91••••3304"`, `customer_phone = "+91••••1209"`
  - `manual_reply_enabled = False`, `last_synced_at = 2026-12-23T14:17:22.447570+00:00`
- **`ProviderInboundMessage #5` (Triggering Message):**
  - `provider_record_id = 314516`
  - `provider_message_id = "wamid.HBgMOT..."` (`len=62`)
  - `sender_phone = "+91••••1209"`, `received_at = 2026-12-23T14:16:48.683840+00:00`, `text_len = 75`, `consumed_action = ""`
- **Absence of Unauthorized Commercial Mutations (`dealrescue_dev` Verified):**
  - `open_qualification_runs`: **`0`**
  - `provider_outbound_messages`: **`0`**
  - `quote_requirements_on_deal`: **`0`**
  - `quote_candidates_on_deal`: **`0`**
  - `revised_quotes_on_deal`: **`0`**
  - `orders_total`: **`0`**
  - `reservations_total`: **`0`**
  - `escalation_cases_on_deal`: **`0`** (`open_escalation_cases_total: 0`)
  - `recovery_attempts_on_deal`: **`0`**
  - `DEAL-LIVE-002` remains `status = "issued"`, `Q-LIVE-002` remains `status = "issued"` (`6500000` paise).

---

## 4. Credits, Teardown & Rollback Verification

- **Kipps Credits:** `499.1 → 499.0` (**`0.1` credit consumed**; **`₹0` monetary spend**; `299.0` credits above the `200`-credit protected reserve).
- **Teardown & Rollback Completed:**
  - `QualificationRun #2` closed (`OPEN_RUNS_NOW = 0`).
  - Cloudflare tunnel (`PID 18177`), Process 2 (`:8009`), and Process 1 (`:8000`) stopped (`ALL_STOPPED`, `NO_LISTENERS` on ports `8000` and `8009`).
  - `config/settings.py` restored to `LIVE_MODE_ENABLED = False` and `config/urls_kipps_public.py` restored to all 7 routes (`git diff config/` empty; zero temporary live-mode config committed).
  - `scripts/secret_scan.py`: **`TOTAL_HITS=0`**.

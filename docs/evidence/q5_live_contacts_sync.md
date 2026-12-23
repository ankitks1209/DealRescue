# Stage 7 / Q5 — Scoped Live Kipps CMS/Contacts Qualification Evidence (`PASS`)

- **Date:** 23 December 2026 (`21:18 – 21:24 IST` / `2026-12-23T15:48Z – 15:54Z`)
- **Tested Revision:** `ed9e60c897fb4cd634cb8cec2ffdb4e20396d8f6` (+ tag-UUID filter wire-contract fix verified in this commit)
- **Organization:** `Personal-••••` (`f1884ff3-••••-5dfb`)
- **Scoped Target:** Contact `e6995cd1-••••-f667` (`+91••••1209`), Deal `DEAL-LIVE-002`, Quotation `Q-LIVE-002` (`₹65,000.00`)
- **Verdict:** **`PASS` (Scoped Live Kipps CMS/Contacts Qualified — `0.0` Credits, `₹0` Spend, Zero WhatsApp Sends, Zero Commercial DB Mutations)**

---

## 1. Created Kipps CMS Schema Resources (Created Once, Zero Duplicates)

### Custom Fields (`POST /api/v1/contacts/custom-fields/`, `6` created)
| Name | Type | Kipps Custom Field UUID |
|---|---|---|
| `dr_deal_ref` | `text` | `14931ee1-••••-387b` |
| `dr_recovery_stage` | `text` | `d8cae6ba-••••-a386` |
| `dr_quote_ref` | `text` | `763492e6-••••-87d2` |
| `dr_quote_payable_inr` | `number` | `4ee6e82c-••••-1048` |
| `dr_order_ref` | `text` | `f5614084-••••-d2fb` |
| `dr_escalation_case` | `text` | `e96fc7a5-••••-5857` |

### Namespaced Lifecycle Tags (`POST /api/v1/contacts/tags/`, `5` created)
| Tag Name | Kipps Tag UUID |
|---|---|
| `dealrescue-stalled` | `499a8475-••••-6e90` |
| `dealrescue-recovery-active` | `50d03e56-••••-c406` |
| `dealrescue-escalated` | `046b1be5-••••-989d` |
| `dealrescue-order-pending` | `b654af4c-••••-99fa` |
| `dealrescue-opted-out` | `1c659813-••••-35aa` |

---

## 2. Live Synchronization & Idempotency Proof

- **Run #1 (`sync_kipps_contacts --deal DEAL-LIVE-002 --execute-live --confirm-scoped-qualification`):**
  - `status`: `"synced"` | `action`: **`"patched"`** | `state_hash`: `"9c8bd4e4b70f2d48cbc65c1b"`
  - `contact_id`: `"e6995cd1-••••-f667"`
  - Truthful lifecycle classification preserved: `stage: "waiting_idle"`, `tag: ""` (no `dealrescue-stalled` tag attached because the real Q3 WhatsApp message arrived at `19:46:48 IST`, inside the 24-hour dev idle window).
- **Run #2 (Immediate Repeat Execution):**
  - `status`: `"synced"` | `action`: **`"noop_already_synced"`** (zero redundant `PATCH`, identical `state_hash`).

---

## 3. Dual Provider Read-Back Verification (`HTTP 200` on Both Endpoints)

- **`GET /api/v1/contacts/contacts/e6995cd1-••••-f667/` (`HTTP 200`):**
  - Preserved untouched: `has_first_name: true`, `has_last_name: true`, `source: "WHATSAPP"`, `assignee: null`, `tags: []`.
  - Persisted `custom_fields`:
    ```json
    {
      "dr_deal_ref": "DEAL-LIVE-002",
      "dr_recovery_stage": "waiting_idle",
      "dr_quote_ref": "Q-LIVE-002",
      "dr_quote_payable_inr": 65000.0,
      "dr_order_ref": "",
      "dr_escalation_case": ""
    }
    ```
  - `updated_at`: `2026-12-23T15:49:27.332107`.
- **`GET /api/v1/contacts/view-details/<masked>/` (`HTTP 200`):**
  - Confirmed exact same `id`, `source: "WHATSAPP"`, `tags: []`, and all 6 `dr_*` custom fields.

---

## 4. Live Contacts Filtering & Wire-Contract Discovery (`POST /api/v1/contacts/filter/`)

- **Live wire-contract discovery:** Initial tag-name payload returned `HTTP 500` on live Kipps because `POST /api/v1/contacts/filter/` requires **Tag UUIDs** in `tags` (not tag display names) and rejects tag names in `exclude_values`. Updated `recovery/services/kipps_contacts.py::query_followup_segment()` to resolve Tag UUIDs via `list_tags()`, apply client-side `dealrescue-opted-out` exclusion, and enforce mandatory local PostgreSQL consent & eligibility revalidation (`9/9` PostgreSQL tests updated & passing).
- **Positive custom-field match (`POST /api/v1/contacts/filter/`):**
  - Filter: `{"field": "custom_14931ee1-••••-387b", "operator": "equals", "value": "DEAL-LIVE-002"}`
  - Result: **`HTTP 200`, `count = 1`, `target_matched = True`** (`e6995cd1-••••-f667`).
- **Stalled follow-up segment exclusion (`sync_kipps_contacts --segment stalled`):**
  - Filter: `tags = ["499a8475-••••-6e90"]` (`dealrescue-stalled`)
  - Result: **`HTTP 200`, `provider_count = 0`, `actionable_count = 0`, `contacts = []`** — truthfully excludes `waiting_idle` contact `e6995cd1-••••-f667`.

---

## 5. Persisted Audit, Credits & Zero-Mutation Verification (`dealrescue_dev`)

- **Persisted `BusinessEvent` audit records (`dealrescue_dev`):**
  - Event `#21` (`2026-12-23T15:48:58Z`): `kind="contacts.synced"`, `action="patched"`, `contact_id="e6995cd1-••••-f667"`, `deal_ref="DEAL-LIVE-002"`, `stage="waiting_idle"`, `quote_payable_inr=65000.0`.
  - Event `#22` (`2026-12-23T15:49:52Z`): `kind="contacts.synced"`, `action="noop_already_synced"`.
- **Kipps Credit Balance:** **`498.9` before → `498.9` after** (**`0.0` credits consumed**; **`₹0` monetary spend**).
- **Zero Commercial Mutations & Zero WhatsApp Sends:**
  - `deal_status`: `"issued"` | `quote_count_on_deal`: `1` | `reqs`: `0` | `cands`: `0` | `orders_total`: `0` | `reservations_total`: `0` | `open_cases_total`: `0` | `attempts_on_deal`: `0` | `provider_outbound_total`: `0` | `open_runs_total`: `0`.
  - `ProviderConversation`: `1`, `ProviderInboundMessage`: `5` (Q3 evidence preserved untouched).
  - `LIVE_MODE_ENABLED = False`, `KIPPS_CONTACTS_SYNC_ENABLED = False`.
- **Contact State Preserved for Demo:** Truthful `DEAL-LIVE-002` fields kept on `e6995cd1-••••-f667` per author authorization.

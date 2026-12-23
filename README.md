# DealRescue AI

**Autonomous WhatsApp quotation recovery and deterministic commercial optimization for customized computer retailers — powered by Kipps.AI (WhatsApp Agent + Contacts/CMS), Django 5.2, and PostgreSQL 18.7.**

> **Hackathon Track:** Sales Track (Kipps.AI Hackathon)
> **Live Flags Default:** `LIVE_MODE_ENABLED = False` · `KIPPS_CONTACTS_SYNC_ENABLED = False` · **Runtime Spend:** `₹0`
> **Accepted Engineering Baseline:** `824/824` passing PostgreSQL 18.7 tests (`edb0319`) · **Orders:** `Payment pending` (offline payment; never counted as collected revenue)

---

## Video Walkthrough (≤ 5 Minutes)

> **Video Status:** **PENDING RECORDING** — `[Video walkthrough link to be added immediately after recording]`
> See **[docs/DEMO_SCRIPT.md](docs/DEMO_SCRIPT.md)** for the timed 4 min 45 sec script and **[docs/DEMO_CHECKLIST.md](docs/DEMO_CHECKLIST.md)** for the one-minute launch checklist.

---

## Working Demo — Quick Launch

Run the complete interactive custom-PC recovery and retailer discount intervention demo locally against an isolated `dealrescue_demo` PostgreSQL database (zero external API calls, zero spend):

```sh
# 1. Start the project-local PostgreSQL 18.7 cluster (port 5433) and apply demo migrations
env -i PATH=/usr/bin:/bin:/opt/homebrew/bin HOME=$HOME USER=$USER \
  DEALRESCUE_ENV=demo DEALRESCUE_DB_ROLE=owner .venv/bin/python manage.py migrate

# 2. Reset both repeatable OEM demonstration journeys cleanly
env -i PATH=/usr/bin:/bin:/opt/homebrew/bin HOME=$HOME USER=$USER \
  DEALRESCUE_ENV=demo .venv/bin/python manage.py prepare_stalled_demo --reset
env -i PATH=/usr/bin:/bin:/opt/homebrew/bin HOME=$HOME USER=$USER \
  DEALRESCUE_ENV=demo .venv/bin/python manage.py prepare_discount_demo --reset

# 3. Launch the local Retailer Operations Console & Demo Simulator
env -i PATH=/usr/bin:/bin:/opt/homebrew/bin HOME=$HOME USER=$USER \
  DEALRESCUE_ENV=demo .venv/bin/python manage.py runserver 127.0.0.1:8000 --noreload
```

Sign in at `http://127.0.0.1:8000/accounts/login/` as `demo-retailer` (using your local `.env.demo` password) and open:
- **Operations Overview:** `http://127.0.0.1:8000/dashboard/`
- **Main Recovery Journey (`DR-OEM-STALLED`):** `http://127.0.0.1:8000/dashboard/demo-simulator/DR-OEM-STALLED/`
- **Retailer Discount Intervention (`DR-OEM-DISCOUNT`):** `http://127.0.0.1:8000/dashboard/demo-simulator/DR-OEM-DISCOUNT/`

---

## Genuine Product Screenshots

*All screenshots below are real Chromium captures from the running Django + PostgreSQL application against isolated `dealrescue_demo` (zero fabricated numbers or fake WhatsApp screenshots).*

| Operations Overview & Stalled ₹65,000 Quote | Optimized Alternatives & Rejected 8 GB Builds |
|---|---|
| ![Retailer Operations Overview showing stalled ₹65,000 quotation](docs/assets/screenshots/01_retailer_overview_stalled.png) | ![Simulated Customer Console showing ranked Intel i5-12400 ₹45,150 and rejected 8 GB builds](docs/assets/screenshots/03_optimized_alternatives_console.png) |

| Confirmed Payment-Pending Order (`₹45,150`) | Retailer Action Inbox (`Simulated only`) |
|---|---|
| ![Deal Workspace showing ₹65,000 to ₹45,150 savings and 6 reserved SKUs](docs/assets/screenshots/04_confirmed_payment_pending_order.png) | ![Retailer Action Inbox with price-concession escalation and pre-filled discount action](docs/assets/screenshots/05_action_inbox_escalation.png) |

| Staff-Approved Discount Replacement (`₹43,970` · Saves `₹21,030`) | Stalled Quotation Detail (`0` Stock Reserved) |
|---|---|
| ![Deal Workspace showing retailer-approved ₹1,000 net discount replacement at ₹43,970](docs/assets/screenshots/06_discount_replacement_order.png) | ![Stalled quotation workspace before outreach showing 0 stock reserved](docs/assets/screenshots/02_stalled_quotation_workspace.png) |

---

## Problem Statement

When a custom-PC buyer requests an itemized build quotation (for example, a ₹65,000 desktop + monitor configuration) and stops replying, electronics retailers lose high-value deals that generic e-commerce cart recovery cannot fix:
- **Blanket coupons destroy thin hardware margins** across CPUs, motherboards, RAM, SSDs, PSUs, and monitors.
- **Unguided part swaps break hardware compatibility** (CPU socket, chipset, BIOS revision, DDR4/DDR5 QVL, thermal cooling, PSU wattage, and chassis clearance).
- **Autonomous chatbots hallucinate commercial terms** — inventing prices, promising incompatible or out-of-stock SKUs, or granting unauthorized discounts.

## Solution & Business Value

DealRescue AI separates **conversational intelligence** from **commercial authority**:
- **Kipps.AI** handles natural-language WhatsApp conversations, tool calling, native human handoff, and CRM Contacts projection.
- **Django 5.2 + PostgreSQL 18.7** acts as the **sole commercial authority** for INR integer-paise pricing, line-level half-up GST, dual gross-margin floors (merchandise and merchandise + delivery), OEM 7-area compatibility verification, verified delivery zones, consent/`STOP` precedence, and atomic inventory reservations.
- Retailers recover stalled quotations dynamically (**saving buyers ₹19,850 – ₹21,030 without breaching margins**) while retaining full human control over price concessions and stock holds.

## Core Product Features

- **Stalled Quotation Tracking:** Distinguishes issued quotations (*"Not an order · 0 stock reserved"*) from confirmed orders, with automatic idle-threshold eligibility checks.
- **Customer-Confirmed Requirement Briefs:** Model-extracted constraints are treated as untrusted proposals; optimization runs only after the buyer explicitly replies **`CONFIRM BR-...`**.
- **Cross-Platform OEM Compatibility Optimizer:** Bounded, locked `FOR SHARE` enumeration over OEM-verified AMD AM4 and Intel LGA1700 builds (7-area BIOS/memory/storage/physical/thermal/power/graphics evidence frozen by PostgreSQL triggers), ranking feasible builds by lowest payable price, explicit preferences met, fewer changed roles, and canonical SKU order.
- **Immutable Quotations & Atomic Reservations:** Exact **`CONFIRM Q-...`** commits a `Payment pending` order (`not revenue`) and reserves exact component SKUs inside one PostgreSQL transaction (`Inventory.reserved == SUM(active holds)` enforced by deferred triggers), with idempotent replay (`ALREADY_CONFIRMED`).
- **Retailer Intervention & Single-Use Line Discounts:** Price-concession requests never grant autonomous discounts — they open a durable Action Inbox case, pause automation, enforce margin floors on staff approval, and issue a single-use immutable replacement quotation.
- **Read-Only Operations Console:** Zero-lock, zero-write Operations Overview, searchable Recovery Pipeline, Action Inbox, Deal Optimization Workspace, and OEM Compatibility Ledger, paired with permission-gated Django Admin mutations.

---

## How We Use Kipps.AI

DealRescue integrates **both** Kipps platform pillars — **Kipps WhatsApp Agent** and **Kipps Contacts / CMS** — across an automated **SAVE → ACTION → FOLLOW-UP** sales recovery workflow while keeping PostgreSQL as the sole commercial and consent authority.

### 1. Kipps WhatsApp Agent (7 Approved Functions + Native Human Handoff)
Kipps invokes seven authenticated HTTPS JSON endpoints (`config/urls_kipps_public.py`, exposing **only** `/api/v1/kipps/*`; Admin/Dashboard/PostgreSQL stay loopback-only `HTTP 404`):

| Function (`POST /api/v1/kipps/...`) | Role in Recovery Workflow |
|---|---|
| `get_deal_context` | Returns authoritative deal status, original/revised quotations, and confirmed requirements (**live-verified `HTTP 200` on `Q-LIVE-002`**). |
| `find_alternatives` | Proposes deterministic requirement brief (`REQUIREMENTS_UNCONFIRMED`) or executes locked OEM build optimization after exact `CONFIRM BR-...`. |
| `create_revised_quote` | Persists an immutable 24h revised quotation and marks it `presented` only upon verified outbound delivery. |
| `present_original_offer` | Presents the original quotation snapshot without repricing while valid and unrevised. |
| `confirm_order` | Atomically creates a `Payment pending` order and reserves inventory on exact `CONFIRM Q-...`; exact replay returns `ALREADY_CONFIRMED`. |
| `escalate_deal` | Opens a durable retailer case, pauses automation, and verifies Kipps native human handoff. |
| `close_recovery` | Closes the current deal on customer decline (preserving separate customer consent) or enforces account-wide `STOP` opt-out. |

- **No autonomous discount or inventory-release function exists** in the Kipps agent toolset.
- **Native Human Handoff:** Built-in **`Assign to Human Agent`** flips `manual_reply_enabled: true` per conversation in Kipps Inbox, suspending AI replies without affecting other customer threads (**live-verified in Q4**).

### 2. Kipps Contacts / CMS (6 Custom Fields, 5 Lifecycle Tags & Follow-Up Filtering)
Implemented via `recovery/providers/kipps_contacts.py` and `recovery/services/kipps_contacts.py` (strictly outside commercial DB transactions, protected by per-customer PostgreSQL session advisory locks and post-PATCH drift reconciliation, gated by `KIPPS_CONTACTS_SYNC_ENABLED`):
- **Six non-sensitive operational custom fields** (`POST /api/v1/contacts/custom-fields/`): `dr_deal_ref`, `dr_recovery_stage`, `dr_quote_ref`, `dr_quote_payable_inr`, `dr_order_ref`, `dr_escalation_case` (zero wholesale costs, margins, raw street addresses, or acceptance secrets).
- **Five namespaced lifecycle tags** (`POST /api/v1/contacts/tags/`): `dealrescue-stalled`, `dealrescue-recovery-active`, `dealrescue-escalated`, `dealrescue-order-pending`, `dealrescue-opted-out` (preserving all unrelated Kipps tags, custom fields, and staff assignments).
- **Structured Follow-Up Filtering:** Queries `POST /api/v1/contacts/filter/` using live Tag UUIDs and custom-field filters, excludes `dealrescue-opted-out`, and **independently revalidates local PostgreSQL consent & eligibility** before marking any contact actionable.

### 3. Automated `SAVE` → `ACTION` → `FOLLOW-UP` Workflow
- **SAVE:** PostgreSQL persists the customer, consent record, stalled quotation, and confirmed requirements; `process_recoveries` (`process_pending_contact_syncs`) / `sync_kipps_contacts` matches the existing Kipps contact by exact normalized E.164 phone (rejecting ambiguous matches) and syncs authoritative `dr_*` fields + lifecycle tag (`contacts.synced` audit).
- **ACTION:** Kipps WhatsApp Agent invokes the 7 deterministic backend functions to optimize compatible builds, present immutable offers, reserve inventory into `Payment pending` orders, or escalate price concessions to the Action Inbox & Kipps native handoff; automated Contacts sync updates the Kipps contact stage and references.
- **FOLLOW-UP:** `process_recoveries` triggers compliant stalled-quote outreach and delivery reconciliation, flags unpaid orders after 24 hours (`review_overdue`), and `query_followup_segment()` retrieves segmented `stalled`, `escalated`, and `order_pending` Kipps contacts with mandatory local PostgreSQL consent/STOP revalidation.

---

## Architecture Diagram

![DealRescue AI System Architecture Diagram](docs/assets/architecture.svg)

See **[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)** for canonical PostgreSQL lock order, least-privilege `runtime`/`owner` DB role isolation, and full endpoint contracts.

---

## Verified Demonstration Scenario (Real Persisted Figures)

All amounts below are computed dynamically from persisted OEM catalogue, tax, delivery, and margin tables in PostgreSQL (zero hardcoded totals):

| Stage | Quotation / Order | Persisted Amount | Verified Outcome |
|---|---|---|---|
| **Original Stalled Quote (`DR-OEM-STALLED`)** | `Q-DR-OEM-STALLED-v1` | **₹65,000.00** | 7 genuine OEM parts (Ryzen 5 5600GT + B550M + 16 GB RAM + 1 TB SSD + 550W PSU + Case + 24" LG Monitor); *"Not an order · 0 stock reserved"*. |
| **Customer Requirements Confirmed** | `BR-DR-OEM-STALLED-r1` | Budget ≤ **₹54,000.00** incl. delivery | Mandatory `≥16 GB RAM`, verified PIN `560001` (`₹249.99` incl. 18% GST), customer already owns monitor. Rejects cheaper 8 GB builds (`₹40,590.00`, `₹45,489.98`) and >₹54k 5600GT builds. |
| **Optimized Quotation (`#1` Ranked)** | `Q-DR-OEM-STALLED-v2` | **₹45,150.00** | **Saves ₹19,850.00** — Intel Core i5-12400 + MSI PRO H610M-E DDR4 (16 GB / 500 GB) incl. delivery & GST (`#2` AMD Ryzen 5 5500GT at `₹50,049.98`). |
| **Exact Customer Acceptance & Replay** | `ORD-62E818BFE8` | **₹45,150.00** (`Payment pending`) | **6 core Intel SKUs reserved × 1**, monitor `0` reserved; exact replay returns `ALREADY_CONFIRMED` with `0` duplicates. |
| **Retailer Intervention (`DR-OEM-DISCOUNT`)** | `Q-DR-OEM-DISCOUNT-v3` | **₹43,970.00** | Extra concession escalates (`0` autonomous discounts); margin-violating `₹3,000` net discount **refused (`HTTP 403`)**; authorized `₹1,000` net off `CPU-I5-12400` issues `v3` (**₹21,030.00 total customer savings**), confirmed into `Payment pending` order holding 6 core SKUs. |

---

## Technology Stack

- **Backend & ORM:** Python `3.13.18`, Django `5.2.20` LTS, Psycopg `3.3.10`, HTTPX `0.29.0` (`requirements.txt`).
- **Database:** PostgreSQL `18.7` (project-local cluster `.pgdata`/`.pgrun`, loopback port `5433`, least-privilege `runtime` & `owner` roles, `READ COMMITTED` triggers, deferred inventory constraints, session advisory locks).
- **AI & Messaging:** Kipps.AI WhatsApp Agent (Gemini NLU + 7 API Functions + Native Human Handoff) & Kipps Contacts/CMS REST API; Cloudflare Quick Tunnel (`₹0`) for isolated HTTPS qualification.
- **Retailer UI:** Server-rendered Django templates with a self-contained CSS design system (zero external CDN or JS framework dependencies).

---

## Reproducible Installation & Setup

1. **Clone the repository and install pinned dependencies:**
   ```sh
   git clone https://github.com/ankitks1209/DealRescue.git
   cd DealRescue
   python3.13 -m venv .venv
   .venv/bin/python -m pip install -r requirements.txt
   .venv/bin/python -m pip check
   ```
2. **Initialize a project-local PostgreSQL 18.7 cluster (port `5433`, loopback only):**
   ```sh
   mkdir -p .pgrun
   initdb -D .pgdata --auth-local=peer --auth-host=scram-sha-256
   pg_ctl -D "$PWD/.pgdata" -l "$PWD/.pgrun/postgres.log" \
     -o "-p 5433 -c listen_addresses=127.0.0.1 -c unix_socket_directories=$PWD/.pgrun" -w start
   ```
3. **Configure isolated databases, roles & local environment files:**
   - Provision `dealrescue_demo` / `dealrescue_test` / `dealrescue_dev` with separate `dealrescue_<env>` (DML-only) and `dealrescue_<env>_owner` (DDL-only) roles and durable purpose markers (`ALTER DATABASE ... SET dealrescue.purpose = '<env>'`; `ALTER SYSTEM SET dealrescue.cluster_id = '...'`).
   - Copy `.env.example` to `.env.demo` (and create `.env.demo.owner` with `DB_OWNER_USER` / `DB_OWNER_PASSWORD`, `chmod 0600`).
4. **Verify target identity, apply migrations, and launch the isolated demo:**
   ```sh
   env -i PATH=/usr/bin:/bin:/opt/homebrew/bin HOME=$HOME USER=$USER \
     DEALRESCUE_ENV=demo .venv/bin/python manage.py check_db_target
   env -i PATH=/usr/bin:/bin:/opt/homebrew/bin HOME=$HOME USER=$USER \
     DEALRESCUE_ENV=demo DEALRESCUE_DB_ROLE=owner .venv/bin/python manage.py migrate
   env -i PATH=/usr/bin:/bin:/opt/homebrew/bin HOME=$HOME USER=$USER \
     DEALRESCUE_ENV=demo .venv/bin/python manage.py prepare_stalled_demo --reset
   env -i PATH=/usr/bin:/bin:/opt/homebrew/bin HOME=$HOME USER=$USER \
     DEALRESCUE_ENV=demo .venv/bin/python manage.py prepare_discount_demo --reset
   env -i PATH=/usr/bin:/bin:/opt/homebrew/bin HOME=$HOME USER=$USER \
     DEALRESCUE_ENV=demo .venv/bin/python manage.py runserver 127.0.0.1:8000 --noreload
   ```

---

## Testing & Validation

At the accepted source checkpoint (`edb03191095bd6df9c4166fb6159ce8de0ca6ba3`), the full automated PostgreSQL 18.7 regression suite passed **`824/824` tests** (`0` failures, `0` errors in `187.590 s`), including real multi-connection PostgreSQL concurrency races, trigger/role-isolation tests, discount/decline/STOP authority tests, and mocked-HTTP Kipps Contacts synchronization & filtering tests:

```sh
env -i PATH=/usr/bin:/bin:/opt/homebrew/bin HOME=$HOME USER=$USER \
  DEALRESCUE_ENV=test .venv/bin/python manage.py test recovery --noinput
```

---

## Live vs. Simulated Qualification Matrix

| Capability | Status | Scope & Verified Evidence |
|---|---|---|
| **WhatsApp Context Invocation (`Q0` / `Q1` / `Q3 Context-Only`)** | **Live Verified (`PASS`)** | Real customer WhatsApp message → Kipps AI → Cloudflare HTTPS → `POST /api/v1/kipps/get_deal_context HTTP/1.1 200 1372` returning `Q-LIVE-002` (`₹65,000`), persisted `ProviderConversation` + `ProviderInboundMessage`, `5/5` private routes & `6/6` other functions `404` ([q3_live_whatsapp_context.md](docs/evidence/q3_live_whatsapp_context.md)). |
| **Native Human Handoff (`Q4`)** | **Live Verified (`PASS`)** | Real WhatsApp `Assign to Human Agent` flipped `manual_reply_enabled: false → true` per conversation only, verified `251.5 s` zero-reply AI suspension (`0.0` credits), and clean restoration `true → false` ([q4_live_native_handoff.md](docs/evidence/q4_live_native_handoff.md)). |
| **Kipps Contacts Sync & Filtering (`Q5`)** | **Live Verified (`PASS`, Scoped)** | Created 6 `dr_*` custom fields & 5 `dealrescue-*` tags; exact-matched & patched `DEAL-LIVE-002` (`Q-LIVE-002`, `₹65,000`, truthful `waiting_idle`), verified `noop_already_synced` replay, dual `HTTP 200` read-back, positive `dr_deal_ref` filter (`count=1`), and Tag-UUID stalled-segment exclusion (`0.0` credits, `498.9` remaining; [q5_live_contacts_sync.md](docs/evidence/q5_live_contacts_sync.md)). |
| **Automated Multi-Customer Contacts Worker** | **Locally Verified (PostgreSQL + Mock HTTP)** | Verified multi-cycle >25-customer batching, 2-connection PostgreSQL advisory-lock serialization, delayed stale-PATCH convergence, and live pending `STOP` precedence in `recovery/tests/`. |
| **End-to-End Transactional Commercial Recovery** | **Simulated (`dealrescue_demo`)** | Full stalled quote → outreach → confirmed brief → optimization → immutable offer → `Payment pending` order + 6-SKU reservation → retailer discount intervention verified end-to-end with `SIMULATED` badges. |
| **Live Proactive WhatsApp Templates (`Q2` / Full `Q3`)** | **Externally Blocked** | All 3 submitted Meta WhatsApp templates remain `PENDING` Meta review (`LIVE_MODE_ENABLED = False`). |

---

## Known Limitations

- **Pending Meta template approval:** Proactive live WhatsApp outreach, brief, and offer templates await Meta approval; live transactional mode stays disabled by default (`LIVE_MODE_ENABLED = False`).
- **Restricted live caller binding:** Because Kipps injects zero signed caller metadata into API Function payloads, live execution uses single-customer `QualificationRun` binding with cross-customer exclusion — **not** unrestricted multi-customer production caller authentication.
- **Unverified live non-empty Contacts tag `PATCH` format:** Live Q5 truthfully synced `DEAL-LIVE-002` in `waiting_idle` (`tags: []`); attaching non-empty tag arrays via `PATCH` is verified in mocked-HTTP tests and must be confirmed live before enabling `KIPPS_CONTACTS_SYNC_ENABLED = True`.
- **Demonstration retailer assumptions:** OEM hardware specs, part numbers, BIOS prerequisites, and observed Indian retail prices are genuine; wholesale costs, `8%` margin floor, `₹249.99` local delivery fee, and stock counts are demonstration-only settings.
- **No payment collection / not unrestricted production-ready:** Orders are `Payment pending` (not revenue); see **[docs/KNOWN_LIMITATIONS.md](docs/KNOWN_LIMITATIONS.md)** for full disclosures.

---

## Author, License & Attribution

- **Author:** Ankit Kumar Singh
- **License:** MIT License (`Copyright (c) 2026 Ankit Kumar Singh`) — see **[LICENSE](LICENSE)**.
- **Provenance:** Clean public hackathon release snapshot prepared from accepted engineering checkpoint `edb03191095bd6df9c4166fb6159ce8de0ca6ba3` (see **[docs/RELEASE_PROVENANCE.md](docs/RELEASE_PROVENANCE.md)**).
- **Third-Party Attribution:** Built with Django (BSD-3-Clause), PostgreSQL (PostgreSQL License), Psycopg 3 (LGPL-3.0), HTTPX / AnyIO / httpcore / h11 (BSD-3-Clause / MIT), and the Kipps.AI platform APIs. All third-party components retain their respective licenses.

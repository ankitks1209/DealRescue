# DealRescue AI — Technical Architecture

## 1. System Overview

```mermaid
flowchart TB
    subgraph CustomerChannel["Customer Channel (WhatsApp / Demo Simulator)"]
        WA["WhatsApp Customer<br/>(+91••••1209)"]
        SimUI["Simulated Customer Console<br/>(DEALRESCUE_ENV=demo only; 404 elsewhere)"]
    end

    subgraph KippsCloud["Kipps.AI Platform"]
        Agent["Kipps WhatsApp Agent<br/>(Gemini NLU + 7 Approved Functions<br/>+ Native Assign to Human Agent)"]
        KippsAPI["Kipps Developer API<br/>(Read-Only Evidence Sync & Templates)"]
    end

    subgraph PublicBoundary["Isolated Public Ingress (Qualification Only)"]
        Tunnel["Cloudflare Quick Tunnel (HTTPS, ₹0)"]
        PubApp["Django Public Process<br/>config.urls_kipps_public<br/>(/api/v1/kipps/* ONLY; Admin/UI = 404)"]
    end

    subgraph LocalCore["Local Retailer Application (Loopback Only)"]
        StaffUI["Retailer Operations Console (Read-Only)<br/>Overview · Pipeline · Action Inbox · Deal Workspace · Catalogue"]
        Admin["Django Admin (Permission-Gated Mutations)<br/>Issue Quote · LineDiscount · DeliveryAddress · Release · Cases"]
        Worker["DB-Backed Recovery Worker<br/>manage.py process_recoveries"]
        Services["Authoritative Service Layer<br/>deals · dispatch · quoting · pricing · terms<br/>presentation · orders · discounts · escalation · release · stop_intent"]
    end

    subgraph Database["PostgreSQL 18.7 (Project-Local Cluster, Port 5433)"]
        PG[("dealrescue_dev / dealrescue_demo / dealrescue_test<br/>Least-Privilege runtime & owner Roles<br/>READ COMMITTED · Triggers · Row Locks · Audit")]
    end

    WA <--> Agent
    Agent -- "POST /api/v1/kipps/*<br/>Authorization: Bearer" --> Tunnel --> PubApp --> Services
    Services -. "Authenticated GET / Templates<br/>(Outside DB Transactions)" .-> KippsAPI
    SimUI --> Services
    StaffUI -- "Zero-Lock SELECTs" --> PG
    Admin --> Services
    Worker --> Services
    Services --> PG
```

---

## 2. Authority Separation Principle

| Concern | Owner | Enforcement |
|---|---|---|
| Natural-language understanding & dialogue | Kipps.AI + Gemini | Conversational layer only; outputs are untrusted hints |
| Prices, GST, wholesale costs & dual margin floors | Django (`pricing.py`, `terms.py`) | Integer INR paise; line-level half-up GST; independent merchandise & combined margin checks |
| Hardware compatibility | PostgreSQL + `verification.py` | 7-area OEM evidence (`bios`, `memory`, `storage`, `physical`, `thermal`, `power`, `graphics`) frozen by DB triggers on SKU/role/attributes/provenance |
| Requirement & quotation confirmation | `quoting.py`, `presentation.py`, `orders.py` | Exact `CONFIRM <ref>` required after verified outbound delivery watermark; zero silent repricing |
| Discounts | Staff only (`discounts.py`, `LineDiscountAdmin`) | No Kipps discount tool; single-use replacement quote; no stacking/chaining; margin floor enforced |
| Inventory reservations | `orders.py`, `release.py`, DB triggers | Deferred constraint trigger enforces `Inventory.reserved == SUM(active reservation lines)`; staff-only atomic release |
| Consent, `STOP` & decline | `stop_intent.py`, `dispatch.py` | `STOP` enforces account-wide opt-out precedence; `decline` closes current deal only (D-07) |
| Live execution quarantine | `config/settings.py`, `qualification.py` | `LIVE_MODE_ENABLED = False` hard-coded; single-customer `QualificationRun` gated inside transactions |
| Kipps CMS/Contacts sync (`Q5`) | `providers/kipps_contacts.py`, `services/kipps_contacts.py` | Separate `KIPPS_CONTACTS_SYNC_ENABLED = False` boundary; strictly outside DB transactions; per-customer PostgreSQL advisory lock + post-PATCH drift reconciliation; one-way non-sensitive operational projection (`dr_*` fields + `dealrescue-*` tags); Tag-UUID `POST /api/v1/contacts/filter/` follow-up queries with mandatory local PostgreSQL consent & eligibility revalidation |

---

## 3. Seven Approved Kipps API Functions (`/api/v1/kipps/`)

| Endpoint | HTTP Method | Purpose | Authority Rule |
|---|---|---|---|
| `get_deal_context` | `POST` | Returns deal status, original/revised quotes, confirmed brief | Read-only; in live mode requires open `QualificationRun` + synced inbound evidence |
| `find_alternatives` | `POST` | Proposes requirement brief (`REQUIREMENTS_UNCONFIRMED`) or runs bounded search after `CONFIRM BR-...` | Model values are proposals only; search executes under locked `FOR SHARE` snapshot (≤10,000 combos / 2 s) |
| `create_revised_quote` | `POST` | Persists & presents immutable 24h revised quotation from server-issued candidate | Rechecks all hard terms; `presented` only after verified outbound delivery |
| `present_original_offer` | `POST` | Presents original quotation snapshot without repricing (D-01) | Allowed only while original quote is valid and no revised version exists |
| `confirm_order` | `POST` | Creates `Payment pending` order and reserves inventory atomically | Requires exact `CONFIRM <ref>` after presentation watermark; exact replay returns `ALREADY_CONFIRMED` |
| `escalate_deal` | `POST` | Opens durable `EscalationCase`, pauses automation, requests native handoff | Never invents discounts; `handoff_status=confirmed` requires real Kipps API `manual_reply_enabled=True` |
| `close_recovery` | `POST` | Closes current deal on verified customer decline or records opt-out | Requires authentic customer event evidence; separates deal decline from account-wide consent |

---

## 4. Concurrency, Lock Ordering & Transaction Boundaries

- **No network calls inside database transactions:** Every provider API call (outreach, offer presentation, handoff verification, reconciliation lookup) executes outside `transaction.atomic()`, using durable `authorized → sending → provider_accepted / uncertain / failed` state machines so crashes never cause blind resends.
- **Canonical PostgreSQL lock order (deadlock-free):**
  `QualificationRun` → `RecoveryControl` (worker) → `Customer` → `Deal` → `Quote` → `QuoteRequirements` / `InboundEvent` → `CompatibilityConfiguration` / `BusinessPolicy` / `DeliveryZone` (stable key) → `Product` (SKU order) → `Inventory` (SKU order) → `Order` → `Reservation` → `LineDiscount` / `EscalationCase`.
- **Database isolation & least privilege:**
  - `READ COMMITTED` enforced on every connection (`config/settings.py`) and verified by DB triggers on integrity-sensitive tables.
  - Separate `dealrescue_<env>` (DML-only runtime) and `dealrescue_<env>_owner` (DDL/migration-only) roles; `recovery.db_guard` checks cluster ID, data dir, port, DB name, durable purpose marker, and role on every connection and fails closed on mismatch.
  - Strictly read-only Retailer Operations Console (`dashboard`, `pipeline`, `inbox`, `deal_detail`, `catalogue`) performs zero DB writes and zero `FOR UPDATE`/`FOR SHARE` locks.

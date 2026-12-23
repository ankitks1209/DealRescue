<div align="center">
  <br />
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/brand_dark.svg" />
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/brand_light.svg" />
    <img alt="DealRescue AI" src="docs/assets/brand_light.svg" width="320" />
  </picture>

  <h3>Autonomous WhatsApp quotation recovery with deterministic commercial safeguards</h3>

  <p>
    Built for customized computer retailers on <strong>Kipps.AI</strong> (WhatsApp Agent &amp; Contacts/CMS),
    <strong>Django 5.2</strong>, and <strong>PostgreSQL 18.7</strong>.
  </p>

  <p>
    <a href="LICENSE"><img alt="License: MIT" src="https://img.shields.io/badge/License-MIT-1d4ed8?style=flat-square" /></a>
    <img alt="PostgreSQL Tests: 824/824" src="https://img.shields.io/badge/PostgreSQL%20Tests-824%2F824-0f172a?style=flat-square" />
    <img alt="Kipps.AI Track: Sales" src="https://img.shields.io/badge/Kipps.AI-Sales%20Track-2563eb?style=flat-square" />
    <img alt="Live Mode Default: Disabled" src="https://img.shields.io/badge/Live%20Mode-Disabled%20by%20Default-475569?style=flat-square" />
  </p>

  <p>
    <a href="https://www.youtube.com/watch?v=41EZF4P6TX4"><strong>Watch 5-Minute Walkthrough (YouTube)</strong></a> &nbsp;·&nbsp;
    <a href="#reproducible-local-setup"><strong>Quick Launch</strong></a> &nbsp;·&nbsp;
    <a href="docs/ARCHITECTURE.md"><strong>Architecture</strong></a> &nbsp;·&nbsp;
    <a href="docs/SCREENSHOTS.md"><strong>Screenshot Gallery</strong></a>
  </p>
</div>

---

> **Video Walkthrough (YouTube):** **[Watch the DealRescue AI Demo Walkthrough](https://www.youtube.com/watch?v=41EZF4P6TX4)**
> Full timed script: [docs/DEMO_SCRIPT.md](docs/DEMO_SCRIPT.md) · One-minute launch checklist: [docs/DEMO_CHECKLIST.md](docs/DEMO_CHECKLIST.md).

<br />

<div align="center">

| Recovery Quotation Savings | Retailer-Approved Max Savings | Accepted Source Verification |
| :---: | :---: | :---: |
| **30.5%** | **₹21,030** | **824 Passing Tests** |
| Demonstrated recovery scenario (`₹65,000 → ₹45,150`, OEM-verified) | Demonstrated retailer-approved discount scenario (`₹65,000 → ₹43,970`) | Real PostgreSQL 18.7 suite at the accepted source checkpoint (`edb0319`) |

</div>

<br />

<p align="center">
  <img src="docs/assets/screenshots/hero_operations_dashboard.png" alt="DealRescue AI Retailer Operations Dashboard showing a stalled ₹65,000 custom-PC quotation with 0 stock reserved" width="100%" />
</p>
<p align="center">
  <em>Retailer Operations Console against isolated <code>dealrescue_demo</code> — stalled ₹65,000 custom-PC quotation (not an order; 0 stock reserved).</em>
</p>

---

## Problem & Solution

When a custom-PC buyer receives an itemized ₹65,000 build quotation and goes silent, retailers lose high-value deals that standard e-commerce cart recovery cannot handle:

- **Blanket coupons destroy thin hardware margins** across CPUs, motherboards, RAM, SSDs, power supplies, and monitors.
- **Unguided substitutions break hardware compatibility** across sockets, chipsets, BIOS revisions, DDR4/DDR5 QVL, thermal limits, and PSU wattage.
- **Unconstrained chatbots fabricate commercial terms**, promising out-of-stock SKUs, unverified configurations, or unauthorized discounts.

**DealRescue AI separates conversational intelligence from commercial authority.** Kipps.AI conducts natural WhatsApp negotiations, handles native human handoff, and mirrors deal stages in Kipps Contacts. Django 5.2 and PostgreSQL 18.7 remain the sole authority for INR integer-paise pricing, line-level half-up GST, dual gross-margin floors, 7-area OEM compatibility verification, consent/`STOP` precedence, and atomic inventory reservations.

---

## Product Capabilities

### 1. Locked OEM Compatibility & Side-by-Side Quotation Optimization

Model-extracted customer constraints are treated as untrusted proposals (`REQUIREMENTS_UNCONFIRMED`) until the buyer explicitly replies `CONFIRM BR-...`. Only then does a locked `FOR SHARE` optimizer enumerate OEM-verified AMD AM4 and Intel LGA1700 builds, rejecting cheaper 8 GB builds that violate a 16 GB minimum and ranking feasible options by lowest payable price, preferences met, fewer changed roles, and canonical SKU order.

In the verified demonstration scenario (`DR-OEM-STALLED`, budget ≤ ₹54,000 incl. delivery, ≥ 16 GB RAM, verified PIN `560001`, customer owns monitor), DealRescue optimizes a **₹65,000.00** Ryzen 5 5600GT quotation into an OEM-verified **₹45,150.00** Intel Core i5-12400 build (including ₹249.99 delivery and GST) — **saving ₹19,850.00** without breaching retailer margin floors.

<p align="center">
  <img src="docs/assets/screenshots/feature_quotation_comparison.png" alt="Side-by-side comparison of ₹65,000 original quotation and ₹45,150 optimized quotation with component substitutions" width="100%" />
</p>

### 2. Explicit Confirmation, Atomic Inventory Reservation & Human Discount Control

Orders are created only upon exact customer acceptance (`CONFIRM Q-...`). Inside a single PostgreSQL transaction, DealRescue re-checks consent, expiry, margins, compatibility, and stock — creating a **`Payment pending`** order (never counted as collected revenue) and reserving exact component SKUs (`Inventory.reserved == SUM(active holds)` enforced by deferred triggers). Replaying the same confirmation returns `ALREADY_CONFIRMED` with zero duplicates.

When a customer requests an extra price concession (`DR-OEM-DISCOUNT`), DealRescue has **no autonomous discount tool**: it pauses automation, opens an Action Inbox case, and requires permission-gated Django Admin approval. An approved ₹1,000 net discount on `CPU-I5-12400` atomically supersedes `v2` and presents immutable replacement `Q-DR-OEM-DISCOUNT-v3` at **₹43,970.00** (saving **₹21,030.00** total); margin-breaching discounts are refused with `HTTP 403`.

<p align="center">
  <img src="docs/assets/screenshots/feature_order_reservation.png" alt="Confirmed payment-pending order at ₹45,150 with active 6-SKU inventory reservation and chronological audit trail" width="100%" />
</p>

> See **[docs/SCREENSHOTS.md](docs/SCREENSHOTS.md)** for additional genuine views, including the Simulated Customer Console, Retailer Action Inbox, and the ₹43,970 staff-approved discount replacement workflow.

---

## Recovery Workflow

```mermaid
flowchart LR
    A["1. Stalled Quotation<br/>Issued · ₹65,000<br/>0 stock reserved"] --> B["2. Compliant Outreach<br/>Consent &amp; STOP check<br/>1 initial send/deal"]
    B --> C["3. Confirmed Brief<br/>Customer replies<br/>CONFIRM BR-..."]
    C --> D["4. OEM Optimizer<br/>Locked FOR SHARE<br/>7-area compatibility"]
    D --> E["5. Immutable Offer<br/>₹45,150 incl. GST<br/>&amp; verified delivery"]
    E -->|Exact CONFIRM Q-...| F["6A. Atomic Order<br/>Payment pending<br/>6 core SKUs held"]
    E -->|Extra concession| G["6B. Retailer Inbox<br/>Automation paused<br/>Margin-safe discount"]
    G -->|Staff approves| E
```

---

## Kipps.AI Integration (`SAVE` → `ACTION` → `FOLLOW-UP`)

DealRescue integrates **both** Kipps platform pillars — **Kipps WhatsApp Agent** and **Kipps Contacts / CMS** — while keeping PostgreSQL as the sole commercial and consent authority.

### Automated 3-Stage Workflow

| Stage | Kipps Platform Pillar | Automated Backend Behavior |
| :--- | :--- | :--- |
| **SAVE** | **Kipps Contacts / CMS** | PostgreSQL persists customer, consent, stalled quotation, and confirmed requirements. `process_recoveries` / `sync_kipps_contacts` exact-matches the existing Kipps contact by normalized E.164 phone (rejecting ambiguous matches) and projects 6 non-sensitive `dr_*` custom fields and 5 `dealrescue-*` tags one-way outside DB transactions. |
| **ACTION** | **Kipps WhatsApp Agent** | Kipps invokes 7 Bearer-authenticated HTTPS endpoints (`config/urls_kipps_public.py`; Admin/Dashboard stay loopback-only `404`): `get_deal_context`, `find_alternatives`, `create_revised_quote`, `present_original_offer`, `confirm_order`, `escalate_deal`, and `close_recovery`. Price concessions escalate to the Action Inbox and Kipps native **`Assign to Human Agent`**. |
| **FOLLOW-UP** | **Worker + Contacts Filter** | `process_recoveries` dispatches compliant stalled-quote outreach, reconciles delivery status, and flags unpaid holds after 24h (`review_overdue`). `query_followup_segment()` filters `stalled`, `escalated`, and `order_pending` Kipps contacts via Tag UUIDs (`POST /api/v1/contacts/filter/`), excludes `dealrescue-opted-out`, and **independently revalidates local PostgreSQL consent** before action. |

<details>
<summary><strong>Seven Approved Kipps WhatsApp Functions &amp; Six Contacts Fields</strong></summary>

- **WhatsApp Functions (`POST /api/v1/kipps/...`):** `get_deal_context`, `find_alternatives`, `create_revised_quote`, `present_original_offer`, `confirm_order`, `escalate_deal`, `close_recovery`. No autonomous discount or inventory-release function exists.
- **Contacts Custom Fields:** `dr_deal_ref`, `dr_recovery_stage`, `dr_quote_ref`, `dr_quote_payable_inr`, `dr_order_ref`, `dr_escalation_case` (zero wholesale costs, margins, raw street addresses, or acceptance secrets).
- **Contacts Lifecycle Tags:** `dealrescue-stalled`, `dealrescue-recovery-active`, `dealrescue-escalated`, `dealrescue-order-pending`, `dealrescue-opted-out` (existing Kipps fields, unrelated tags, and staff assignees are preserved untouched).

</details>

---

## System Architecture

<p align="center">
  <img src="docs/assets/architecture.svg" alt="DealRescue AI System Architecture Diagram showing Kipps WhatsApp Agent, Kipps Contacts/CMS, Seven-Function Django Backend, PostgreSQL 18.7 Authority, and Retailer Operations Console" width="100%" />
</p>

See **[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)** for canonical PostgreSQL lock order, least-privilege `runtime`/`owner` role separation, and full endpoint contracts.

---

## Engineering Highlights & Testing

- **Deterministic Financial & Inventory Integrity:** Integer INR paise arithmetic, line-level half-up GST, independent merchandise and merchandise+delivery margin floors, deferred PostgreSQL triggers enforcing `Inventory.reserved == SUM(active holds)`, and frozen 7-area OEM compatibility fingerprints.
- **Strict Concurrency & Isolation:** Canonical PostgreSQL lock order across multi-connection races, per-customer session advisory locks and post-`PATCH` drift reconciliation for Contacts sync, least-privilege DML (`runtime`) vs. DDL (`owner`) database roles, and fail-closed `check_db_target` environment guards.
- **Automated Verification:** At the accepted source checkpoint (`edb03191095bd6df9c4166fb6159ce8de0ca6ba3`), **`824/824` automated PostgreSQL 18.7 tests** passed (`0` failures, `0` errors in `187.590 s`), covering real multi-connection concurrency, trigger invariants, consent/`STOP`/decline precedence, discount floors, and mocked-HTTP Contacts sync.
- **Stack:** Python `3.13.18` · Django `5.2.20` LTS · PostgreSQL `18.7` · Psycopg `3.3.10` · HTTPX `0.29.0` · self-contained server-rendered CSS (zero CDN/JS framework dependencies).

```sh
env -i PATH=/usr/bin:/bin:/opt/homebrew/bin HOME=$HOME USER=$USER \
  DEALRESCUE_ENV=test .venv/bin/python manage.py test recovery --noinput
```

---

## Reproducible Local Setup

Run the complete interactive custom-PC recovery and retailer discount intervention demo locally against an isolated `dealrescue_demo` PostgreSQL database (zero external API calls, ₹0 spend):

1. **Clone the repository and install pinned dependencies:**
   ```sh
   git clone https://github.com/ankitks1209/DealRescue.git
   cd DealRescue
   python3.13 -m venv .venv
   .venv/bin/python -m pip install -r requirements.txt
   .venv/bin/python -m pip check
   ```
2. **Initialize a project-local PostgreSQL 18.7 cluster (loopback port `5433`):**
   ```sh
   mkdir -p .pgrun
   initdb -D .pgdata --auth-local=peer --auth-host=scram-sha-256
   pg_ctl -D "$PWD/.pgdata" -l "$PWD/.pgrun/postgres.log" \
     -o "-p 5433 -c listen_addresses=127.0.0.1 -c unix_socket_directories=$PWD/.pgrun" -w start
   ```
3. **Configure isolated databases, roles, and local environment files:**
   - Provision `dealrescue_demo` / `dealrescue_test` / `dealrescue_dev` with separate `dealrescue_<env>` (DML-only) and `dealrescue_<env>_owner` (DDL-only) roles and durable purpose markers (`ALTER DATABASE ... SET dealrescue.purpose = '<env>'`; `ALTER SYSTEM SET dealrescue.cluster_id = '...'`).
   - Copy `.env.example` to `.env.demo` (and create `.env.demo.owner` with `DB_OWNER_USER` / `DB_OWNER_PASSWORD`, `chmod 0600`).
4. **Verify target identity, apply migrations, reset both OEM demos, and launch:**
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

Sign in at `http://127.0.0.1:8000/accounts/login/` as `demo-retailer` (using your local `.env.demo` password):
- **Operations Overview:** `http://127.0.0.1:8000/dashboard/`
- **Main Recovery Journey (`DR-OEM-STALLED`):** `http://127.0.0.1:8000/dashboard/demo-simulator/DR-OEM-STALLED/`
- **Retailer Discount Intervention (`DR-OEM-DISCOUNT`):** `http://127.0.0.1:8000/dashboard/demo-simulator/DR-OEM-DISCOUNT/`

---

## Live Qualification Status & Limitations

DealRescue separates **previously verified live Kipps provider evidence** from **isolated simulated commercial execution**:

| Capability | Status | Evidence & Scope |
| :--- | :--- | :--- |
| **Live WhatsApp Context (`Q0` / `Q1` / `Q3 Context-Only`)** | **Live Verified (`PASS`)** | Real WhatsApp inquiry → Kipps AI → Cloudflare HTTPS → `POST /api/v1/kipps/get_deal_context HTTP 200` returning `Q-LIVE-002` (`₹65,000`), private routes & other 6 functions `404` ([Q3 evidence](docs/evidence/q3_live_whatsapp_context.md)). |
| **Live Native Human Handoff (`Q4`)** | **Live Verified (`PASS`)** | Real `Assign to Human Agent` flipped `manual_reply_enabled: false → true` per thread, verified `251.5 s` zero-reply AI suspension (`0.0` credits), and restored cleanly ([Q4 evidence](docs/evidence/q4_live_native_handoff.md)). |
| **Live Kipps Contacts Sync & Filter (`Q5`)** | **Live Verified (`PASS`, Scoped)** | Provisioned 6 `dr_*` fields & 5 `dealrescue-*` tags; synced `DEAL-LIVE-002` (`waiting_idle`), verified `noop_already_synced` replay, dual `HTTP 200` read-back, and Tag-UUID filtering (`0.0` credits; [Q5 evidence](docs/evidence/q5_live_contacts_sync.md)). |
| **End-to-End Transactional Recovery** | **Simulated (`dealrescue_demo`)** | Full stalled quote → brief → optimization → immutable offer → `Payment pending` order + 6-SKU hold → staff discount verified with explicit `SIMULATED` badges. |
| **Live Proactive WhatsApp Templates (`Q2` / Full `Q3`)** | **Externally Blocked** | All 3 submitted Meta templates remain `PENDING` Meta review (`LIVE_MODE_ENABLED = False`). |

**Key limitations:** Live mode and Contacts sync default to `False`; live caller binding is scoped to a single-customer `QualificationRun` (not unrestricted multi-customer production auth); non-empty Contacts tag `PATCH` arrays are verified in mocked-HTTP tests only; orders are `Payment pending` (no online payment collection); wholesale costs, 8% margin floor, and stock counts are demonstration retailer settings.

Full qualification matrix and disclosures: **[docs/QUALIFICATION_SUMMARY.md](docs/QUALIFICATION_SUMMARY.md)** · **[docs/KNOWN_LIMITATIONS.md](docs/KNOWN_LIMITATIONS.md)**.

---

## Author & License

- **Author:** Ankit Kumar Singh
- **License:** [MIT License](LICENSE) (`Copyright (c) 2026 Ankit Kumar Singh`)
- **Provenance & Third-Party Notices:** Clean public release snapshot derived from accepted engineering checkpoint `edb03191095bd6df9c4166fb6159ce8de0ca6ba3` ([docs/RELEASE_PROVENANCE.md](docs/RELEASE_PROVENANCE.md)). Built with Django (BSD-3-Clause), PostgreSQL (PostgreSQL License), Psycopg 3 (LGPL-3.0), HTTPX/AnyIO/httpcore/h11 (BSD-3-Clause/MIT), and the Kipps.AI platform APIs.

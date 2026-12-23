# DealRescue AI — Final Submission Demonstration Script (4–5 Minutes)

> **Target duration:** **4 min 45 sec** (strictly ≤ 5:00).
> **Honesty boundary:** Clearly distinguish **genuine live WhatsApp / Kipps evidence** (Section 2 & Q4 handoff in Section 5) from the **controlled simulated commercial walkthrough** (Sections 3–4 on isolated `dealrescue_demo`, where `LIVE_MODE_ENABLED = False` and `SIMULATED` badges stay visible because Meta's three proactive WhatsApp templates are still `PENDING` review). Never claim collected revenue or full live transactional WhatsApp qualification.

---

## Pre-Recording Setup (1 Minute Before Recording)
Follow [docs/DEMO_CHECKLIST.md](DEMO_CHECKLIST.md) to reset both isolated demo deals (`prepare_stalled_demo --reset` and `prepare_discount_demo --reset`), launch `runserver 127.0.0.1:8000 --noreload` under `DEALRESCUE_ENV=demo`, log in as `demo-retailer`, and open these 4 tabs in order:
- **Tab 1:** `http://127.0.0.1:8000/dashboard/` (Operations Overview — shows `DR-OEM-STALLED` at `₹65,000.00` due now, `0` stock held)
- **Tab 2:** `http://127.0.0.1:8000/dashboard/demo-simulator/DR-OEM-STALLED/` (Simulated Customer Console for main recovery journey)
- **Tab 3:** `http://127.0.0.1:8000/dashboard/demo-simulator/DR-OEM-DISCOUNT/` (Simulated Customer Console for retailer intervention journey — pre-staged at presented `Q-DR-OEM-DISCOUNT-v2`, `₹45,150.00`)
- **Tab 4:** Redacted genuine live evidence window: [q3_live_whatsapp_context.md](evidence/q3_live_whatsapp_context.md) (Q3 live WhatsApp `Q-LIVE-002` `HTTP 200`), [q5_live_contacts_sync.md](evidence/q5_live_contacts_sync.md) (Q5 live Kipps CMS/Contacts sync & filter), and [q4_live_native_handoff.md](evidence/q4_live_native_handoff.md) (Q4 live native human handoff).

---

## Timed Shot-by-Shot Script

### 0:00 – 0:30 | Business Problem & DealRescue Introduction
- **Screen:** **Tab 1** (`http://127.0.0.1:8000/dashboard/`). Scroll briefly over the KPI strip and the **Stalled quotations** panel showing **`DR-OEM-STALLED`** (`Q-DR-OEM-STALLED-v1`, **`₹65,000.00`**, *"Not an order · 0 stock reserved"*).
- **Clicks:** Expand the itemized build disclosure on `DR-OEM-STALLED` to show the 7 genuine OEM components (Ryzen 5 5600GT, MSI B550M PRO-VDH WIFI, 16 GB DDR4, 1 TB NVMe, 550W Bronze PSU, Matrexx 40 case, LG 24" IPS monitor).
- **Narration:**
  > *"When a custom-PC buyer gets a ₹65,000 quotation and goes silent, a retailer faces an abandoned cart that can't be solved with a blanket coupon — random discounts break thin hardware margins, and random part swaps break socket, BIOS, and power compatibility. DealRescue AI recovers stalled quotations over WhatsApp by pairing Kipps.AI for conversation with a deterministic Django and PostgreSQL commercial engine that owns every price, tax, compatibility check, and stock reservation."*
- **Transition:** *"First, let's look at our genuine live WhatsApp integration with Kipps before walking through the complete end-to-end commercial journey."* → Switch to **Tab 4**.

---

### 0:30 – 1:00 | Genuine Live WhatsApp & Kipps CMS/Contacts Evidence (`Q-LIVE-002`)
- **Screen:** **Tab 4** — [q3_live_whatsapp_context.md](evidence/q3_live_whatsapp_context.md) and [q5_live_contacts_sync.md](evidence/q5_live_contacts_sync.md).
- **Points to highlight on screen:**
  - **Live WhatsApp (`Q3 context-only PASS`):** Real customer WhatsApp message from consenting `+91••••1209` → Kipps Agent (`+91••••3304`) → Cloudflare HTTPS → `POST /api/v1/kipps/get_deal_context HTTP/1.1" 200 1372`; AI replied with **`Q-LIVE-002`**, **`Issued`**, **`₹65,000`**, persisted `ProviderConversation #1` & `ProviderInboundMessage #5`, `5/5` private routes & `6/6` other functions `HTTP 404`, `0` mutations.
  - **Live Kipps CMS/Contacts (`Q5 PASS`, `0.0` credits):** Provisioned 6 `dr_*` custom fields & 5 `dealrescue-*` tags in `Personal-••••`; exact-matched & synced contact `e6995cd1-…` (`DEAL-LIVE-002`, `Q-LIVE-002`, `₹65,000`, truthful `waiting_idle`, preserving existing identity/fields); verified `noop_already_synced` replay, dual `HTTP 200` read-back, positive `dr_deal_ref` filter (`count=1`), and stalled-segment exclusion (`0` actionable).
- **Narration:**
  > *"Here is our live Kipps evidence across both WhatsApp and Contacts: a real WhatsApp inquiry triggered Kipps over HTTPS to call `get_deal_context`, returning HTTP 200 with persisted quotation `Q-LIVE-002` at ₹65,000. Independently of Meta templates, our Kipps Contacts sync provisioned six lifecycle custom fields and five tags, matched the customer contact, persisted `DEAL-LIVE-002` with zero credits used, and verified live filtering. Because our three proactive Meta templates are still pending Meta review, live mode stays off by default, and I will now run the full commercial recovery and retailer intervention loop interactively in our isolated demo environment using the exact same backend services."*
- **Transition:** Switch to **Tab 2** (`http://127.0.0.1:8000/dashboard/demo-simulator/DR-OEM-STALLED/`).

---

### 1:00 – 3:15 | Main Interactive Simulated Commercial Journey (`DR-OEM-STALLED`)
- **Screen:** **Tab 2** — `DR-OEM-STALLED` Simulated Customer Console (`SIMULATED CUSTOMER` banner visible, `Q-DR-OEM-STALLED-v1` = **`₹65,000.00`**, `0` messages yet).

1. **1:00 – 1:20 | Step 1 — Trigger Recovery Outreach**
   - **Click:** **`Run Recovery Outreach Cycle`** (Step 1).
   - **Expected screen:** Left thread shows outbound `dealrescue_initial_recovery_v1` for `Q-DR-OEM-STALLED-v1` (`₹65,000.00`) with IST expiry; deal badge changes to **`Recovery active`**.
   - **Narration:** *"Our recovery worker authorizes exactly one initial outreach for this stalled ₹65,000 quotation after checking consent, validity, and opt-out rules."*

2. **1:20 – 1:55 | Steps 2 & 3 — Customer Requirements & Explicit Brief Confirmation**
   - **Point out pre-filled Step 2 fields:** Budget **`₹54,000`** incl. delivery, Min RAM **`16 GB`**, Delivery to verified PIN **`560001`**, checkbox **`Customer already owns a monitor`** checked.
   - **Click:** **`Send Customer Message & Propose Brief`**.
   - **Expected screen:** Backend returns `REQUIREMENTS_UNCONFIRMED` and sends deterministic brief **`BR-DR-OEM-STALLED-r1`** in the thread.
   - **Click:** **`Send Confirmation & Run Optimization`** (Step 3 — submits exact `CONFIRM BR-DR-OEM-STALLED-r1`).
   - **Expected screen:** Step 4 populates ranked feasible candidates and the expanded **Rejected configurations** drawer:
     - **`#1 Intel Core i5-12400 + MSI PRO H610M-E DDR4 (16GB / 500GB)`** — **`₹45,150.00`** (`OEM Verified`, **`Saves ₹19,850.00`**)
     - **`#2 AMD Ryzen 5 5500GT + MSI B550M PRO-VDH WIFI (16GB / 500GB)`** — **`₹50,049.98`** (`OEM Verified`, **`Saves ₹14,950.02`**)
     - **`#3 Family B`** — explicitly labelled **`Synthetic demo fixture`** with the **Catalogue scope note** explaining zero silent filtering.
     - **Rejected:** Both cheaper 8 GB builds (`₹40,590`, `₹45,489.98`) rejected for **`RAM below minimum (8 GB < 16 GB)`**, and both Ryzen 5600GT builds rejected for **`Over budget`**.
   - **Narration:** *"DealRescue never optimizes on unconfirmed chatbot guesses — the customer explicitly confirms `BR-DR-OEM-STALLED-r1`. Then our locked optimizer evaluates every verified configuration: it rejects cheaper 8 GB builds that break the 16 GB requirement, rejects over-budget builds, and ranks an OEM-verified Intel i5-12400 build #1 at ₹45,150 including delivery and GST — saving ₹19,850."*

3. **1:55 – 2:40 | Steps 4, 5 & 6 — Present Revised Quote, Exact Acceptance & Atomic Reservation**
   - **Click:** **`Create & Present`** on Candidate **`#1`** (`₹45,150.00`).
   - **Expected screen:** Thread displays immutable **`Q-DR-OEM-STALLED-v2`** (`₹45,150.00`, itemized 6 parts + PIN 560001 delivery + `CONFIRM Q-DR-OEM-STALLED-v2`).
   - **Click:** **`Send Acceptance & Reserve Stock`** (Step 5 — sends exact `CONFIRM Q-DR-OEM-STALLED-v2`).
   - **Expected screen:** Green confirmation banner; Order **`ORD-...`** at **`₹45,150.00`**, **`Payment pending · not revenue`**, holding **`CASE-MATREXX40×1, CPU-I5-12400×1, MB-H610M-E-D4×1, PSU-A550BN-550W×1, RAM-LPX-16G-3200×1, SSD-SN580-500G×1`** (monitor **`0`** reserved!).
   - **Click:** **`Replay Exact Confirmation (Verify Idempotency)`**.
   - **Expected screen:** Banner confirms **`ALREADY_CONFIRMED`** — `0` duplicate orders and `0` duplicate stock holds.
   - **Narration:** *"Only when the customer sends the exact `CONFIRM Q-DR-OEM-STALLED-v2` does one PostgreSQL transaction recheck consent, margins, compatibility, and stock — creating a payment-pending order and reserving the exact six core components while leaving the removed monitor unreserved. Replaying the same confirmation is strictly idempotent."*

4. **2:40 – 3:15 | Inspect Retailer Deal Workspace**
   - **Click:** **`Inspect Retailer Deal Workspace`** (top button).
   - **Expected screen:** `/dashboard/deals/DR-OEM-STALLED/` showing the 5-step completed rail, **`Optimized Quotation Savings: ₹19,850.00`**, aligned side-by-side `₹65,000.00 → ₹45,150.00` quote comparison, component substitutions/removal table, and OEM 7-area compatibility evidence.
   - **Narration:** *"On the Retailer Workspace, staff see the exact component diff, OEM 7-area verification evidence, active 6-SKU reservation, and complete audit trail."*
- **Transition:** *"Now what happens if a customer asks for an extra price discount?"* → Switch to **Tab 3**.

---

### 3:15 – 4:15 | Retailer Intervention & Commercial Control (`DR-OEM-DISCOUNT`)
- **Screen:** **Tab 3** (`http://127.0.0.1:8000/dashboard/demo-simulator/DR-OEM-DISCOUNT/`), pre-staged at presented `Q-DR-OEM-DISCOUNT-v2` (`₹45,150.00`).

1. **3:15 – 3:30 | Customer Requests Extra Concession (Zero Autonomous Discount)**
   - **Click:** Scroll to **Step 4B** and click **`Send Concession Request (Escalate to Retailer)`**.
   - **Expected screen:** Crimson **Open Retailer Intervention** banner (`CASE-...`, `Price concession requested`, **`Simulated only (not verified)`**); zero discounts created; automation paused.
   - **Narration:** *"DealRescue refuses to invent discounts. It pauses automation, opens a durable escalation case, and routes it to the Retailer Action Inbox."*

2. **3:30 – 3:55 | Retailer Action Inbox → Permission-Gated Discount Approval**
   - **Click:** **`Open Action Inbox`** → inspect `DR-OEM-DISCOUNT` card showing `Q-DR-OEM-DISCOUNT-v2` (`₹45,150.00`), customer budget hint (`₹44,000`), and **`Simulated only (not verified)`**.
   - **Click:** **`Approve Line Discount`** (pre-fills `?source_quote=...` in Django Admin).
   - **Action in Admin:** Select **`CPU-I5-12400`**, enter `100000` paise (`₹1,000.00` net), enter reason `"Retailer approved ₹1,000 net loyalty concession"`, click **`Save`**. *(Optional 5-second mention: "An excessive ₹3,000 discount that breaches our 8% margin floor is refused with HTTP 403.")*
   - **Expected screen:** Admin success message: **`Replacement offer Q-DR-OEM-DISCOUNT-v3 presented to the customer.`**
   - **Narration:** *"Authorized staff review margin compliance and approve an exact ₹1,000 net discount on the CPU. DealRescue atomically resolves the case, supersedes v2, and presents immutable replacement quotation `Q-DR-OEM-DISCOUNT-v3` at ₹43,970 — saving ₹21,030 total."*

3. **3:55 – 4:15 | Customer Explicit Confirmation of Replacement Quote**
   - **Action:** Return to **Tab 3** (`DR-OEM-DISCOUNT` Simulator — reload), show **`Q-DR-OEM-DISCOUNT-v3` (`₹43,970.00`)** with `(retailer discount INR 1,000.00 before tax)` in the thread, and click **`Send Acceptance & Reserve Stock`**.
   - **Expected screen:** Persistent `Payment pending` order at **`₹43,970.00`**, 6 Intel SKUs reserved.
   - **Narration:** *"The customer confirms `Q-DR-OEM-DISCOUNT-v3` explicitly, locking in the ₹43,970 payment-pending order and inventory hold."*

---

### 4:15 – 5:00 | Architecture, Safeguards, Genuine Q4 Native Handoff & Closing
- **Screen:** Switch briefly to **Tab 4** (or [q4_live_native_handoff.md](evidence/q4_live_native_handoff.md)) and then back to **Tab 1** (`/dashboard/`).
- **Narration:**
  > *"Behind the scenes, every commercial rule is enforced in PostgreSQL 18.7 with least-privilege runtime/owner roles, compatibility triggers, serialized lock ordering, and full audit logs. Our Kipps CMS/Contacts sync projects authoritative deal stages and follow-up segments without ever trusting CRM tags as consent. On live Kipps WhatsApp, we also runtime-verified native `Assign to Human Agent` handoff — flipping `manual_reply_enabled` to `true` on the customer thread only, keeping AI silent for over four minutes with zero credit spend, and restoring cleanly. Everything runs at ₹0 hosting cost (`498.9` Kipps credits remaining), with transparent separation between genuine live evidence and isolated simulated transactions. That's DealRescue AI: autonomous WhatsApp sales recovery with deterministic commercial control."*

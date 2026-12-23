# DealRescue AI — Known Limitations & External Dependencies

DealRescue prioritizes **truthful disclosure** over overstated demos. Every known limitation and external dependency as of **23 December 2026** is listed below.

---

## 1. Live WhatsApp Transactional Qualification (`Q2` / Full `Q3`) — Externally Blocked
- All three submitted WhatsApp templates (`dealrescue_recovery_outreach_v1` [Marketing], `dealrescue_requirement_brief_v1` [Utility], `dealrescue_offer_terms_v1` [Utility]) remain **`PENDING` Meta review**, and `₹0` Meta template billing verification has not yet run.
- Because DealRescue enforces verified backend-rendered presentation before accepting requirement briefs or quotation confirmations, **live transactional WhatsApp execution remains disabled (`LIVE_MODE_ENABLED = False`)**.
- What **is** live-verified today (`₹0` spend, `498.9` Kipps credits remaining): `Q0` API discovery, `Q1` WhatsApp → HTTPS function round trip (`2.43 ms` backend), `Q3 context-only` (`get_deal_context` returning `HTTP 200` / `Q-LIVE-002` / `₹65,000` on real WhatsApp), `Q4` native `Assign to Human Agent` AI suspension (`251.5 s`, `0.0` credits) and restoration, and `Q5` scoped Kipps CMS/Contacts sync (`6` custom fields, `5` lifecycle tags, exact-phone `PATCH` on `DEAL-LIVE-002`, `noop_already_synced` replay, dual read-back `HTTP 200`, positive custom-field filter & tag-UUID stalled-segment exclusion at `0.0` credits). `KIPPS_CONTACTS_SYNC_ENABLED` also defaults to `False`.

## 2. Single-Customer Live Caller Binding (Not Production Multi-Customer Auth)
- Q1 proved that Kipps API Functions inject **zero** signed customer phone, conversation UUID, or inbound message ID metadata into outbound webhook/function requests.
- To prevent cross-customer impersonation without trusting model-supplied phone numbers, live mode requires a single open `QualificationRun` and syncs authoritative inbound messages from the Kipps Developer API — failing closed if conflicting recent customer activity is detected.
- **Implication:** Safe for restricted single-customer qualification, **not** production multi-customer concurrency until the messaging provider supplies cryptographically authenticated per-request caller/conversation metadata.

## 3. Genuine OEM Specs vs. Demonstration Retailer Assumptions
- **Genuine OEM data:** The 12 components and 6 cross-platform AMD AM4 + Intel LGA1700 builds loaded by `manage.py load_live_catalogue` use manufacturer specifications, OEM part numbers, BIOS prerequisites, 7-area compatibility coverage, and observed Indian retail prices (verified 23 Dec 2026).
- **Demonstration-only assumptions:** Retailer wholesale costs, the `8%` (`800` bps) minimum gross-margin floor, fixed local delivery fee (`₹249.99` incl. 18% GST — `₹211.86` net + `₹38.13` tax — for PIN `560001`), and starting inventory counts are explicitly demonstration-only settings, not live ERP data.
- **Synthetic fixtures in `dealrescue_demo`:** Seeded synthetic builds (`Family A`, `Family B`) coexist in `dealrescue_demo` alongside OEM builds and are quarantined automatically when `LIVE_MODE_ENABLED = True`. In demo views, they are explicitly badged **`Synthetic demo fixture`** with a **Catalogue scope note** rather than silently filtered out of bounded optimization.

## 4. Observed Kipps / LLM Turn Latency & Transient Error
- Measured live WhatsApp turn latency in Kipps ranged from **`66 s` to `137 s`** (while DealRescue's own backend processed requests in **`2.43 ms`**).
- One transient Kipps AI error (*"Oops! Something went wrong while processing your message"*, 02:33 IST) occurred with no function call attempted; root cause inside Kipps/Gemini was not exposed by Kipps's API.

## 5. Simulated Message Storage (`TextField`) vs. Actual Meta Template Limits & Live Tag `PATCH` Format
- Stage 8C.3 added forward-only migration `0026_simulatedmessage_body_text` widening **simulated-only** `SimulatedMessage.body` from `CharField(max_length=1000)` to `TextField()` so 6–7-component discounted OEM replacement quotations (`1,038` chars) persist cleanly during local simulation.
- **Critical boundary:** Wider simulated message storage is **not** evidence that Meta WhatsApp templates accept arbitrary or >1,024-character bodies/parameters. Live template parameter sizing remains governed strictly by Meta's WhatsApp Business API template limits and must be validated during Q2/transactional Q3 once templates are approved.
- **Unverified live non-empty Contacts tag `PATCH` wire format:** Because `DEAL-LIVE-002` was truthfully in `waiting_idle` during live Q5 (`tags: []`), attaching non-empty lifecycle tag arrays (e.g., `["dealrescue-stalled"]`) via `PATCH /api/v1/contacts/contacts/{id}/` is verified in mocked-HTTP PostgreSQL tests and must be confirmed against live Kipps before enabling `KIPPS_CONTACTS_SYNC_ENABLED = True`.

## 6. Stage 8C.5A Independent Acceptance Complete (`dealrescue_dev` Migration `0026` Intentionally Deferred)
- Stage 8C.3's core-freeze exceptions (`discounts.approve()` escalated-deal resumption and simulated-only migration `0026_simulatedmessage_body_text`) and Q5 Kipps Contacts integration passed Stage 8C.5A independent Mode C re-acceptance (`ACCEPT`, `0` Category 1, `0` Category 2; **`824/824`** PostgreSQL 18.7 tests OK; [docs/RELEASE_PROVENANCE.md](RELEASE_PROVENANCE.md)).
- Migration `0026` is applied to `dealrescue_demo` and `dealrescue_test_run`; `dealrescue_dev` remains intentionally untouched at `0025` until explicitly authorized.

## 7. No Payment Collection / No Revenue Claim
- DealRescue never collects payments, integrates courier APIs, or claims collected revenue. Confirmed orders carry `payment_status = "pending"` and a 24-hour computed `review_overdue` flag for staff follow-up and manual atomic reservation release.

## 8. Hackathon Second-Channel Discrepancy & Browser Coverage
- **Second-channel clarification:** The official Kipps hackathon website specifies **WhatsApp Agent (mandatory)**, **Voice Agent (optional bonus)**, and **≥3 automated steps**; a newer organizer reminder mentioned *"both channels"*. Tracked as an unresolved submission clarification; Voice AI and Web Chatbot remain deferred to preserve architectural focus.
- **Browser verification:** Automated Chromium CDP verification passed across `1440×900`, `1280×800`, `720×900`, and `390×844` viewports with zero console errors or horizontal overflow; Safari/WebKit automation remains deferred (macOS *Allow Remote Automation* disabled), and manual screen-reader (VoiceOver/NVDA) testing remains unexecuted.

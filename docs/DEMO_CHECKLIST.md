# DealRescue AI — Demonstration Launch Checklist

> **Scope:** Repeatable local demonstration against isolated **`dealrescue_demo`** (`LIVE_MODE_ENABLED = False`, `₹0` spend). Never modifies `dealrescue_dev` or `DEAL-LIVE-002`.

---

## 1. PostgreSQL Readiness
Confirm the project-local PostgreSQL 18.7 cluster is running on loopback port `5433`:
```sh
pg_ctl -D "$PWD/.pgdata" status || \
  pg_ctl -D "$PWD/.pgdata" -l "$PWD/.pgrun/postgres.log" \
    -o "-p 5433 -c listen_addresses=127.0.0.1 -c unix_socket_directories=$PWD/.pgrun" -w start
```
Verify target cluster identity (read-only):
```sh
env -i PATH=/usr/bin:/bin:/opt/homebrew/bin HOME=$HOME USER=$USER \
  DEALRESCUE_ENV=demo .venv/bin/python manage.py check_db_target
```
Expected: `verdict: PASS`, `db_name: dealrescue_demo`, `purpose: demo`.

## 2. Demo Migration Prerequisite
Verify migrations (through `0026_simulatedmessage_body_text`) are applied on `dealrescue_demo` (if pending, apply using the explicit `owner` role — do **not** touch `dealrescue_dev`):
```sh
env -i PATH=/usr/bin:/bin:/opt/homebrew/bin HOME=$HOME USER=$USER \
  DEALRESCUE_ENV=demo DEALRESCUE_DB_ROLE=owner .venv/bin/python manage.py migrate --check
```
*(If unapplied migrations are reported, run the same command without `--check`.)*

## 3. Reset Both Isolated Demo Deals (Non-Destructive to Other Records)
Run both repeatable preparation commands in `dealrescue_demo`:
```sh
env -i PATH=/usr/bin:/bin:/opt/homebrew/bin HOME=$HOME USER=$USER \
  DEALRESCUE_ENV=demo .venv/bin/python manage.py prepare_stalled_demo --reset

env -i PATH=/usr/bin:/bin:/opt/homebrew/bin HOME=$HOME USER=$USER \
  DEALRESCUE_ENV=demo .venv/bin/python manage.py prepare_discount_demo --reset
```
Expected JSON outputs:
- `DR-OEM-STALLED`: `"status": "prepared"`, `"quote_ref": "Q-DR-OEM-STALLED-v1"`, `"total_payable_paise": 6500000`, `"eligible_now": true`.
- `DR-OEM-DISCOUNT`: `"status": "prepared"`, `"deal_status": "recovery_active"`, `"v2_quote_ref": "Q-DR-OEM-DISCOUNT-v2"`, `"v2_total_payable_paise": 4515000`.

## 4. Environment Isolation Verification
- Confirm `LIVE_MODE_ENABLED = False` in `config/settings.py`.
- Confirm no Cloudflare tunnel and no public listener on `:8009` are running (`lsof -iTCP:8009 -sTCP:LISTEN` returns nothing).
- Confirm `DEALRESCUE_ENV=demo` is used exclusively for the demo server.

## 5. Launch Local Demo Server
```sh
env -i PATH=/usr/bin:/bin:/opt/homebrew/bin HOME=$HOME USER=$USER \
  DEALRESCUE_ENV=demo .venv/bin/python manage.py runserver 127.0.0.1:8000 --noreload
```

## 6. Retailer Login
1. Open `http://127.0.0.1:8000/accounts/login/`.
2. Sign in as username **`demo-retailer`** using `DEMO_STAFF_PASSWORD` from local `.env.demo` (never display or paste credentials on camera).
3. Verify the top utility bar shows `DEMO`, `demo-retailer`, and the amber `SIMULATED` transport banner.

## 7. Browser Tabs to Open Before Recording
1. **Tab 1 — Operations Overview:** `http://127.0.0.1:8000/dashboard/`
2. **Tab 2 — Main Recovery Console:** `http://127.0.0.1:8000/dashboard/demo-simulator/DR-OEM-STALLED/`
3. **Tab 3 — Intervention Console:** `http://127.0.0.1:8000/dashboard/demo-simulator/DR-OEM-DISCOUNT/`
4. **Tab 4 — Genuine Live Evidence:** [q3_live_whatsapp_context.md](evidence/q3_live_whatsapp_context.md), [q5_live_contacts_sync.md](evidence/q5_live_contacts_sync.md) & [q4_live_native_handoff.md](evidence/q4_live_native_handoff.md)

## 8. Expected Starting State
- **Tab 1 (`/dashboard/`):** `DR-OEM-STALLED` visible under **Stalled quotations** (`Q-DR-OEM-STALLED-v1`, **`₹65,000.00`**, `Due now`, *"Not an order · 0 stock reserved"*).
- **Tab 2 (`DR-OEM-STALLED`):** `0` simulated messages; Step 1 **`Run Recovery Outreach Cycle`** enabled (`Due now`).
- **Tab 3 (`DR-OEM-DISCOUNT`):** Chronological thread ending at presented **`Q-DR-OEM-DISCOUNT-v2`** (**`₹45,150.00`**); Step 4B **`Send Concession Request (Escalate to Retailer)`** enabled; `0` open cases on `DR-OEM-DISCOUNT`, `0` orders on `DR-OEM-DISCOUNT`.

## 9. Recovery Procedure If Interrupted Mid-Demo
No manual DB edits or destructive wipes are ever needed:
- If `DR-OEM-STALLED` was partially advanced, re-run **only**:
  ```sh
  env -i PATH=/usr/bin:/bin:/opt/homebrew/bin HOME=$HOME USER=$USER \
    DEALRESCUE_ENV=demo .venv/bin/python manage.py prepare_stalled_demo --reset
  ```
  Then refresh **Tab 1** and **Tab 2**.
- If `DR-OEM-DISCOUNT` was partially advanced (even after approving a discount or confirming `v3`), re-run **only**:
  ```sh
  env -i PATH=/usr/bin:/bin:/opt/homebrew/bin HOME=$HOME USER=$USER \
    DEALRESCUE_ENV=demo .venv/bin/python manage.py prepare_discount_demo --reset
  ```
  Then refresh **Tab 3**.
- When finished recording, stop `runserver` with `Ctrl+C`.

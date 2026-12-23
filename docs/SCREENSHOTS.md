# Product Screenshot Gallery

All screenshots below are genuine Chromium captures from the running DealRescue Django + PostgreSQL application against the isolated `dealrescue_demo` database (`LIVE_MODE_ENABLED = False`). Simulated customer interactions remain explicitly labeled **`SIMULATED`**; no provider screenshots or commercial outcomes are fabricated.

---

## Primary Product Views (`1600×1000`)

### Retailer Operations Overview
Stalled ₹65,000 custom-PC quotation (`DR-OEM-STALLED`), live KPI summary, and itemized 7-component build disclosure (*Not an order · 0 stock reserved*).

![Retailer Operations Dashboard](assets/screenshots/hero_operations_dashboard.png)

### Side-by-Side Quotation Optimization (`₹65,000 → ₹45,150`)
Persisted original vs. optimized quotation comparison with line-level GST, verified PIN `560001` delivery (`₹249.99`), and exact component substitutions/removals.

![Optimized Quotation Comparison](assets/screenshots/feature_quotation_comparison.png)

### Confirmed Payment-Pending Order & 6-SKU Inventory Reservation
Atomic PostgreSQL order confirmation (`Payment pending · not revenue`), active 6-SKU hardware reservation (removed monitor unreserved), OEM compatibility verification, and persisted audit history.

![Confirmed Payment-Pending Order and Inventory Reservation](assets/screenshots/feature_order_reservation.png)

---

## Additional Workflow Views

### Stalled Quotation Detail (Before Outreach)
Initial deal workspace before recovery outreach begins, showing `0` stock reserved and awaiting customer requirement confirmation.

![Stalled Quotation Workspace](assets/screenshots/02_stalled_quotation_workspace.png)

### Simulated Customer Console & Requirement Confirmation
Interactive recovery console showing outbound outreach, deterministic `BR-...` requirement brief confirmation, ranked OEM candidates, and rejected 8 GB / over-budget builds.

![Simulated Customer Console](assets/screenshots/03_optimized_alternatives_console.png)

### Retailer Action Inbox (Escalations & Human Review)
Price-concession escalation (`DR-OEM-DISCOUNT`) with automation paused, explicit **`Simulated only (not verified)`** handoff status, and one-click permission-gated discount approval.

![Retailer Action Inbox](assets/screenshots/05_action_inbox_escalation.png)

### Staff-Approved Line Discount Replacement (`₹43,970` · Saves `₹21,030`)
Full deal workspace after an authorized retailer approves a ₹1,000 net CPU discount on `CPU-I5-12400`, superseding `v2` and presenting immutable `Q-DR-OEM-DISCOUNT-v3` (`₹43,970.00`).

![Staff-Approved Discount Replacement Order](assets/screenshots/06_discount_replacement_order.png)

---

[← Back to README](../README.md)

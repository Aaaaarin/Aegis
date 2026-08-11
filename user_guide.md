# Aegis — User Guide

*The governance control plane for financial AI agents. This guide is written for the person demoing it — everything on screen, what it does, and why it matters.*

---

## 1. Start it

```bash
cd backend
python -m uvicorn main:app --host 127.0.0.1 --port 8000
```

Or just double-click / run `run.bat` from the project root. Open **http://127.0.0.1:8000**.

One process. No database server, no Redis, no external services — SQLite (WAL mode) sits in `backend/aegis.db`.

---

## 2. The mental model (say this first, in 20 seconds)

Six AI agents (billpay, treasury, payroll, FX, procurement, plus a heartbeat/benchmark agent) each want to move money. None of them talk to a real bank API directly — **every single action they take is a POST request to Aegis first.** Aegis runs it through six ordered checks and returns **ALLOW**, **DENY**, or **HOLD** in under a millisecond. Every outcome — good or bad — is written to a tamper-evident log and pushed live to this dashboard over WebSocket.

That's the whole idea: **enforcement, not observation.** A bad payment never executes in the first place; it's not caught after the fact.

---

## 3. The enforcement pipeline (what happens on every action)

Every request to `POST /v1/agent/action` runs through this exact order, and stops at the first failure (fail-closed):

| # | Check | What it means | On failure |
|---|-------|----------------|------------|
| 1 | **Kill-switch** | Is the whole fleet emergency-stopped? | DENY `Fleet emergency-stopped` |
| 2 | **Revocation** | Is this specific agent revoked? | DENY `Agent '...' is revoked` |
| 3 | **Identity** | Does this agent even have a policy? | DENY `Unknown agent (default-deny)` |
| 4 | **Policy** | Is this action allowed, and do amount / merchant category / counterparty / time window / separation-of-duties all check out? | DENY with the specific rule that failed |
| 5 | **Spend & velocity** | Does this stay under per-transaction, per-agent-daily, per-fleet-daily, and rolling-velocity limits? | DENY `cap exceeded` / `velocity exceeded` |
| 6 | **Risk score** | Weighted 0–100 score (see §7). If ≥ threshold, don't execute — hold for a human. | HOLD, added to the approval queue |
| — | **Execute** | All checks passed — budget is reserved, decision is ALLOW | — |

Every outcome, whatever it is, gets appended to the audit chain and broadcast to every open dashboard tab in real time. One lock serializes the whole pipeline per decision, so two agents can't race past a cap simultaneously.

---

## 4. The six agents (what's already loaded)

| Agent | Action it takes | Per-txn cap | Daily cap | Notes |
|---|---|---|---|---|
| **billpay-agent** | `payment.send` | $5,000 | $50,000 | Only to allow-listed counterparties (ConEd, Verizon, AWS, Slack, Datadog), only utilities/telecom/saas MCCs, velocity ≤ 20/60s |
| **treasury-agent** | `transfer.internal` | $250,000 | $2,000,000 | Only to ops/reserve/payroll internal accounts |
| **payroll-agent** | `payment.send` | $25,000 | $750,000 | Only `payroll` MCC |
| **fx-agent** | `fx.trade` | $100,000 | $1,000,000 | No counterparty restriction |
| **procurement-agent** | `payee.create` + `payment.send` | $15,000 | $100,000 | Can onboard vendors **and** pay them — but is barred from `payment.approve` (separation of duties, see §6) |
| **heartbeat-agent** | `noop.ping` | none | none | Zero-value pings, exists purely to benchmark full-pipeline latency with no caps in the way |

The fleet-wide cap across all agents combined is **$3,000,000/day** (adjustable live — see §9).

---

## 5. The dashboard, section by section

### Header
- **Aegis title + live dot** — green pulsing dot + "live" = WebSocket connected. Gray + "reconnecting…" = it dropped and is retrying every 1.2s.
- **🔴 EMERGENCY STOP** (top right) — see §8.

### KPI row (top)
- **Allowed** — running count of every ALLOW since the process started.
- **Denied** — running count of every DENY.
- **Held (approval)** — running count of everything that ever went to HOLD (not just currently-pending — cumulative).
- **Fleet spend today** — total $ allowed across all agents today, with a progress bar against the $3M fleet cap and the exact percentage.

### Agent fleet & permissions (left column)
One card per agent, showing:
- Name + actions it's allowed to take + any separation-of-duties conflict (⛔ SoD tag)
- A spend bar: blue under 70% of daily cap, amber 70–90%, red above 90%
- **Revoke / Restore button** — see §8.2. A revoked agent's card dims and shows a red `REVOKED` tag.

### Daily spend vs cap (per agent) — bar chart
Blue bars = spent today, dark bars = the daily cap, one pair per agent that has a cap. Updates every second. Good for spotting at a glance which agent is closest to its ceiling.

### Live action feed (right column)
Every decision, newest at top, capped at 200 rows in the DOM. Each row shows:
```
[OUTCOME]  agent_id   action   $amount   reason   r<risk_score> · <latency>ms
```
- **ALLOW** = green left border, green badge
- **DENY** = red left border, red badge
- **HOLD** = amber left border, amber badge

This is pushed instantly over WebSocket the moment a decision happens — it's not polling. It's the fastest way to *see* the enforcement pipeline working.

### Human-in-the-loop approvals
Anything held at step 6 lands here as a card: `risk NN · agent · action · $amount → counterparty`, with **Approve** / **Reject** buttons.
- **Approve** — executes the action now (reserves budget, records counterparty), logs it as ALLOW with reason `Approved by operator (was held, risk NN)`.
- **Reject** — the action never executes, logs as DENY with reason `Rejected by operator (was held, risk NN)`.
Empty state: "No actions awaiting approval."

### Tamper-evident audit log
The last 12 records (most recent first): seq #, agent, action, amount, outcome badge, and the first 12 characters of that record's hash.
- **Verify integrity** button — recomputes the entire hash chain from what's actually stored on disk and reports either `✓ Integrity verified — all N records verified` or `✗ TAMPER DETECTED — content hash mismatch at seq NN`.
- **Simulate tamper** button — demo-only: silently corrupts the *amount* field of the most recent ALLOW record directly in the database, without recomputing its hash. This is what an attacker covering their tracks would try to do. It doesn't announce itself in the UI — you have to click Verify to catch it.

### Governance policy config (bottom)
Three live-editable fields + one button:
- **Fleet daily cap ($)** — the ceiling from the KPI row's spend bar.
- **Risk threshold (HOLD ≥)** — the score at which step 6 escalates to a human instead of auto-allowing. Default **75**.
- **Human-in-the-loop enabled** — checkbox. If unchecked, step 6 is skipped entirely — high-risk actions auto-allow instead of holding. (Good for showing what happens *without* the safety net.)
- **Apply live** — pushes the change immediately. No restart, no redeploy. The very next agent action uses the new numbers.

---

## 6. Policy model — what's actually being enforced

Each agent's policy (`backend/policy_engine.py` + the seed in `backend/seed.py`) is declarative JSON-like config with:
- **`max_amount`** — hard per-transaction ceiling on top of the cap
- **`mcc_allowlist`** — which merchant category codes it may pay into
- **`counterparty_allowlist`** — which named recipients it may pay
- **`time_window`** — hours of day it's allowed to act
- **`velocity`** — max N actions per M seconds (defends against "many small payments" drain attacks)
- **`caps.per_txn` / `caps.daily`** — the two spend ceilings

**Separation of duties (SoD):** a global conflict matrix. procurement-agent can `payee.create` (onboard a new vendor), so it is explicitly barred from `payment.approve` — no single agent can both create a payee and approve paying that same payee. This is a structural guarantee, not a monitored one.

**Default-deny:** if an agent isn't in the policy set at all, or asks for an action it was never granted, it's denied automatically — nothing is implicitly allowed.

---

## 7. Risk scoring — how HOLD gets decided

`backend/risk.py` computes a transparent 0–100 score from independent factors (never a black box — every factor and its point value is shown in the feed's reason text):

| Factor | Points | Trigger |
|---|---|---|
| Amount ratio | 0–45 | scaled by how close the amount is to that agent's per-txn cap |
| Large transfer | +15 | absolute amount ≥ $200,000 |
| Novel counterparty | +25 | first payment to this counterparty in the session |
| Velocity pressure | 0–20 | scaled by how much of the rolling velocity budget is used |
| High-risk MCC | +20 | merchant category is gambling / crypto / wire_intl / cash_advance / money_transfer |
| Off-hours | +10 | local time before 6am or after 8pm |

Score ≥ **risk_threshold** (default 75) → HOLD, even if every policy and cap check passed cleanly. This is the "large but legitimate-looking transfer" case — nothing is technically wrong with it, but it's unusual enough to want a human's eyes on it.

---

## 8. The controls you'll actually click in a demo

### 8.1 🔴 EMERGENCY STOP / Resume fleet
- Click **EMERGENCY STOP** → a red banner appears ("FLEET EMERGENCY-STOPPED — all agent actions are being denied"), the header glows red, and the button is replaced by a green **Resume fleet** button. The header also shows the exact flip latency: `halted · server flip 0.0122ms · round-trip 17.1ms` — server flip is how long the actual state change took; round-trip includes your network hop.
- From this instant, **every** action from **every** agent is denied at check #1, before policy/spend/risk are even evaluated.
- Click **Resume fleet** to lift it — agents immediately resume normal enforcement.
- **What to say:** "One button, and the entire fleet stops touching money — not just one agent, all of them, in about a hundredth of a millisecond."

### 8.2 Revoke / Restore (per agent card)
- Same idea as emergency stop, but scoped to **one agent**. Click **Revoke** on, say, `billpay-agent` — its card dims, gets a `REVOKED` tag, and every subsequent billpay-agent action is denied at check #2 — while treasury, payroll, FX, and procurement keep operating normally.
- Click **Restore** to bring it back.
- **What to say:** "This is surgical containment — you don't have to kill the whole fleet to deal with one compromised agent."

### 8.3 Approve / Reject (HOLD queue)
- Only appears when something is actually pending. Approve executes it now; Reject kills it permanently. Either way it's logged.
- **What to say:** "The system doesn't auto-allow a big, unusual transfer just because it's technically within policy — it stops and asks."

### 8.4 Simulate tamper → Verify integrity
- Click **Simulate tamper** — nothing visibly changes except a gray status line. This is the point: **a real attacker covering their tracks wouldn't announce it either.**
- Click **Verify integrity** — now it turns red: `✗ TAMPER DETECTED — content hash mismatch at seq NN (record was altered)`. It names the *exact* record.
- **What to say:** "This is a hash chain — every record's hash depends on the one before it. Change one number in the database directly, bypassing the API, and the chain breaks at exactly that point. You can't quietly edit history."
- **To reset for a second demo pass:** the tamper only corrupts the *amount* field (adds exactly 999,999 to it) without touching the hash — you can manually fix it via SQLite if you need a clean re-run, or just restart the process (`aegis.db` is source of truth; a fresh run also works if you don't need history preserved). Simplest: restart the server before you demo tamper a second time.

### 8.5 Apply live (config panel)
- Change the risk threshold to something extreme (e.g. 0) and click **Apply live**, then run `agents/fleet.py` again — suddenly almost everything gets held. Or push the fleet daily cap way down and watch agents start hitting DENY on cap.
- **What to say:** "No redeploy. A risk officer changes a number, hits save, and it's binding on the very next action."

---

## 9. Command-line demo scripts (run these in a second terminal, dashboard open)

```bash
# 1. Normal fleet traffic — mostly ALLOW, one borderline HOLD (risk ~88-98)
python agents/fleet.py

# 2. The attack — billpay-agent, now "compromised", tries 5 different attacks:
#    over-cap drain, unlisted counterparty, high-risk MCC, privilege escalation
#    (tries payment.approve, which it was never granted), and a 30-payment
#    velocity burst. Every attack is stopped by a DIFFERENT control.
python agents/rogue.py

# 3. Latency/throughput benchmark — writes docs/benchmark-results.json
python agents/benchmark.py

# 4. Enforcement correctness test suite (17 tests)
python -m pytest tests/ -v
```

**Recommended demo order:** `fleet.py` (show it working normally) → point at the live feed and KPI row → `rogue.py` (show every attack class blocked, watch Denied count climb) → click **EMERGENCY STOP** live → click **Simulate tamper** + **Verify integrity** → wrap with `agents/benchmark.py` numbers if you want the performance flex.

---

## 10. Numbers to have ready (measured, not estimated)

- **p50 0.59 ms / p95 0.93 ms / p99 1.16 ms** — full-pipeline enforcement overhead per action, including the durable audit write
- **~1,700 decisions/sec** — single engine, single process
- **~0.01 ms** — server-side emergency-stop flip latency
- **17 / 17** — automated enforcement tests passing (`pytest tests/`)
- **5 / 5** — distinct attack classes in `rogue.py`, each blocked by a different control (cap, allowlist, MCC, privilege/default-deny, velocity)

All reproducible live: `python agents/benchmark.py` and `python -m pytest tests/ -v`.

---

## 11. API surface (if a judge asks "is this really an API, or just a UI?")

| Endpoint | Method | Purpose |
|---|---|---|
| `/v1/agent/action` | POST | **The gateway.** Every agent action goes here. |
| `/admin/state` | GET | Full dashboard state snapshot (agents, control, config, spend, counts, pending) |
| `/admin/policy/{agent_id}` | GET/PUT | Read or replace an agent's full policy |
| `/admin/config` | PUT | Update fleet cap / risk threshold / HITL toggle |
| `/admin/emergency-stop` | POST | Fleet-wide halt |
| `/admin/resume` | POST | Lift the halt |
| `/admin/agent/{id}/revoke` | POST | Revoke one agent |
| `/admin/agent/{id}/restore` | POST | Restore one agent |
| `/admin/pending` | GET | List HOLD queue |
| `/admin/pending/{seq}/approve` | POST | Approve a held action |
| `/admin/pending/{seq}/reject` | POST | Reject a held action |
| `/audit` | GET | Recent audit records (`?limit=N&outcome=ALLOW\|DENY\|HOLD`) |
| `/audit/verify` | GET | Recompute and verify the full hash chain |
| `/admin/audit/tamper` | POST | Demo-only: corrupt the latest ALLOW record |
| `/ws` | WebSocket | Live decision + control-event stream |

Every admin/control mutation broadcasts a WebSocket event, which is why every open dashboard tab updates instantly and in sync.

---

## 12. Quick troubleshooting

- **Dashboard shows "reconnecting…"** — server isn't running or crashed; restart `run.bat`. The frontend retries the WebSocket every 1.2s on its own, no page reload needed once the server's back.
- **Want a truly clean slate** — stop the server, delete `backend/aegis.db*` (the `.db`, `-shm`, `-wal` files), restart. It reseeds the six agents automatically on an empty store.
- **Tamper demo won't clear** — restart the server (simplest) rather than trying to hand-edit the DB back; see §8.4.
- **Port 8000 already in use** — something else (maybe a previous run) is still bound; stop it or run uvicorn with `--port 8001` and open that instead.

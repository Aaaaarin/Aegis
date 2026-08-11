# Aegis — Governance Control Plane for Financial Agent Fleets

**Amex Hackathon 2026 · Challenge: "Governance Layer for Financial Agents"**

Aegis is the safety infrastructure that lets a bank run fleets of autonomous AI
agents without creating systemic risk. Every agent action is routed through a
**Policy Enforcement Point** that decides — in sub-millisecond time — whether the
action is permitted, within budget, and low-risk, then records the decision in a
**tamper-evident** log. One button halts the entire fleet instantly.

> Most agent-safety demos *log and alert* after the fact. Aegis **enforces**:
> the bad action never happens.

📄 Full docs: [architecture](docs/ARCHITECTURE.md) ·
[NIST AI RMF mapping](docs/NIST-mapping.md) ·
[presentation storyboard](docs/deck-outline.md)

---

## Why this matters

A single autonomous agent with a payment tool is a contained risk. A *fleet* of
them — bill-pay, treasury, payroll, FX, procurement — sharing rails and running
unattended is a systemic one. A prompt injection, a bad model update, or one
compromised agent can move real money at machine speed. The governance layer is
the control plane that makes trustworthy deployment possible: least-privilege
permissions, hard budget ceilings, an instant kill switch, and an audit trail a
regulator can trust.

## The five pillars (all implemented and tested)

| # | Requirement | How Aegis does it |
|---|---|---|
| 1 | **Granular per-agent permissions** | Declarative, default-deny policy per agent: allowed `action × resource` under conditions (max amount, MCC allow-list, counterparty allow/deny, time window, velocity) + **separation-of-duties**, enforced between agents and between humans. Agent identity comes from a bearer token, never from a request field. |
| 2 | **Dynamic spend caps, real-time** | Atomic check-and-reserve counters: per-transaction, per-agent daily, **per-merchant-category daily**, per-fleet daily, and a rolling velocity window that counts attempts rather than successes. Every figure is FX-normalized to USD first. Live cap edits take effect on the next action, and counters survive a restart. |
| 3 | **Revocation + emergency stop** | Per-agent revoke and a global kill switch, both checked first (fail-closed) and both re-checked when a held payment is released. Fleet halt flips in **~0.01 ms**, denies the next action, and survives a process restart. An automatic incident engine quarantines an agent on a burst of denials. |
| 4 | **Full action log** | Append-only, **hash-chained** audit log covering agent actions *and* operator actions: who stopped the fleet, who raised a cap, who released a payment. Any alteration breaks the chain and the verifier pinpoints the record. Filterable, exportable as signed-context JSON or CSV, with chain checkpoints. |
| 5 | **Operator dashboard** | Single-page console with six role-gated personas: per-agent policy editor with versions, rollback and what-if simulation, live decision feed with a per-control drill-down, spend gauges, HOLD queue with timeout and escalation, incident panel, account balances, audit viewer, export and integrity check, emergency-stop / revoke, and in-console scenario runners. |

## The enforcement pipeline

Every action hits `POST /v1/agent/action` with the agent's bearer token and runs
this ordered, fail-closed pipeline:

```
authn → kill-switch → revoked → identity → fx → policy
      → spend/per-MCC/velocity → risk(HOLD) → ALLOW + reserve + ledger
        every outcome → hash-chained audit log → live WebSocket broadcast
```

Policy-clean but high-risk actions (near-cap, unestablished counterparty,
high-risk category) are **held for human approval** rather than executed.
Releasing a held action re-runs every gate above, so an approval cannot outrun
the kill switch, a revocation or a consumed cap.

## Measured results (laptop, single process)

- **Enforcement overhead per action: p50 ~0.7 ms** (full allow path incl. FX
  normalization, the durable audit write and the ledger entry). Reproduce it
  from the console. The engine is deliberately single-threaded so
  check-and-reserve is atomic; scaling is horizontal, and
  [ARCHITECTURE.md](docs/ARCHITECTURE.md) says what that costs under a burst.
- **Emergency stop:** kill-switch flip ~0.01 ms; the next action returns `DENY`,
  including a payment already held for approval.
- **Auditability:** whole-log hash verification; a simulated tamper is detected
  and localized to the exact sequence number.
- **Enforcement accuracy:** 89 automated tests, including an adversarial suite
  that replays twelve demonstrated enforcement bypasses, two audit defects and
  four state-durability defects and asserts each one is closed.

## What happens when Aegis is down

Agents fail **closed**: the SDK checks `/v1/health` and denies locally if the PEP
is unreachable, because a governance layer that fails open is not one. So that a
PEP outage is not automatically a payments outage, an operator can pre-issue a
**signed offline grant**: a short-lived envelope bounded on amount, count and
action set. An agent cannot mint or widen one, and every action taken under it is
reconciled into the audit chain when the PEP returns.

## Run it (one command, no external services)

```bash
pip install -r requirements.txt
run.bat                       # Windows  (or: cd backend && python -m uvicorn main:app --port 8000)
```

Open **http://127.0.0.1:8000** and sign in. Six demo personas ship with the
fleet; start as `ops` / `ops123` (fleet operator). The full matrix is in the
[user guide](user_guide.md). Set `AEGIS_SECRET` for anything beyond a local demo.

The whole demo runs from the console: **Reset demo state**, then the scenario
buttons. The command-line scripts still work and still prove the gateway is a
network boundary:

```bash
python agents/fleet.py        # normal ops — all allowed, one HELD for approval
python agents/rogue.py        # compromised agent — eight attack classes, all blocked
python agents/benchmark.py    # latency + throughput numbers
python -m pytest tests/ -q    # 89 tests, including the adversarial suite
```

**Demo flow:** Reset → **Normal fleet** → click a DENY row for the control trace
→ **Rogue agent** (watch the incident auto-quarantine it) → **Risk laundering**
→ **EMERGENCY STOP** with a reason, then try to approve the held payment and
watch it refused → **Simulate tamper** then **Verify integrity** → **Export**.

## Tech + honest production path

Built demo-first (FastAPI, SQLite/WAL, in-process declarative PDP, served
dashboard, all assets vendored locally) so the whole thing is one command with
nothing external to fail. The interfaces are the real swap points:

| Demo | Production swap |
|---|---|
| In-process declarative PDP | **OPA / Cedar** behind the same `evaluate()` |
| In-process spend counters (written through to SQLite) | **Redis** atomic counters behind the same `SpendTracker` |
| SQLite audit | **Postgres** + WORM / object-lock archive |
| Hash chain + local checkpoints | **Signed** checkpoints anchored externally |
| Bearer-token agent identity | **mTLS / SPIFFE** workload identity |
| Static FX table | A rate source with staleness bounds behind `FXTable` |
| Mock core bank (`RailAdapter`) | A sandbox provider or core-banking connector |
| Demo operator credentials | The bank's IdP (SSO/OIDC) behind the same role matrix |
| Single gateway worker | Gateway fleet behind a load balancer |

Three of these are deliberately named as roadmap rather than implemented:
signed and anchored checkpoints, a real payment rail, and a live LLM agent.
Each is written up with its reasoning in [TODOS.md](TODOS.md).

## Repo layout

```
backend/   gateway (PEP) + policy + spend + control + audit + risk + identity
           + ledger + incidents + simulation + demo runners + API
agents/    scripted fleet, rogue scenario, benchmark (token-authenticated)
frontend/  operator console (index.html + app.js) + vendored assets
tests/     enforcement suite + adversarial suite + identity/RBAC suite
docs/      architecture, NIST mapping, runbook, deck outline, design docs
```

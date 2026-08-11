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
| 1 | **Granular per-agent permissions** | Declarative, default-deny policy per agent: allowed `action × resource` under conditions (max amount, MCC allow-list, counterparty allow/deny, time window, velocity) + **separation-of-duties**. |
| 2 | **Dynamic spend caps, real-time** | Atomic check-and-reserve counters: per-transaction, per-agent daily, **per-fleet** daily, per-MCC, and rolling velocity. Live cap edits take effect on the next action. |
| 3 | **Revocation + emergency stop** | Per-agent revoke and a global kill switch, both checked first (fail-closed). Fleet halt flips in **~0.01 ms** and denies the next action. |
| 4 | **Full action log** | Append-only, **hash-chained** audit log. Any alteration breaks the chain; the verifier pinpoints the exact tampered record. |
| 5 | **Operator dashboard** | Single-page console: policy + cap editor, live decision feed (WebSocket), spend gauges, HOLD approval queue, audit viewer + integrity check, emergency-stop / revoke controls. |

## The enforcement pipeline

Every action hits `POST /v1/agent/action` and runs this ordered, fail-closed pipeline:

```
kill-switch → revoked → policy → spend/velocity → risk(HOLD) → ALLOW + reserve
        every outcome → hash-chained audit log → live WebSocket broadcast
```

Policy-clean but high-risk actions (near-cap, novel counterparty, high-risk
category) are **held for human approval** rather than executed.

## Measured results (laptop, single process)

- **Enforcement overhead per action: p50 0.6 ms · p95 0.9 ms · p99 1.2 ms**
  (full allow path incl. durable audit write). ~1,700 decisions/s, one engine.
- **Emergency stop:** kill-switch flip ~0.01 ms; the next action returns `DENY`.
- **Auditability:** whole-log hash verification; a simulated tamper is detected
  and localized to the exact sequence number.
- **Enforcement accuracy:** 17/17 automated tests (allow/deny matrix, spend-cap
  boundaries, control plane, audit tamper).

## Run it (one command, no external services)

```bash
pip install -r requirements.txt
run.bat                       # Windows  (or: cd backend && python -m uvicorn main:app --port 8000)
```

Open **http://127.0.0.1:8000**, then in separate terminals:

```bash
python agents/fleet.py        # normal ops — all allowed, one HELD for approval
python agents/rogue.py        # compromised agent — every attack blocked
python agents/benchmark.py    # latency + throughput numbers
python -m pytest tests/ -q    # enforcement-accuracy suite
```

**Demo flow:** run `fleet.py` → run `rogue.py` → raise a cap live → hit
**EMERGENCY STOP** → **Simulate tamper** then **Verify integrity**.

## Tech + honest production path

Built demo-first (FastAPI, in-process state, SQLite/WAL audit, in-process
declarative PDP, served dashboard) so the whole thing is one command with nothing
external to fail. The interfaces are the real swap points:

| Demo | Production swap |
|---|---|
| In-process declarative PDP | **OPA / Cedar** behind the same `evaluate()` |
| In-process spend counters | **Redis** atomic counters |
| SQLite audit | **Postgres** + WORM / object-lock archive |
| `agent_id` identity | **mTLS / SPIFFE** workload identity |
| Single gateway worker | Gateway fleet behind a load balancer |

## Repo layout

```
backend/   gateway (PEP) + policy engine + spend + control + audit + risk + API
agents/    scripted fleet, rogue scenario, benchmark
frontend/  operator console (index.html + app.js)
tests/     enforcement-accuracy suite
docs/      architecture, NIST mapping, deck outline
```

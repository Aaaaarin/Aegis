# Aegis — Architecture

## Control plane + data plane

```
        SCRIPTED AGENT FLEET                         OPERATOR CONSOLE (browser)
  billpay · treasury · payroll · FX · proc       policies · caps · live feed · 🔴 STOP · audit
        │  every action = 1 governed request                │  WebSocket (live) + REST (admin)
        ▼                                                    ▼
 ┌──────────────────────  AEGIS GATEWAY  (FastAPI, one process)  ──────────────────────────────┐
 │  POST /v1/agent/action  →  ENFORCEMENT PIPELINE (the PEP), fail-closed, one lock:            │
 │    1. kill-switch on?     → DENY(halted)                                                     │
 │    2. agent revoked?      → DENY(revoked)                                                    │
 │    3. policy allows?      → DENY(policy)      ← granular per-agent permissions               │
 │    4. spend caps ok?      → DENY(cap/velocity)← real-time atomic counters                    │
 │    5. risk >= threshold?  → HOLD(pending approval)  ← human-in-the-loop                      │
 │    6. else                → ALLOW + reserve budget                                           │
 │  EVERY outcome → append to hash-chained audit log → broadcast over WebSocket                 │
 └──────────┬──────────────┬───────────────┬──────────────┬───────────────┬────────────────────┘
    policy_engine.py    spend.py        control.py       audit.py        risk.py
       (PDP)        (caps/velocity)  (kill/revoke)  (tamper-evident)   (scoring)
                              │  durable ▼
                          store.py — SQLite (WAL): policies, config, audit chain
```

- **Data plane (PEP):** `gateway.py`. The pipeline every action flows through.
  A single lock serializes each decision, so spend *check → reserve* is atomic.
  Fail-closed: control-plane checks (halt, revoke) run first, and an unknown
  agent is denied by default.
- **Control plane:** the policy engine (PDP), spend accounting, kill switch /
  revocation, audit log, and the operator API/dashboard.

## Modules

| File | Responsibility |
|---|---|
| `gateway.py` | Orchestrates the ordered pipeline; HOLD queue + approve/reject. |
| `policy_engine.py` | Default-deny declarative evaluation; conditions; separation-of-duties. Engine-agnostic `evaluate()` — the OPA/Cedar swap point. |
| `spend.py` | Per-txn / per-agent-daily / per-fleet / per-MCC caps + rolling velocity; atomic check + reserve. |
| `control.py` | Global emergency stop and per-agent revocation, read on every request. |
| `audit.py` | Append-only hash-chained log; `verify_chain()` pinpoints tampering. |
| `risk.py` | Transparent weighted risk score → HOLD above threshold. |
| `store.py` | SQLite (WAL) persistence — the Postgres swap point. |
| `main.py` | FastAPI: gateway endpoint, admin/control API, audit API, WebSocket, serves dashboard. |

## Policy model (per agent, declarative)

```jsonc
{
  "agent_id": "billpay-agent",
  "allow": [{
    "action": "payment.send",
    "conditions": {
      "max_amount": 5000,
      "mcc_allowlist": ["utilities", "telecom", "saas"],
      "counterparty_allowlist": ["ConEd", "Verizon", "AWS", "Slack", "Datadog"],
      "time_window": "00:00-23:59",
      "velocity": { "max_count": 20, "per_seconds": 60 }
    }
  }],
  "deny_actions": [],
  "caps": { "per_txn": 5000, "daily": 50000 },
  "sod_conflicts": ["payment.approve"]
}
```

**Separation of duties:** a global conflict matrix (`payee.create` ⊥
`payment.approve`, `payment.initiate` ⊥ `payment.approve`). If an agent holds one
side of a pair and attempts the other, it is denied — no single agent both
onboards a payee and approves paying it.

## Threat model (what each control stops)

| Threat | Control |
|---|---|
| Prompt injection makes an agent send an over-limit payment | Per-txn cap + per-agent daily cap |
| Compromised agent pays an attacker-controlled account | Counterparty allow/deny list |
| Data-exfil via a high-risk merchant category | MCC allow-list + high-risk-MCC risk points |
| Privilege escalation to an ungranted action | Default-deny; action must be explicitly granted |
| Toxic-combination fraud (create payee → approve payment) | Separation of duties |
| "Slow drain" many small payments | Rolling velocity limit + daily cap |
| A model update turns the whole fleet unsafe | Global emergency stop (one button) |
| Insider edits the audit trail to hide activity | Hash-chained log; verification detects + localizes tampering |
| A large but legitimate-looking transfer | Risk score → human-in-the-loop HOLD |

## Latency note

Per-action overhead is p50 ~0.6 ms (full allow path incl. durable audit write).
The pure policy+spend+risk decision is tens of microseconds; the audit write
(SQLite WAL) is the rest. Throughput scales horizontally in production: multiple
stateless gateway workers behind a load balancer sharing Redis counters and a
Postgres/streaming audit sink.

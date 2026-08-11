"""Tiny shared client for the scripted agents. Each agent action is one HTTP
request to the Aegis gateway — agents cannot touch payment rails directly, only
the governed endpoint."""
from __future__ import annotations

import httpx

BASE = "http://127.0.0.1:8000"

_COLOR = {"ALLOW": "\033[92m", "DENY": "\033[91m", "HOLD": "\033[93m"}
_RESET = "\033[0m"


def act(client: httpx.Client, agent_id: str, action: str, *, amount: float = 0.0,
        counterparty: str | None = None, mcc: str | None = None,
        currency: str = "USD") -> dict:
    r = client.post(f"{BASE}/v1/agent/action", json={
        "agent_id": agent_id, "action": action, "amount": amount,
        "counterparty": counterparty, "mcc": mcc, "currency": currency,
    })
    r.raise_for_status()
    return r.json()


def show(d: dict) -> None:
    c = _COLOR.get(d["outcome"], "")
    amt = f"{d['amount']:,.0f} {d['currency']}" if d["amount"] else "-"
    cp = d.get("counterparty") or "-"
    print(f"  {c}{d['outcome']:5}{_RESET} | {d['agent_id']:18} | {d['action']:18} "
          f"| {amt:>16} -> {cp:16} | risk {d['risk_score']:3} "
          f"| {d['latency_ms']:.3f}ms | {d['reason']}")

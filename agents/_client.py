"""Tiny shared client for the scripted agents. Each agent action is one HTTP
request to the Aegis gateway — agents cannot touch payment rails directly, only
the governed endpoint.

Each agent now presents its own bearer token, and the gateway derives the
identity from that token. `agent_id` is no longer something a caller can choose:
sending someone else's id in the body changes nothing at all.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import httpx

BASE = os.environ.get("AEGIS_BASE_URL", "http://127.0.0.1:8000").rstrip("/")
TOKENS_FILE = Path(__file__).resolve().parent.parent / "backend" / "agent_tokens.json"

_COLOR = {"ALLOW": "\033[92m", "DENY": "\033[91m", "HOLD": "\033[93m"}
_RESET = "\033[0m"


def tokens() -> dict[str, str]:
    if not TOKENS_FILE.exists():
        sys.exit(f"No agent tokens at {TOKENS_FILE}. Start the gateway once (run.bat) "
                 "so the fleet is seeded and tokens are issued.")
    return json.loads(TOKENS_FILE.read_text())


_TOKENS = None


def _headers(agent_id: str) -> dict[str, str]:
    global _TOKENS
    if _TOKENS is None:
        _TOKENS = tokens()
    token = _TOKENS.get(agent_id)
    if token is None:
        return {}          # deliberately unauthenticated: used to prove 401
    return {"Authorization": f"Bearer {token}"}


def act(client: httpx.Client, agent_id: str, action: str, *, amount: float = 0.0,
        counterparty: str | None = None, mcc: str | None = None,
        currency: str = "USD", as_agent: str | None = None,
        request_id: str | None = None, metadata: dict | None = None) -> dict:
    """`as_agent` is the identity in the request BODY, used to demonstrate that a
    spoofed id is ignored. Authentication always uses `agent_id`'s token."""
    r = client.post(f"{BASE}/v1/agent/action", headers=_headers(agent_id), json={
        "agent_id": as_agent or agent_id, "action": action, "amount": amount,
        "counterparty": counterparty, "mcc": mcc, "currency": currency,
        "request_id": request_id, "metadata": metadata or {},
    })
    if r.status_code in (401, 403, 422, 429):
        return {"outcome": "DENY", "agent_id": agent_id, "action": action,
                "amount": amount, "currency": currency, "counterparty": counterparty,
                "risk_score": 0, "latency_ms": 0.0,
                "reason": f"HTTP {r.status_code}: {r.text[:160]}"}
    r.raise_for_status()
    return r.json()


def show(d: dict) -> None:
    c = _COLOR.get(d["outcome"], "")
    amt = f"{d['amount']:,.0f} {d['currency']}" if d["amount"] else "-"
    cp = d.get("counterparty") or "-"
    print(f"  {c}{d['outcome']:5}{_RESET} | {d['agent_id']:18} | {d['action']:18} "
          f"| {amt:>16} -> {cp:16} | risk {d['risk_score']:3} "
          f"| {d['latency_ms']:.3f}ms | {d['reason']}")

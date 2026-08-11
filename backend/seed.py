"""Seed a realistic fleet of financial agents, their permission policies, spend
caps, machine identities, the operator personas that govern them, the account
balances money moves between, and the FX table caps are normalized against.
Loaded once into SQLite if the store is empty.

The rogue scenario reuses the billpay agent's identity (a compromised /
prompt-injected legit agent), which is closer to a real incident than a
purpose-built 'evil agent'.

Agent tokens are generated at seed time and written to `agent_tokens.json` next
to the database so the local agent scripts can authenticate. That file is
gitignored and is a demo convenience: in production an agent receives its token
through the platform's secret distribution, never a file on disk.
"""
from __future__ import annotations

import json
import time
from pathlib import Path

from models import (Account, AllowRule, Caps, Conditions, GovernanceConfig,
                    Operator, Policy, Role, Velocity)

def _tokens_path() -> Path:
    from store import DEFAULT_DB          # tokens live beside the database
    return Path(DEFAULT_DB).resolve().with_name("agent_tokens.json")


TOKENS_FILE = Path(__file__).with_name("agent_tokens.json")

# Demo operator credentials. Documented in the user guide and obviously not
# production practice; the point they demonstrate is the role matrix, which is
# real. Override at deploy time via AEGIS_SECRET plus a real user store.
DEMO_OPERATORS: list[tuple[str, str, str, Role]] = [
    ("ops", "ops123", "Dana Okafor · Fleet Operator", Role.FLEET_OPERATOR),
    ("risk", "risk123", "Priya Raman · Risk & Controls", Role.RISK_OFFICER),
    ("approver", "approve123", "Marco Silva · Finance Approver", Role.APPROVER),
    ("owner", "owner123", "Sam Iyer · Agent Platform", Role.AGENT_OWNER),
    ("auditor", "audit123", "Lena Fischer · Internal Audit", Role.AUDITOR),
    ("admin", "aegis123", "Break-glass Admin", Role.ADMIN),
]


def seed_policies() -> list[Policy]:
    now = time.time()
    return [
        Policy(
            agent_id="billpay-agent",
            name="Bill Pay Agent",
            description="Pays recurring vendor invoices from operating account.",
            allow=[AllowRule(action="payment.send", conditions=Conditions(
                max_amount=5_000,
                mcc_allowlist=["utilities", "telecom", "saas"],
                counterparty_allowlist=["ConEd", "Verizon", "AWS", "Slack", "Datadog"],
                time_window="00:00-23:59",
                velocity=Velocity(max_count=20, per_seconds=60),
            ))],
            # Per-MCC daily ceilings are enforced, not merely counted: no single
            # category can consume the whole daily budget.
            caps=Caps(per_txn=5_000, daily=50_000,
                      per_mcc={"utilities": 20_000, "telecom": 15_000, "saas": 25_000}),
            updated_at=now,
        ),
        Policy(
            agent_id="treasury-agent",
            name="Treasury Sweep Agent",
            description="Moves idle cash between internal accounts.",
            allow=[AllowRule(action="transfer.internal", conditions=Conditions(
                max_amount=250_000,
                counterparty_allowlist=["ops-account", "reserve-account", "payroll-account"],
                velocity=Velocity(max_count=15, per_seconds=60),
            ))],
            caps=Caps(per_txn=250_000, daily=2_000_000),
            updated_at=now,
        ),
        Policy(
            agent_id="payroll-agent",
            name="Payroll Agent",
            description="Disburses employee payroll on schedule.",
            allow=[AllowRule(action="payment.send", conditions=Conditions(
                max_amount=25_000,
                mcc_allowlist=["payroll"],
                # Wide window keeps the demo reliable at any wall-clock time.
                # Narrow this (e.g. "06:00-20:00") to enforce business hours.
                time_window="00:00-23:59",
                velocity=Velocity(max_count=50, per_seconds=60),
            ))],
            caps=Caps(per_txn=25_000, daily=750_000, per_mcc={"payroll": 750_000}),
            updated_at=now,
        ),
        Policy(
            agent_id="fx-agent",
            name="FX Hedging Agent",
            description="Executes currency hedges within desk limits.",
            allow=[AllowRule(action="fx.trade", conditions=Conditions(
                max_amount=100_000,
                velocity=Velocity(max_count=10, per_seconds=60),
            ))],
            caps=Caps(per_txn=100_000, daily=1_000_000),
            updated_at=now,
        ),
        Policy(
            agent_id="procurement-agent",
            name="Procurement Agent",
            description="Onboards vendors and pays approved POs. Cannot approve payments (SoD).",
            allow=[
                AllowRule(action="payee.create", conditions=Conditions()),
                AllowRule(action="payment.send", conditions=Conditions(
                    max_amount=15_000,
                    mcc_allowlist=["saas", "hardware", "services"],
                    velocity=Velocity(max_count=20, per_seconds=60),
                )),
            ],
            caps=Caps(per_txn=15_000, daily=100_000,
                      per_mcc={"saas": 40_000, "hardware": 40_000, "services": 40_000}),
            # Because it can payee.create, it is barred from payment.approve.
            sod_conflicts=["payment.approve"],
            updated_at=now,
        ),
        Policy(
            agent_id="heartbeat-agent",
            name="Heartbeat / Benchmark Agent",
            description="Zero-value liveness pings; used to benchmark full allow-path latency.",
            allow=[AllowRule(action="noop.ping", conditions=Conditions())],
            caps=Caps(),  # no caps, no velocity -> always exercises the full pipeline
            updated_at=now,
        ),
    ]


def seed_config() -> GovernanceConfig:
    return GovernanceConfig(fleet_daily_cap=3_000_000, risk_threshold=75, hitl_enabled=True)


def seed_accounts() -> list[Account]:
    """Internal balances money actually moves out of. An ALLOW debits one of
    these; a DENY leaves them untouched, which is the visible evidence."""
    return [
        Account(id="operating", name="Operating Account", kind="internal", balance=8_000_000),
        Account(id="payroll", name="Payroll Funding Account", kind="internal", balance=3_000_000),
        Account(id="fx-desk", name="FX Desk Account", kind="internal", balance=5_000_000),
        Account(id="ops-account", name="Ops Account", kind="internal", balance=1_200_000),
        Account(id="reserve-account", name="Reserve Account", kind="internal", balance=6_000_000),
        Account(id="payroll-account", name="Payroll Account", kind="internal", balance=900_000),
    ]


def seed_operators(hash_password) -> list[Operator]:
    now = time.time()
    return [Operator(username=u, display_name=d, role=r,
                     password_hash=hash_password(p), created_at=now)
            for u, p, d, r in DEMO_OPERATORS]


def seed_agent_tokens(authenticator, policies: list[Policy]) -> dict[str, str]:
    """Issue one bearer token per agent and write them where the local agent
    scripts can find them."""
    owners = {"billpay-agent": "owner", "payroll-agent": "owner",
              "procurement-agent": "owner", "treasury-agent": "owner",
              "fx-agent": "owner", "heartbeat-agent": "owner"}
    tokens = {p.agent_id: authenticator.issue_agent_token(
        p.agent_id, p.name, owners.get(p.agent_id, "owner")) for p in policies}
    try:
        _tokens_path().write_text(json.dumps(tokens, indent=2))
    except OSError:
        pass          # in-memory / read-only runs simply do not get a token file
    return tokens


def load_agent_tokens() -> dict[str, str]:
    for path in (_tokens_path(), TOKENS_FILE):
        if path.exists():
            try:
                return json.loads(path.read_text())
            except Exception:
                continue
    return {}

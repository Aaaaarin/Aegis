"""Seed a realistic fleet of five financial agents, their permission policies,
and spend caps. Loaded once into SQLite if the store is empty.

The rogue scenario reuses the billpay agent's identity (a compromised /
prompt-injected legit agent), which is closer to a real incident than a
purpose-built 'evil agent'.
"""
from __future__ import annotations

from models import (AllowRule, Caps, Conditions, GovernanceConfig, Policy,
                    Velocity)


def seed_policies() -> list[Policy]:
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
            caps=Caps(per_txn=5_000, daily=50_000),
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
            caps=Caps(per_txn=25_000, daily=750_000),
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
            caps=Caps(per_txn=15_000, daily=100_000),
            # Because it can payee.create, it is barred from payment.approve.
            sod_conflicts=["payment.approve"],
        ),
        Policy(
            agent_id="heartbeat-agent",
            name="Heartbeat / Benchmark Agent",
            description="Zero-value liveness pings; used to benchmark full allow-path latency.",
            allow=[AllowRule(action="noop.ping", conditions=Conditions())],
            caps=Caps(),  # no caps, no velocity -> always exercises the full pipeline
        ),
    ]


def seed_config() -> GovernanceConfig:
    return GovernanceConfig(fleet_daily_cap=3_000_000, risk_threshold=75, hitl_enabled=True)

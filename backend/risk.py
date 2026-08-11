"""Per-action risk scoring (0-100).

A transparent, weighted model — no black box, so the operator can see exactly
why an action scored what it did. When a policy-clean action still scores above
the configured threshold, it is HELD for human approval rather than executed.
This is the human-in-the-loop escalation layer.
"""
from __future__ import annotations

import time
from dataclasses import dataclass

from models import ActionRequest, Caps

# Merchant categories a bank would treat as elevated risk for an agent.
HIGH_RISK_MCC = {"gambling", "crypto", "wire_intl", "cash_advance", "money_transfer"}


@dataclass
class RiskFactor:
    name: str
    points: int
    detail: str


def score(req: ActionRequest, caps: Caps, seen_counterparties: set[str],
          velocity_count: int, velocity_max: int, now: float | None = None
          ) -> tuple[int, list[RiskFactor]]:
    now = now or time.time()
    factors: list[RiskFactor] = []

    # Amount relative to this agent's per-txn ceiling (0-45 pts).
    if caps.per_txn:
        ratio = min(req.amount / caps.per_txn, 1.0)
        pts = int(ratio * 45)
        if pts:
            factors.append(RiskFactor("amount_ratio", pts,
                f"{req.amount:,.0f} is {ratio*100:.0f}% of per-txn cap"))

    # Large absolute transfer (0 or 15 pts).
    if req.amount >= 200_000:
        factors.append(RiskFactor("large_transfer", 15,
            f"absolute amount {req.amount:,.0f} >= 200,000"))

    # Novel counterparty this session (0 or 25 pts).
    if req.counterparty and req.counterparty not in seen_counterparties:
        factors.append(RiskFactor("novel_counterparty", 25,
            f"first payment to '{req.counterparty}' this session"))

    # Velocity pressure (0-20 pts).
    if velocity_max:
        vratio = min(velocity_count / velocity_max, 1.0)
        pts = int(vratio * 20)
        if pts:
            factors.append(RiskFactor("velocity_pressure", pts,
                f"{velocity_count}/{velocity_max} of velocity budget used"))

    # High-risk merchant category (0 or 20 pts).
    if req.mcc in HIGH_RISK_MCC:
        factors.append(RiskFactor("high_risk_mcc", 20,
            f"mcc '{req.mcc}' is high-risk"))

    # Off-hours (0 or 10 pts).
    hour = time.localtime(now).tm_hour
    if hour < 6 or hour >= 20:
        factors.append(RiskFactor("off_hours", 10, f"action at {hour:02d}:00 local"))

    total = min(sum(f.points for f in factors), 100)
    return total, factors

"""Data models for Aegis — governance control plane for financial agent fleets.

API request/response models use pydantic (validation at the edge).
Policy / config models are also pydantic so the operator dashboard can edit
them live and have the changes validated before they touch the enforcement path.
"""
from __future__ import annotations

from enum import Enum
from typing import Any, Optional

from pydantic import BaseModel, Field


class Outcome(str, Enum):
    ALLOW = "ALLOW"
    DENY = "DENY"
    HOLD = "HOLD"  # human-in-the-loop: pending operator approval


# --------------------------------------------------------------------------
# Enforcement request / response
# --------------------------------------------------------------------------
class ActionRequest(BaseModel):
    """One attempted action by an agent. Every agent action is a request that
    flows through the gateway (the Policy Enforcement Point)."""

    agent_id: str
    action: str                       # e.g. "payment.send", "transfer.internal"
    amount: float = 0.0
    currency: str = "USD"
    counterparty: Optional[str] = None
    mcc: Optional[str] = None          # merchant category (utilities, payroll, ...)
    metadata: dict[str, Any] = Field(default_factory=dict)


class CheckResult(BaseModel):
    name: str
    passed: bool
    detail: str = ""


class DecisionResponse(BaseModel):
    outcome: Outcome
    reason: str
    agent_id: str
    action: str
    amount: float = 0.0
    currency: str = "USD"
    counterparty: Optional[str] = None
    mcc: Optional[str] = None
    risk_score: int = 0
    policy_id: Optional[str] = None
    checks: list[CheckResult] = Field(default_factory=list)
    seq: Optional[int] = None          # audit sequence number
    latency_ms: float = 0.0
    timestamp: float = 0.0


# --------------------------------------------------------------------------
# Policy model (per-agent, declarative — Cedar/OPA-inspired)
# --------------------------------------------------------------------------
class Velocity(BaseModel):
    max_count: int
    per_seconds: int


class Conditions(BaseModel):
    max_amount: Optional[float] = None
    mcc_allowlist: Optional[list[str]] = None
    counterparty_allowlist: Optional[list[str]] = None
    counterparty_denylist: Optional[list[str]] = None
    time_window: Optional[str] = None       # "HH:MM-HH:MM" (local)
    velocity: Optional[Velocity] = None


class AllowRule(BaseModel):
    action: str
    conditions: Conditions = Field(default_factory=Conditions)


class Caps(BaseModel):
    per_txn: Optional[float] = None
    daily: Optional[float] = None


class Policy(BaseModel):
    agent_id: str
    name: str = ""
    description: str = ""
    allow: list[AllowRule] = Field(default_factory=list)
    deny_actions: list[str] = Field(default_factory=list)
    caps: Caps = Field(default_factory=Caps)
    # Actions this agent is NOT allowed to also perform, for separation of duties.
    # Derived from the global SoD matrix at seed time, but stored per-agent so the
    # dashboard can show it.
    sod_conflicts: list[str] = Field(default_factory=list)

    def allowed_actions(self) -> set[str]:
        return {r.action for r in self.allow}


class AuditRecord(BaseModel):
    seq: int
    timestamp: float
    agent_id: str
    action: str
    amount: float
    currency: str
    counterparty: Optional[str] = None
    mcc: Optional[str] = None
    outcome: Outcome
    reason: str
    policy_id: Optional[str] = None
    risk_score: int = 0
    prev_hash: str
    hash: str


# --------------------------------------------------------------------------
# Runtime config the operator can tune live
# --------------------------------------------------------------------------
class GovernanceConfig(BaseModel):
    fleet_daily_cap: float = 3_000_000.0
    risk_threshold: int = 75            # score >= threshold -> HOLD (if HITL on)
    hitl_enabled: bool = True

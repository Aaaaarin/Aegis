"""Data models for Aegis — governance control plane for financial agent fleets.

API request/response models use pydantic (validation at the edge).
Policy / config models are also pydantic so the operator dashboard can edit
them live and have the changes validated before they touch the enforcement path.

Validation here is a security control, not hygiene: an unconstrained `amount`
let a negative payment run a spend counter backwards and uncap an agent, so
amount is bounded and non-finite values are rejected at the boundary.
"""
from __future__ import annotations

import math
from enum import Enum
from typing import Any, Optional

from pydantic import BaseModel, Field, field_validator, model_validator

# Hard ceiling on any single action. Nothing legitimate in this fleet is
# larger, and it stops a float overflow from being an interesting attack.
MAX_AMOUNT = 1_000_000_000.0


class Outcome(str, Enum):
    ALLOW = "ALLOW"
    DENY = "DENY"
    HOLD = "HOLD"  # human-in-the-loop: pending operator approval


class Role(str, Enum):
    """Operator personas. Separation of duties is enforced between humans:
    the officer who writes policy is not the approver who releases a payment."""

    AGENT_OWNER = "agent_owner"        # registers agents, requests grants
    RISK_OFFICER = "risk_officer"      # authors policy, sets caps and thresholds
    FLEET_OPERATOR = "fleet_operator"  # emergency stop, revoke, quarantine
    APPROVER = "approver"              # approves or rejects held payments
    AUDITOR = "auditor"                # read, export, verify. No mutation at all
    ADMIN = "admin"                    # break-glass; every action still audited


class ActorType(str, Enum):
    AGENT = "agent"
    OPERATOR = "operator"
    SYSTEM = "system"


class EventType(str, Enum):
    DECISION = "decision"              # an agent action was decided
    CONTROL = "control"                # emergency stop / resume / revoke / restore
    POLICY = "policy"                  # policy or config was changed
    APPROVAL = "approval"              # a hold was approved, rejected or expired
    AUTH = "auth"                      # login, logout, failed authentication
    INCIDENT = "incident"              # incident opened, quarantine applied
    DEMO = "demo"                      # demo reset / scenario run


# --------------------------------------------------------------------------
# Enforcement request / response
# --------------------------------------------------------------------------
class ActionRequest(BaseModel):
    """One attempted action by an agent. Every agent action is a request that
    flows through the gateway (the Policy Enforcement Point).

    `agent_id` is NOT trusted from the body on the HTTP path: `main.py`
    overwrites it with the identity derived from the bearer token. It stays on
    the model so the gateway, tests and replay tooling can construct requests
    directly.
    """

    agent_id: str = ""
    action: str
    amount: float = 0.0
    currency: str = "USD"
    counterparty: Optional[str] = None
    mcc: Optional[str] = None          # merchant category (utilities, payroll, ...)
    request_id: Optional[str] = None   # idempotency key; a retry never charges twice
    metadata: dict[str, Any] = Field(default_factory=dict)

    @field_validator("amount")
    @classmethod
    def _finite_non_negative(cls, v: float) -> float:
        if v is None or math.isnan(v) or math.isinf(v):
            raise ValueError("amount must be a finite number")
        if v < 0:
            raise ValueError("amount must be non-negative")
        if v > MAX_AMOUNT:
            raise ValueError(f"amount exceeds the absolute ceiling of {MAX_AMOUNT:,.0f}")
        return v

    @field_validator("currency")
    @classmethod
    def _currency_shape(cls, v: str) -> str:
        v = (v or "").strip().upper()
        if not v.isalpha() or len(v) != 3:
            raise ValueError("currency must be a 3-letter ISO code")
        return v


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
    amount_usd: float = 0.0            # normalized; caps are always compared in USD
    counterparty: Optional[str] = None
    mcc: Optional[str] = None
    risk_score: int = 0
    policy_id: Optional[str] = None
    checks: list[CheckResult] = Field(default_factory=list)
    seq: Optional[int] = None          # audit sequence number
    latency_ms: float = 0.0
    timestamp: float = 0.0
    request_id: Optional[str] = None
    replayed: bool = False             # true when served from the idempotency cache


# --------------------------------------------------------------------------
# Policy model (per-agent, declarative — Cedar/OPA-inspired)
# --------------------------------------------------------------------------
class Velocity(BaseModel):
    max_count: int = Field(gt=0)
    per_seconds: int = Field(gt=0)


class Conditions(BaseModel):
    max_amount: Optional[float] = Field(default=None, ge=0)
    mcc_allowlist: Optional[list[str]] = None
    counterparty_allowlist: Optional[list[str]] = None
    counterparty_denylist: Optional[list[str]] = None
    time_window: Optional[str] = None       # "HH:MM-HH:MM" (local)
    velocity: Optional[Velocity] = None

    @field_validator("time_window")
    @classmethod
    def _window_parses(cls, v: Optional[str]) -> Optional[str]:
        """A malformed window used to disable the control silently. Reject it on
        write so a typo in the policy editor can never weaken enforcement."""
        if v is None:
            return v
        from policy_engine import parse_window  # local import: avoids a cycle
        if parse_window(v) is None:
            raise ValueError("time_window must look like 'HH:MM-HH:MM' in 24h local time")
        return v


class AllowRule(BaseModel):
    action: str
    conditions: Conditions = Field(default_factory=Conditions)


class Caps(BaseModel):
    per_txn: Optional[float] = Field(default=None, ge=0)
    daily: Optional[float] = Field(default=None, ge=0)
    # Per merchant-category daily ceilings, e.g. {"crypto": 0, "saas": 25000}.
    # These are enforced, not merely counted.
    per_mcc: dict[str, float] = Field(default_factory=dict)

    @field_validator("per_mcc")
    @classmethod
    def _mcc_caps_non_negative(cls, v: dict[str, float]) -> dict[str, float]:
        for k, amount in v.items():
            if amount is None or math.isnan(amount) or math.isinf(amount) or amount < 0:
                raise ValueError(f"per-MCC cap for '{k}' must be a finite, non-negative number")
        return v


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
    version: int = 1
    updated_at: float = 0.0
    updated_by: str = "seed"

    @model_validator(mode="after")
    def _no_duplicate_rules(self) -> "Policy":
        """Rule matching is first-match-wins, so a duplicate action is a silently
        dead rule. Reject it at write time rather than shipping a control that
        looks present and never runs."""
        seen: set[str] = set()
        for r in self.allow:
            if r.action in seen:
                raise ValueError(f"duplicate allow rule for action '{r.action}'")
            seen.add(r.action)
        overlap = seen & set(self.deny_actions)
        if overlap:
            raise ValueError(f"action(s) both allowed and denied: {sorted(overlap)}")
        return self

    def allowed_actions(self) -> set[str]:
        return {r.action for r in self.allow}


# --------------------------------------------------------------------------
# Audit
# --------------------------------------------------------------------------
class AuditRecord(BaseModel):
    seq: int
    timestamp: float
    actor_type: ActorType = ActorType.AGENT
    actor_id: str = ""                 # agent id, or operator id for control-plane events
    event_type: EventType = EventType.DECISION
    agent_id: str                      # subject of the event
    action: str
    amount: float = 0.0
    currency: str = "USD"
    amount_usd: float = 0.0
    counterparty: Optional[str] = None
    mcc: Optional[str] = None
    outcome: Outcome
    reason: str
    policy_id: Optional[str] = None
    policy_version: int = 0
    risk_score: int = 0
    request_id: Optional[str] = None
    prev_hash: str
    hash: str


# --------------------------------------------------------------------------
# Holds (human-in-the-loop queue), durable and time-bounded
# --------------------------------------------------------------------------
class HoldStatus(str, Enum):
    PENDING = "pending"
    ESCALATED = "escalated"
    APPROVED = "approved"
    REJECTED = "rejected"
    EXPIRED = "expired"
    REFUSED = "refused"      # approved by a human but re-check failed at release


class Hold(BaseModel):
    seq: int
    agent_id: str
    request: ActionRequest
    risk_score: int
    factors: list[dict] = Field(default_factory=list)
    created_at: float
    expires_at: float
    escalates_at: float
    status: HoldStatus = HoldStatus.PENDING
    resolved_at: Optional[float] = None
    resolved_by: Optional[str] = None
    resolution_reason: str = ""


# --------------------------------------------------------------------------
# Incidents
# --------------------------------------------------------------------------
class IncidentStatus(str, Enum):
    OPEN = "open"
    ACKNOWLEDGED = "acknowledged"
    CLOSED = "closed"


class Incident(BaseModel):
    id: int = 0
    opened_at: float
    agent_id: str
    kind: str                    # deny_burst | auth_failures | cap_exhaustion
    detail: str
    severity: str = "high"
    status: IncidentStatus = IncidentStatus.OPEN
    auto_quarantined: bool = False
    closed_at: Optional[float] = None
    closed_by: Optional[str] = None


# --------------------------------------------------------------------------
# Money: accounts and a double-entry ledger. ALLOW now moves a balance.
# --------------------------------------------------------------------------
class Account(BaseModel):
    id: str
    name: str
    kind: str = "internal"       # internal | external
    currency: str = "USD"
    balance: float = 0.0


class LedgerEntry(BaseModel):
    id: int = 0
    at: float
    audit_seq: int
    debit_account: str
    credit_account: str
    amount_usd: float
    memo: str = ""
    reversed_by: Optional[int] = None


# --------------------------------------------------------------------------
# Identity
# --------------------------------------------------------------------------
class AgentIdentity(BaseModel):
    agent_id: str
    name: str = ""
    owner: str = ""
    token_hash: str = ""
    token_version: int = 1
    created_at: float = 0.0
    active: bool = True


class Operator(BaseModel):
    username: str
    display_name: str = ""
    role: Role
    password_hash: str = ""
    created_at: float = 0.0


class LoginRequest(BaseModel):
    username: str
    password: str


class OfflineGrant(BaseModel):
    """A short-lived, signed spending envelope an agent may use only while the
    PEP is unreachable. Bounded in amount, count, action set and time, and
    reconciled into the audit chain when the PEP returns."""

    grant_id: str
    agent_id: str
    max_total_usd: float
    max_count: int
    actions: list[str]
    issued_at: float
    expires_at: float
    signature: str = ""


# --------------------------------------------------------------------------
# Runtime config the operator can tune live
# --------------------------------------------------------------------------
class GovernanceConfig(BaseModel):
    fleet_daily_cap: float = Field(default=3_000_000.0, ge=0)
    risk_threshold: int = Field(default=75, ge=0, le=100)   # >= threshold -> HOLD
    hitl_enabled: bool = True
    # Hold lifecycle. Escalate to a second approver at half TTL, auto-deny at TTL.
    hold_ttl_seconds: int = Field(default=900, gt=0)
    # Counterparty is "known" only after this many allowed payments, totalling at
    # least this much, with the first one at least this old. A $1 warm-up payment
    # can no longer launder a $248,000 transfer past the risk threshold.
    novelty_min_payments: int = Field(default=3, ge=1)
    novelty_min_total_usd: float = Field(default=5_000.0, ge=0)
    novelty_min_age_seconds: int = Field(default=86_400, ge=0)
    # Incident engine: N denials inside the window auto-quarantines the agent.
    deny_burst_threshold: int = Field(default=10, gt=0)
    deny_burst_window_seconds: int = Field(default=60, gt=0)
    auto_quarantine_enabled: bool = True
    # Demo-only endpoints (tamper simulation, scenario runners) exist only when on.
    demo_mode: bool = True

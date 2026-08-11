"""The Aegis gateway — the Policy Enforcement Point (PEP).

Every agent action flows through `decide`, which runs the ordered, fail-closed
pipeline and composes the control plane, policy engine, spend tracker, risk
scorer and audit log. One lock serializes every decision so spend
check-and-reserve is atomic.

    kill-switch -> revoked -> policy -> spend/velocity -> risk(HOLD) -> ALLOW+reserve

Every outcome is written to the tamper-evident audit log.
"""
from __future__ import annotations

import threading
import time
from collections import defaultdict
from time import perf_counter
from typing import Optional

import policy_engine
import risk as risk_mod
from audit import AuditLog
from control import ControlPlane
from models import (ActionRequest, CheckResult, DecisionResponse,
                    GovernanceConfig, Outcome, Policy)
from spend import SpendTracker


class Gateway:
    def __init__(self, *, policies: dict[str, Policy], spend: SpendTracker,
                 control: ControlPlane, audit: AuditLog, config: GovernanceConfig):
        self.policies = policies
        self.spend = spend
        self.control = control
        self.audit = audit
        self.config = config
        self._lock = threading.Lock()
        self._seen_counterparties: dict[str, set[str]] = defaultdict(set)
        # HOLD queue: seq -> pending decision context
        self.pending: dict[int, dict] = {}

    # ---- helpers ---------------------------------------------------------
    def _velocity_for(self, policy: Policy, action: str):
        rule = next((r for r in policy.allow if r.action == action), None)
        return rule.conditions.velocity if rule else None

    def _finalize(self, req: ActionRequest, outcome: Outcome, reason: str,
                  checks: list[CheckResult], risk_score: int, t0: float,
                  now: float) -> DecisionResponse:
        rec = self.audit.append(
            agent_id=req.agent_id, action=req.action, amount=req.amount,
            currency=req.currency, counterparty=req.counterparty, mcc=req.mcc,
            outcome=outcome, reason=reason, policy_id=req.agent_id,
            risk_score=risk_score, timestamp=now)
        return DecisionResponse(
            outcome=outcome, reason=reason, agent_id=req.agent_id, action=req.action,
            amount=req.amount, currency=req.currency, counterparty=req.counterparty,
            mcc=req.mcc, risk_score=risk_score, policy_id=req.agent_id, checks=checks,
            seq=rec.seq, latency_ms=round((perf_counter() - t0) * 1000, 4), timestamp=now)

    # ---- the pipeline ----------------------------------------------------
    def decide(self, req: ActionRequest, now: Optional[float] = None) -> DecisionResponse:
        now = now or time.time()
        t0 = perf_counter()
        with self._lock:
            # 1. Emergency stop (fail-closed, checked first).
            if self.control.is_halted():
                return self._finalize(req, Outcome.DENY, "Fleet emergency-stopped",
                    [CheckResult(name="emergency_stop", passed=False, detail="fleet halted")],
                    0, t0, now)

            # 2. Per-agent revocation.
            if self.control.is_revoked(req.agent_id):
                return self._finalize(req, Outcome.DENY, f"Agent '{req.agent_id}' is revoked",
                    [CheckResult(name="revocation", passed=False, detail="agent revoked")],
                    0, t0, now)

            # Unknown agent -> default deny.
            policy = self.policies.get(req.agent_id)
            if policy is None:
                return self._finalize(req, Outcome.DENY,
                    f"Unknown agent '{req.agent_id}' (default-deny)",
                    [CheckResult(name="identity", passed=False, detail="no policy for agent")],
                    0, t0, now)

            # 3. Policy (granular permissions).
            pol_ok, pol_reason, checks = policy_engine.evaluate(policy, req, now)
            if not pol_ok:
                return self._finalize(req, Outcome.DENY, pol_reason, checks, 0, t0, now)

            # 4. Spend caps + velocity.
            velocity = self._velocity_for(policy, req.action)
            spend_ok, spend_reason, spend_checks = self.spend.check(
                req.agent_id, req.amount, req.mcc, policy.caps, velocity, now)
            checks = checks + spend_checks
            if not spend_ok:
                return self._finalize(req, Outcome.DENY, spend_reason, checks, 0, t0, now)

            # 5. Risk scoring -> human-in-the-loop hold.
            vcount = self.spend.snapshot(req.agent_id, velocity, now)["velocity_count"]
            vmax = velocity.max_count if velocity else 0
            score, factors = risk_mod.score(
                req, policy.caps, self._seen_counterparties[req.agent_id],
                vcount, vmax, now)
            checks.append(CheckResult(name="risk_score", passed=score < self.config.risk_threshold,
                detail=f"score {score} vs threshold {self.config.risk_threshold} :: "
                       + "; ".join(f"{f.name}+{f.points}" for f in factors)))

            if self.config.hitl_enabled and score >= self.config.risk_threshold:
                resp = self._finalize(req, Outcome.HOLD,
                    f"Held for operator approval (risk {score} >= {self.config.risk_threshold})",
                    checks, score, t0, now)
                self.pending[resp.seq] = {"req": req.model_dump(), "risk": score,
                                          "factors": [f.__dict__ for f in factors]}
                return resp

            # 6. Allow -> reserve budget, record counterparty.
            self.spend.reserve(req.agent_id, req.amount, req.mcc, now)
            if req.counterparty:
                self._seen_counterparties[req.agent_id].add(req.counterparty)
            return self._finalize(req, Outcome.ALLOW, "Approved", checks, score, t0, now)

    # ---- HITL approval ---------------------------------------------------
    def approve_pending(self, seq: int) -> Optional[DecisionResponse]:
        with self._lock:
            ctx = self.pending.pop(seq, None)
            if ctx is None:
                return None
            req = ActionRequest(**ctx["req"])
            now = time.time()
            t0 = perf_counter()
            self.spend.reserve(req.agent_id, req.amount, req.mcc, now)
            if req.counterparty:
                self._seen_counterparties[req.agent_id].add(req.counterparty)
            return self._finalize(req, Outcome.ALLOW,
                f"Approved by operator (was held, risk {ctx['risk']})",
                [CheckResult(name="operator_approval", passed=True, detail="approved")],
                ctx["risk"], t0, now)

    def reject_pending(self, seq: int) -> Optional[DecisionResponse]:
        with self._lock:
            ctx = self.pending.pop(seq, None)
            if ctx is None:
                return None
            req = ActionRequest(**ctx["req"])
            now = time.time()
            t0 = perf_counter()
            return self._finalize(req, Outcome.DENY,
                f"Rejected by operator (was held, risk {ctx['risk']})",
                [CheckResult(name="operator_approval", passed=False, detail="rejected")],
                ctx["risk"], t0, now)

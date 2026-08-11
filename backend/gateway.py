"""The Aegis gateway — the Policy Enforcement Point (PEP).

Every agent action flows through `decide`, which runs the ordered, fail-closed
pipeline and composes the control plane, policy engine, spend tracker, risk
scorer, ledger and audit log.

    authn -> kill-switch -> revoked -> identity -> fx -> policy
          -> spend/velocity -> risk(HOLD) -> ALLOW + reserve + post + audit

The single most important change in this file: that sequence now lives in
`_run_gates()`, and **the approval path calls it too**. `approve_pending()` used
to reach past every control straight into `spend.reserve`, which made it a
second, ungoverned pipeline. A held $248,000 transfer could be released while
the fleet was emergency-stopped, after the agent had been revoked, and past a
fully consumed cap — all three while the banner said the fleet was stopped.
Operator approval is a vote on risk, never an override of enforcement.
"""
from __future__ import annotations

import sys
import threading
import time
from time import perf_counter
from typing import Optional

import policy_engine
import risk as risk_mod
from audit import AuditLog, AuditWriteFailure
from control import ControlPlane
from fx import FXTable, MissingRate
from models import (ActionRequest, ActorType, CheckResult, DecisionResponse,
                    EventType, GovernanceConfig, Hold, HoldStatus, Outcome,
                    Policy)
from risk import CounterpartyStats
from spend import SpendTracker


class GateResult:
    """Outcome of the shared gate sequence. `allowed` means every hard control
    passed; the risk score is advisory and decides HOLD vs ALLOW separately."""

    def __init__(self, allowed: bool, reason: str, checks: list[CheckResult],
                 amount_usd: float, risk_score: int = 0, factors: Optional[list] = None,
                 policy: Optional[Policy] = None, velocity=None):
        self.allowed = allowed
        self.reason = reason
        self.checks = checks
        self.amount_usd = amount_usd
        self.risk_score = risk_score
        self.factors = factors or []
        self.policy = policy
        self.velocity = velocity


class Gateway:
    def __init__(self, *, policies: dict[str, Policy], spend: SpendTracker,
                 control: ControlPlane, audit: AuditLog, config: GovernanceConfig,
                 store=None, fx: Optional[FXTable] = None, ledger=None,
                 incidents=None):
        self.policies = policies
        self.spend = spend
        self.control = control
        self.audit = audit
        self.config = config
        self.store = store
        self.fx = fx or FXTable()
        self.ledger = ledger
        self.incidents = incidents
        self._lock = threading.RLock()
        # HOLD queue: seq -> Hold. Durable; rehydrated from the store at startup.
        self.pending: dict[int, Hold] = {}
        if store is not None:
            for hold in store.load_open_holds():
                self.pending[hold.seq] = hold

    # ---- helpers ---------------------------------------------------------
    def _velocity_for(self, policy: Policy, action: str):
        rule = policy_engine.find_rule(policy, action)
        return rule.conditions.velocity if rule else None

    def _counterparty_stats(self, agent_id: str, counterparty: Optional[str]
                            ) -> Optional[CounterpartyStats]:
        if not counterparty or self.store is None:
            return None
        row = self.store.load_counterparties().get((agent_id, counterparty))
        if row is None:
            return None
        return CounterpartyStats(payment_count=row["payment_count"],
                                 total_usd=row["total_usd"],
                                 first_seen=row["first_seen"], last_seen=row["last_seen"])

    def _finalize(self, req: ActionRequest, outcome: Outcome, reason: str,
                  checks: list[CheckResult], risk_score: int, t0: float,
                  now: float, amount_usd: float, policy_version: int = 0,
                  actor_type: ActorType = ActorType.AGENT, actor_id: str = "",
                  event_type: EventType = EventType.DECISION) -> DecisionResponse:
        try:
            rec = self.audit.append(
                agent_id=req.agent_id, action=req.action, amount=req.amount,
                currency=req.currency, counterparty=req.counterparty, mcc=req.mcc,
                outcome=outcome, reason=reason, policy_id=req.agent_id,
                risk_score=risk_score, timestamp=now, amount_usd=amount_usd,
                actor_type=actor_type, actor_id=actor_id or req.agent_id,
                event_type=event_type, policy_version=policy_version,
                request_id=req.request_id)
            seq = rec.seq
        except AuditWriteFailure as exc:
            # An action Aegis cannot record is an action Aegis does not permit.
            # This used to raise out of the pipeline as a 500 with no decision and
            # no trace anywhere.
            print(f"[aegis][AUDIT-WRITE-FAILURE] {time.strftime('%Y-%m-%d %H:%M:%S')} "
                  f"agent={req.agent_id} action={req.action} amount={req.amount} "
                  f"intended={outcome} error={exc}", file=sys.stderr, flush=True)
            outcome = Outcome.DENY
            reason = "Audit log unavailable, failing closed (action not permitted)"
            checks = checks + [CheckResult(name="audit_durability", passed=False,
                                           detail=str(exc))]
            seq = None
        return DecisionResponse(
            outcome=outcome, reason=reason, agent_id=req.agent_id, action=req.action,
            amount=req.amount, currency=req.currency, amount_usd=amount_usd,
            counterparty=req.counterparty, mcc=req.mcc, risk_score=risk_score,
            policy_id=req.agent_id, checks=checks, seq=seq,
            latency_ms=round((perf_counter() - t0) * 1000, 4), timestamp=now,
            request_id=req.request_id)

    # ---- the shared gate sequence ---------------------------------------
    def _run_gates(self, req: ActionRequest, now: float) -> GateResult:
        """Every hard control, in order, fail-closed. Called by the action path
        AND by the approval path, which is what makes an approval unable to
        outrun the kill switch, a revocation or a consumed cap."""
        # 1. Emergency stop.
        if self.control.is_halted():
            return GateResult(False, "Fleet emergency-stopped", [CheckResult(
                name="emergency_stop", passed=False,
                detail=self.control.halt_reason() or "fleet halted")], req.amount)

        # 2. Per-agent revocation.
        if self.control.is_revoked(req.agent_id):
            reason = self.control.revocation_reason(req.agent_id)
            return GateResult(False, f"Agent '{req.agent_id}' is revoked", [CheckResult(
                name="revocation", passed=False,
                detail=reason or "agent revoked")], req.amount)

        # 3. Identity: unknown agent -> default deny.
        policy = self.policies.get(req.agent_id)
        if policy is None:
            return GateResult(False, f"Unknown agent '{req.agent_id}' (default-deny)",
                              [CheckResult(name="identity", passed=False,
                                           detail="no policy for agent")], req.amount)
        checks = [CheckResult(name="emergency_stop", passed=True, detail="fleet running"),
                  CheckResult(name="revocation", passed=True, detail="agent active"),
                  CheckResult(name="identity", passed=True,
                              detail=f"policy v{policy.version} for '{req.agent_id}'")]

        # 4. Currency normalization. A missing rate is a denial, never a guess.
        try:
            amount_usd = self.fx.to_usd(req.amount, req.currency)
        except MissingRate as exc:
            checks.append(CheckResult(name="fx_normalize", passed=False, detail=str(exc)))
            return GateResult(False, f"No FX rate for '{req.currency}', failing closed",
                              checks, req.amount, policy=policy)
        checks.append(CheckResult(
            name="fx_normalize", passed=True,
            detail=(f"{req.amount:,.2f} {req.currency} = {amount_usd:,.2f} USD"
                    if req.currency != "USD" else f"{amount_usd:,.2f} USD")))

        # 5. Policy (granular permissions), evaluated against the USD figure.
        pol_ok, pol_reason, pol_checks = policy_engine.evaluate(policy, req, now, amount_usd)
        checks += pol_checks
        if not pol_ok:
            return GateResult(False, pol_reason, checks, amount_usd, policy=policy)

        # 6. Spend caps (per-txn, daily, per-MCC, fleet) + velocity.
        velocity = self._velocity_for(policy, req.action)
        spend_ok, spend_reason, spend_checks = self.spend.check(
            req.agent_id, amount_usd, req.mcc, policy.caps, velocity, now)
        checks += spend_checks
        if not spend_ok:
            return GateResult(False, spend_reason, checks, amount_usd, policy=policy,
                              velocity=velocity)

        # 7. Risk scoring (advisory: decides HOLD vs ALLOW, never overrides above).
        vcount = self.spend.snapshot(req.agent_id, velocity, now)["velocity_count"]
        vmax = velocity.max_count if velocity else 0
        score, factors = risk_mod.score(
            req, policy.caps, self._counterparty_stats(req.agent_id, req.counterparty),
            vcount, vmax, now, self.config, amount_usd)
        checks.append(CheckResult(
            name="risk_score", passed=score < self.config.risk_threshold,
            detail=f"score {score} vs threshold {self.config.risk_threshold} :: "
                   + ("; ".join(f"{f.name}+{f.points}" for f in factors) or "no factors")))
        return GateResult(True, "All controls passed", checks, amount_usd, score,
                          factors, policy, velocity)

    # ---- commit ----------------------------------------------------------
    def _commit_allow(self, req: ActionRequest, amount_usd: float, seq: Optional[int],
                      now: float) -> None:
        self.spend.reserve(req.agent_id, amount_usd, req.mcc, now)
        if req.counterparty and self.store is not None:
            self.store.record_counterparty(req.agent_id, req.counterparty, amount_usd, now)
        if self.ledger is not None and seq is not None:
            self.ledger.post_payment(audit_seq=seq, agent_id=req.agent_id,
                                     counterparty=req.counterparty,
                                     amount_usd=amount_usd, now=now)

    # ---- the pipeline ----------------------------------------------------
    def decide(self, req: ActionRequest, now: Optional[float] = None) -> DecisionResponse:
        now = now or time.time()
        t0 = perf_counter()

        # Idempotency: a retried action must not charge twice.
        if req.request_id and self.store is not None:
            cached = self.store.find_idempotent(req.request_id, req.agent_id)
            if cached is not None:
                cached = dict(cached)
                cached["replayed"] = True
                cached["latency_ms"] = round((perf_counter() - t0) * 1000, 4)
                return DecisionResponse(**cached)

        self.expire_holds(now)

        with self._lock:
            self.spend.record_attempt(req.agent_id, now)
            gate = self._run_gates(req, now)
            pv = gate.policy.version if gate.policy else 0

            if not gate.allowed:
                resp = self._finalize(req, Outcome.DENY, gate.reason, gate.checks, 0,
                                      t0, now, gate.amount_usd, pv)
            elif self.config.hitl_enabled and gate.risk_score >= self.config.risk_threshold:
                resp = self._finalize(
                    req, Outcome.HOLD,
                    f"Held for operator approval (risk {gate.risk_score} >= "
                    f"{self.config.risk_threshold})",
                    gate.checks, gate.risk_score, t0, now, gate.amount_usd, pv)
                if resp.seq is not None:
                    self._create_hold(req, resp.seq, gate, now)
            else:
                resp = self._finalize(req, Outcome.ALLOW, "Approved", gate.checks,
                                      gate.risk_score, t0, now, gate.amount_usd, pv)
                if resp.outcome == Outcome.ALLOW:
                    self._commit_allow(req, gate.amount_usd, resp.seq, now)

        if self.incidents is not None:
            self.incidents.record_decision(req.agent_id, resp.outcome, now)
        if req.request_id and self.store is not None and resp.seq is not None:
            self.store.save_idempotent(req.request_id, req.agent_id, resp.seq,
                                       resp.model_dump(mode="json"))
        return resp

    # ---- HOLD lifecycle --------------------------------------------------
    def _create_hold(self, req: ActionRequest, seq: int, gate: GateResult,
                     now: float) -> Hold:
        ttl = self.config.hold_ttl_seconds
        hold = Hold(seq=seq, agent_id=req.agent_id, request=req,
                    risk_score=gate.risk_score,
                    factors=[f.__dict__ for f in gate.factors],
                    created_at=now, escalates_at=now + ttl / 2, expires_at=now + ttl)
        self.pending[seq] = hold
        if self.store is not None:
            self.store.save_hold(hold)
        return hold

    def expire_holds(self, now: Optional[float] = None) -> list[Hold]:
        """Escalate at half TTL, auto-deny at full TTL. A hold nobody acts on used
        to sit in memory forever and vanish on restart, which is an unbounded
        implicit approval queue with no owner."""
        now = now or time.time()
        changed: list[Hold] = []
        with self._lock:
            for seq, hold in list(self.pending.items()):
                if now >= hold.expires_at:
                    hold.status = HoldStatus.EXPIRED
                    hold.resolved_at = now
                    hold.resolved_by = "aegis-timeout"
                    hold.resolution_reason = (
                        f"No operator decision within {self.config.hold_ttl_seconds}s; "
                        "auto-denied (fail-closed)")
                    self.pending.pop(seq, None)
                    self._persist_hold(hold)
                    self._audit_hold_event(hold, Outcome.DENY, "hold.expired",
                                           hold.resolution_reason, now)
                    changed.append(hold)
                elif (hold.status == HoldStatus.PENDING and now >= hold.escalates_at):
                    hold.status = HoldStatus.ESCALATED
                    self._persist_hold(hold)
                    self._audit_hold_event(
                        hold, Outcome.HOLD, "hold.escalated",
                        f"No decision after {self.config.hold_ttl_seconds // 2}s; "
                        "escalated to a second approver", now)
                    changed.append(hold)
        return changed

    def _persist_hold(self, hold: Hold) -> None:
        if self.store is not None:
            self.store.save_hold(hold)

    def _audit_hold_event(self, hold: Hold, outcome: Outcome, action: str,
                          reason: str, now: float) -> None:
        try:
            self.audit.append(
                agent_id=hold.agent_id, action=action, amount=hold.request.amount,
                currency=hold.request.currency, counterparty=hold.request.counterparty,
                mcc=hold.request.mcc, outcome=outcome, reason=reason,
                policy_id=hold.agent_id, risk_score=hold.risk_score, timestamp=now,
                amount_usd=hold.request.amount, actor_type=ActorType.SYSTEM,
                actor_id="hold-timer", event_type=EventType.APPROVAL)
        except AuditWriteFailure:
            pass

    def approve_pending(self, seq: int, operator: str = "operator",
                        now: Optional[float] = None) -> Optional[DecisionResponse]:
        """Release a held action — if, and only if, every hard control still
        passes at release time. The human is voting on risk, not overriding
        enforcement, so a fleet halted since the hold was created still denies."""
        now = now or time.time()
        t0 = perf_counter()
        with self._lock:
            hold = self.pending.get(seq)
            if hold is None:
                return None
            req = hold.request
            self.spend.record_attempt(req.agent_id, now)
            gate = self._run_gates(req, now)
            pv = gate.policy.version if gate.policy else 0

            if not gate.allowed:
                hold.status = HoldStatus.REFUSED
                hold.resolved_at = now
                hold.resolved_by = operator
                hold.resolution_reason = gate.reason
                self.pending.pop(seq, None)
                self._persist_hold(hold)
                return self._finalize(
                    req, Outcome.DENY,
                    f"Approval by {operator} refused at release: {gate.reason}",
                    gate.checks + [CheckResult(name="operator_approval", passed=True,
                                               detail=f"approved by {operator}")],
                    hold.risk_score, t0, now, gate.amount_usd, pv,
                    actor_type=ActorType.OPERATOR, actor_id=operator,
                    event_type=EventType.APPROVAL)

            hold.status = HoldStatus.APPROVED
            hold.resolved_at = now
            hold.resolved_by = operator
            hold.resolution_reason = "approved by operator, all gates re-checked"
            self.pending.pop(seq, None)
            self._persist_hold(hold)
            resp = self._finalize(
                req, Outcome.ALLOW,
                f"Approved by {operator} (was held at risk {hold.risk_score}; "
                "all gates re-checked at release)",
                gate.checks + [CheckResult(name="operator_approval", passed=True,
                                           detail=f"approved by {operator}")],
                hold.risk_score, t0, now, gate.amount_usd, pv,
                actor_type=ActorType.OPERATOR, actor_id=operator,
                event_type=EventType.APPROVAL)
            if resp.outcome == Outcome.ALLOW:
                self._commit_allow(req, gate.amount_usd, resp.seq, now)
            return resp

    def reject_pending(self, seq: int, operator: str = "operator",
                       now: Optional[float] = None) -> Optional[DecisionResponse]:
        now = now or time.time()
        t0 = perf_counter()
        with self._lock:
            hold = self.pending.get(seq)
            if hold is None:
                return None
            hold.status = HoldStatus.REJECTED
            hold.resolved_at = now
            hold.resolved_by = operator
            hold.resolution_reason = "rejected by operator"
            self.pending.pop(seq, None)
            self._persist_hold(hold)
            req = hold.request
            return self._finalize(
                req, Outcome.DENY,
                f"Rejected by {operator} (was held, risk {hold.risk_score})",
                [CheckResult(name="operator_approval", passed=False,
                             detail=f"rejected by {operator}")],
                hold.risk_score, t0, now, req.amount, 0,
                actor_type=ActorType.OPERATOR, actor_id=operator,
                event_type=EventType.APPROVAL)

    def pending_list(self) -> list[dict]:
        return [{"seq": h.seq, "agent_id": h.agent_id, "risk": h.risk_score,
                 "req": h.request.model_dump(mode="json"), "factors": h.factors,
                 "status": h.status.value, "created_at": h.created_at,
                 "escalates_at": h.escalates_at, "expires_at": h.expires_at}
                for h in sorted(self.pending.values(), key=lambda x: x.seq)]

    def reset(self) -> None:
        self.pending.clear()

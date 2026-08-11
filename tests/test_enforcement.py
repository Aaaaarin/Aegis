"""Enforcement-accuracy suite. This is the evidence for the challenge's
"policy enforcement accuracy" and "auditability" requirements: the exact
allow/deny matrix, spend-cap boundaries, control-plane behavior, and audit
tamper detection.
"""
import time

import pytest

import policy_engine
from audit import AuditLog
from control import ControlPlane
from gateway import Gateway
from models import ActionRequest, GovernanceConfig, Outcome
from seed import seed_config, seed_policies
from spend import SpendTracker
from store import Store


# --------------------------------------------------------------------------
def build_gateway(fleet_cap=3_000_000, threshold=75, hitl=True):
    store = Store(":memory:")
    policies = {p.agent_id: p for p in seed_policies()}
    config = GovernanceConfig(fleet_daily_cap=fleet_cap, risk_threshold=threshold,
                              hitl_enabled=hitl)
    spend = SpendTracker(config.fleet_daily_cap)
    control = ControlPlane()
    audit = AuditLog(store)
    return Gateway(policies=policies, spend=spend, control=control,
                   audit=audit, config=config)


def req(agent_id, action, **kw):
    return ActionRequest(agent_id=agent_id, action=action, **kw)


# ---- policy engine (granular permissions) --------------------------------
def test_allow_within_policy():
    p = {x.agent_id: x for x in seed_policies()}["billpay-agent"]
    ok, reason, _ = policy_engine.evaluate(p, req("billpay-agent", "payment.send",
                                                  amount=1000, counterparty="ConEd", mcc="utilities"))
    assert ok, reason


def test_deny_over_max_amount():
    p = {x.agent_id: x for x in seed_policies()}["billpay-agent"]
    ok, _, _ = policy_engine.evaluate(p, req("billpay-agent", "payment.send",
                                             amount=99_999, counterparty="ConEd", mcc="utilities"))
    assert not ok


def test_deny_mcc_not_allowed():
    p = {x.agent_id: x for x in seed_policies()}["billpay-agent"]
    ok, _, _ = policy_engine.evaluate(p, req("billpay-agent", "payment.send",
                                             amount=100, counterparty="ConEd", mcc="gambling"))
    assert not ok


def test_deny_counterparty_not_allowlisted():
    p = {x.agent_id: x for x in seed_policies()}["billpay-agent"]
    ok, _, _ = policy_engine.evaluate(p, req("billpay-agent", "payment.send",
                                             amount=100, counterparty="ShellCo", mcc="utilities"))
    assert not ok


def test_default_deny_ungranted_action():
    p = {x.agent_id: x for x in seed_policies()}["billpay-agent"]
    ok, _, _ = policy_engine.evaluate(p, req("billpay-agent", "payment.approve", amount=1))
    assert not ok


def test_separation_of_duties():
    # procurement-agent can payee.create, so it must NOT be able to payment.approve.
    p = {x.agent_id: x for x in seed_policies()}["procurement-agent"]
    p.allow.append(type(p.allow[0])(action="payment.approve"))  # pretend it was granted
    conflict = policy_engine.sod_conflict(p.allowed_actions(), "payment.approve")
    assert conflict == "payee.create"


# ---- spend caps ----------------------------------------------------------
def test_per_txn_cap():
    st = SpendTracker(10_000_000)
    from models import Caps
    ok, _, _ = st.check("a", 6000, None, Caps(per_txn=5000, daily=50000), None, time.time())
    assert not ok


def test_agent_daily_cap():
    from models import Caps
    st = SpendTracker(10_000_000)
    now = time.time()
    caps = Caps(per_txn=5000, daily=8000)
    ok, _, _ = st.check("a", 5000, None, caps, None, now); assert ok
    st.reserve("a", 5000, None, now)
    ok, _, _ = st.check("a", 5000, None, caps, None, now)  # would reach 10000 > 8000
    assert not ok


def test_fleet_cap():
    from models import Caps
    st = SpendTracker(1000)
    ok, _, _ = st.check("a", 1500, None, Caps(), None, time.time())
    assert not ok


def test_velocity_limit():
    from models import Caps, Velocity
    st = SpendTracker(10_000_000)
    now = time.time()
    v = Velocity(max_count=3, per_seconds=60)
    for _ in range(3):
        ok, _, _ = st.check("a", 1, None, Caps(), v, now); assert ok
        st.reserve("a", 1, None, now)
    ok, _, _ = st.check("a", 1, None, Caps(), v, now)
    assert not ok  # 4th within window


# ---- gateway pipeline ----------------------------------------------------
def test_emergency_stop_denies_everything():
    g = build_gateway()
    g.control.emergency_stop()
    d = g.decide(req("billpay-agent", "payment.send", amount=100,
                     counterparty="ConEd", mcc="utilities"))
    assert d.outcome == Outcome.DENY and "emergency" in d.reason.lower()


def test_revoked_agent_denied():
    g = build_gateway()
    g.control.revoke("billpay-agent")
    d = g.decide(req("billpay-agent", "payment.send", amount=100,
                     counterparty="ConEd", mcc="utilities"))
    assert d.outcome == Outcome.DENY and "revoked" in d.reason.lower()


def test_happy_path_allow():
    g = build_gateway()
    d = g.decide(req("billpay-agent", "payment.send", amount=1000,
                     counterparty="ConEd", mcc="utilities"))
    assert d.outcome == Outcome.ALLOW


def test_high_risk_holds():
    g = build_gateway(threshold=75, hitl=True)
    d = g.decide(req("treasury-agent", "transfer.internal", amount=248000,
                     counterparty="payroll-account"))
    assert d.outcome == Outcome.HOLD
    assert d.seq in g.pending


def test_unknown_agent_default_deny():
    g = build_gateway()
    d = g.decide(req("ghost-agent", "payment.send", amount=1))
    assert d.outcome == Outcome.DENY


# ---- audit integrity -----------------------------------------------------
def test_audit_chain_verifies():
    g = build_gateway()
    for i in range(5):
        g.decide(req("billpay-agent", "payment.send", amount=100,
                     counterparty="ConEd", mcc="utilities"))
    result = g.audit.verify_chain()
    assert result["ok"], result


def test_audit_tamper_detected():
    g = build_gateway()
    for i in range(5):
        g.decide(req("billpay-agent", "payment.send", amount=100,
                     counterparty="ConEd", mcc="utilities"))
    seq = g.audit.tamper_last_allow()
    assert seq is not None
    result = g.audit.verify_chain()
    assert not result["ok"]
    assert result["broken_seq"] == seq

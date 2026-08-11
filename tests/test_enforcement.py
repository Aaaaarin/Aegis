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


# The fully wired gateway (store, ledger, FX, incidents) lives in conftest, so
# these tests exercise the same object graph the server runs.
from conftest import build_gateway, req  # noqa: E402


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
    """Velocity is measured on ATTEMPTS, so a denied probe costs budget too."""
    from models import Caps, Velocity
    st = SpendTracker(10_000_000)
    now = time.time()
    v = Velocity(max_count=3, per_seconds=60)
    for _ in range(3):
        ok, _, _ = st.check("a", 1, None, Caps(), v, now); assert ok
        st.record_attempt("a", now)
        st.reserve("a", 1, None, now)
    ok, _, _ = st.check("a", 1, None, Caps(), v, now)
    assert not ok  # 4th within window


def test_per_mcc_cap():
    from models import Caps
    st = SpendTracker(10_000_000)
    now = time.time()
    caps = Caps(per_txn=5_000, daily=50_000, per_mcc={"telecom": 6_000})
    ok, _, _ = st.check("a", 5_000, "telecom", caps, None, now); assert ok
    st.reserve("a", 5_000, "telecom", now)
    ok, reason, _ = st.check("a", 5_000, "telecom", caps, None, now)
    assert not ok and "Per-MCC" in reason
    # A different category is unaffected by the telecom ceiling.
    ok, _, _ = st.check("a", 5_000, "saas", caps, None, now); assert ok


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

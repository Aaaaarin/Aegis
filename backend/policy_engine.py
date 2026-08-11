"""Policy Decision Point (PDP) — the granular per-agent permission model.

Declarative, Cedar/OPA-inspired: for a given agent (principal) attempting an
action on a resource under some context, decide allow/deny. The `evaluate`
signature is deliberately engine-agnostic so OPA or Cedar can be dropped in
behind it in production without touching the gateway.

Enforcement is DEFAULT-DENY: an action is allowed only if a matching allow rule
exists and all of its conditions pass.
"""
from __future__ import annotations

import time
from typing import Optional

from models import ActionRequest, CheckResult, Conditions, Policy

# Separation-of-duties: actions that must not be held by the same agent.
# If an agent is granted one side and attempts the other, deny.
SOD_PAIRS: set[tuple[str, str]] = {
    ("payee.create", "payment.approve"),
    ("payment.initiate", "payment.approve"),
}


def sod_conflict(allowed_actions: set[str], action: str) -> Optional[str]:
    """Return the conflicting action if `action` violates SoD given the agent's
    other granted actions, else None."""
    for a, b in SOD_PAIRS:
        if action == a and b in allowed_actions:
            return b
        if action == b and a in allowed_actions:
            return a
    return None


def _within_window(window: str, now: float) -> bool:
    """window is 'HH:MM-HH:MM' in local time."""
    try:
        start_s, end_s = window.split("-")
        lt = time.localtime(now)
        cur = lt.tm_hour * 60 + lt.tm_min
        sh, sm = map(int, start_s.split(":"))
        eh, em = map(int, end_s.split(":"))
        start, end = sh * 60 + sm, eh * 60 + em
        return start <= cur <= end if start <= end else (cur >= start or cur <= end)
    except Exception:
        return True


def _check_conditions(cond: Conditions, req: ActionRequest, now: float) -> list[CheckResult]:
    checks: list[CheckResult] = []

    if cond.max_amount is not None:
        ok = req.amount <= cond.max_amount
        checks.append(CheckResult(
            name="max_amount", passed=ok,
            detail=f"{req.amount:,.2f} <= {cond.max_amount:,.2f}" if ok
            else f"{req.amount:,.2f} exceeds per-action max {cond.max_amount:,.2f}"))

    if cond.mcc_allowlist is not None:
        ok = req.mcc in cond.mcc_allowlist
        checks.append(CheckResult(
            name="mcc_allowlist", passed=ok,
            detail=f"mcc '{req.mcc}' allowed" if ok
            else f"mcc '{req.mcc}' not in allowlist {cond.mcc_allowlist}"))

    if cond.counterparty_denylist and req.counterparty in cond.counterparty_denylist:
        checks.append(CheckResult(
            name="counterparty_denylist", passed=False,
            detail=f"counterparty '{req.counterparty}' is explicitly blocked"))

    if cond.counterparty_allowlist is not None:
        ok = req.counterparty in cond.counterparty_allowlist
        checks.append(CheckResult(
            name="counterparty_allowlist", passed=ok,
            detail=f"counterparty '{req.counterparty}' allowed" if ok
            else f"counterparty '{req.counterparty}' not in allowlist"))

    if cond.time_window is not None:
        ok = _within_window(cond.time_window, now)
        checks.append(CheckResult(
            name="time_window", passed=ok,
            detail=f"within {cond.time_window}" if ok
            else f"outside allowed window {cond.time_window}"))

    return checks


def evaluate(policy: Policy, req: ActionRequest, now: Optional[float] = None
             ) -> tuple[bool, str, list[CheckResult]]:
    """Return (allowed, reason, checks). Velocity and spend caps are enforced
    separately in the spend tracker (they need historical state)."""
    now = now or time.time()
    checks: list[CheckResult] = []

    # Explicit deny wins.
    if req.action in policy.deny_actions:
        checks.append(CheckResult(name="explicit_deny", passed=False,
                                  detail=f"action '{req.action}' is explicitly denied"))
        return False, f"Action '{req.action}' explicitly denied by policy", checks

    # Separation of duties.
    conflict = sod_conflict(policy.allowed_actions(), req.action)
    if conflict:
        checks.append(CheckResult(name="separation_of_duties", passed=False,
                                  detail=f"'{req.action}' conflicts with granted '{conflict}'"))
        return (False,
                f"Separation-of-duties violation: '{req.action}' cannot be held with '{conflict}'",
                checks)

    # Default-deny: need a matching allow rule.
    rule = next((r for r in policy.allow if r.action == req.action), None)
    if rule is None:
        checks.append(CheckResult(name="grant", passed=False,
                                  detail=f"no allow rule for '{req.action}' (default-deny)"))
        return False, f"No permission granted for action '{req.action}' (default-deny)", checks

    checks.append(CheckResult(name="grant", passed=True,
                              detail=f"allow rule matched for '{req.action}'"))
    cond_checks = _check_conditions(rule.conditions, req, now)
    checks.extend(cond_checks)

    failed = [c for c in cond_checks if not c.passed]
    if failed:
        return False, f"Policy condition failed: {failed[0].detail}", checks
    return True, "Policy conditions satisfied", checks

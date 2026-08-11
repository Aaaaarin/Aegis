"""Dynamic spend caps and velocity limits, enforced in real time.

Atomic check-and-reserve counters, per scope:
  - per-transaction ceiling (from policy caps)
  - per-agent rolling daily total
  - per-fleet rolling daily total
  - per-MCC rolling daily total
  - rolling velocity window (max N actions per T seconds)

All state is in-process (a single gateway serves the whole fleet in the demo),
which is the simplest thing that is correct. In production this is the swap
point for Redis atomic counters. The gateway serializes every decision through
one lock, so `check` (read-only) followed by `reserve` (commit) is atomic.
"""
from __future__ import annotations

import time
from collections import defaultdict, deque

from models import Caps, CheckResult, Velocity


def _day_key(now: float) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(now))


class SpendTracker:
    def __init__(self, fleet_daily_cap: float):
        self.fleet_daily_cap = fleet_daily_cap
        self._day = _day_key(time.time())
        self._agent_daily: dict[str, float] = defaultdict(float)
        self._mcc_daily: dict[str, float] = defaultdict(float)
        self._fleet_daily: float = 0.0
        self._velocity: dict[str, deque[float]] = defaultdict(deque)

    # -- day rollover ------------------------------------------------------
    def _roll(self, now: float) -> None:
        d = _day_key(now)
        if d != self._day:
            self._day = d
            self._agent_daily.clear()
            self._mcc_daily.clear()
            self._fleet_daily = 0.0

    def _velocity_count(self, agent_id: str, per_seconds: int, now: float) -> int:
        win = self._velocity[agent_id]
        cutoff = now - per_seconds
        while win and win[0] < cutoff:
            win.popleft()
        return len(win)

    # -- checks (read-only) ------------------------------------------------
    def check(self, agent_id: str, amount: float, mcc: str | None,
              caps: Caps, velocity: Velocity | None, now: float
              ) -> tuple[bool, str, list[CheckResult]]:
        self._roll(now)
        checks: list[CheckResult] = []

        if caps.per_txn is not None:
            ok = amount <= caps.per_txn
            checks.append(CheckResult(name="cap_per_txn", passed=ok,
                detail=f"{amount:,.2f} <= per-txn {caps.per_txn:,.2f}" if ok
                else f"{amount:,.2f} exceeds per-txn cap {caps.per_txn:,.2f}"))
            if not ok:
                return False, f"Per-transaction cap exceeded ({amount:,.2f} > {caps.per_txn:,.2f})", checks

        if caps.daily is not None:
            projected = self._agent_daily[agent_id] + amount
            ok = projected <= caps.daily
            checks.append(CheckResult(name="cap_agent_daily", passed=ok,
                detail=f"day total {projected:,.2f} <= {caps.daily:,.2f}" if ok
                else f"day total would reach {projected:,.2f}, cap {caps.daily:,.2f}"))
            if not ok:
                return False, f"Agent daily cap exceeded ({projected:,.2f} > {caps.daily:,.2f})", checks

        projected_fleet = self._fleet_daily + amount
        ok = projected_fleet <= self.fleet_daily_cap
        checks.append(CheckResult(name="cap_fleet_daily", passed=ok,
            detail=f"fleet total {projected_fleet:,.2f} <= {self.fleet_daily_cap:,.2f}" if ok
            else f"fleet total would reach {projected_fleet:,.2f}, cap {self.fleet_daily_cap:,.2f}"))
        if not ok:
            return False, f"Fleet-wide daily cap exceeded ({projected_fleet:,.2f} > {self.fleet_daily_cap:,.2f})", checks

        if velocity is not None:
            count = self._velocity_count(agent_id, velocity.per_seconds, now)
            ok = count < velocity.max_count
            checks.append(CheckResult(name="velocity", passed=ok,
                detail=f"{count}/{velocity.max_count} in {velocity.per_seconds}s" if ok
                else f"velocity limit hit ({count} >= {velocity.max_count} in {velocity.per_seconds}s)"))
            if not ok:
                return False, f"Velocity limit exceeded ({count} >= {velocity.max_count} per {velocity.per_seconds}s)", checks

        return True, "Within all spend caps", checks

    # -- commit ------------------------------------------------------------
    def reserve(self, agent_id: str, amount: float, mcc: str | None, now: float) -> None:
        self._roll(now)
        self._agent_daily[agent_id] += amount
        self._fleet_daily += amount
        if mcc:
            self._mcc_daily[mcc] += amount
        self._velocity[agent_id].append(now)

    def set_fleet_cap(self, cap: float) -> None:
        self.fleet_daily_cap = cap

    # -- snapshots for dashboard gauges ------------------------------------
    def agent_spent(self, agent_id: str) -> float:
        return self._agent_daily.get(agent_id, 0.0)

    def snapshot(self, agent_id: str, velocity: Velocity | None = None,
                 now: float | None = None) -> dict:
        now = now or time.time()
        vcount = self._velocity_count(agent_id, velocity.per_seconds, now) if velocity else 0
        return {
            "agent_daily": self._agent_daily.get(agent_id, 0.0),
            "fleet_daily": self._fleet_daily,
            "velocity_count": vcount,
        }

    def fleet_snapshot(self) -> dict:
        return {
            "fleet_daily": self._fleet_daily,
            "fleet_cap": self.fleet_daily_cap,
            "by_mcc": dict(self._mcc_daily),
            "by_agent": dict(self._agent_daily),
            "day": self._day,
        }

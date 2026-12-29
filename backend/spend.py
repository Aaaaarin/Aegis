"""Dynamic spend caps and velocity limits, enforced in real time.

Atomic check-and-reserve counters, per scope:
  - per-transaction ceiling (from policy caps)
  - per-agent rolling daily total
  - per-agent per-MCC rolling daily ceiling
  - per-fleet rolling daily total
  - rolling velocity window

Three things changed here after the loophole audit:

1. **Every figure is USD.** Callers pass an FX-normalized amount, so 5,000 KWD
   can no longer slide past a $5,000 ceiling.
2. **Per-MCC ceilings are enforced, not merely counted.** `_mcc_daily` used to be
   incremented and displayed and compared to nothing, while the README sold
   per-MCC caps as a pillar.
3. **Attempts and allows are counted separately.** The velocity window used to be
   appended to only on reserve, so a denied request cost nothing and an attacker
   could run unlimited free reconnaissance while the rate control read zero.
   Velocity is now enforced against *attempts*.

Counters are held in memory for the hot path and written through to SQLite, so a
restart no longer resets every daily cap to zero while the audit log still shows
the spend. In production this is the swap point for Redis atomic counters.
"""
from __future__ import annotations

import time
from collections import defaultdict, deque

from models import Caps, CheckResult, Velocity, normalize_account


# The spend_ledger "day" that holds paid references, which never roll over.
_REFERENCES = "references"


def _day_key(now: float) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(now))


def _period(per: str, now: float) -> str:
    """The spend_ledger "day" a payee's total is kept under. A day, a month and
    forever are three totals of the same payments."""
    return ("ever" if per == "ever" else
            time.strftime("%Y-%m", time.localtime(now)) if per == "month" else _day_key(now))


class SpendTracker:
    def __init__(self, fleet_daily_cap: float, store=None):
        self.fleet_daily_cap = fleet_daily_cap
        self.store = store
        self._day = _day_key(time.time())
        self._agent_daily: dict[str, float] = defaultdict(float)
        self._mcc_daily: dict[str, float] = defaultdict(float)
        self._agent_mcc_daily: dict[tuple[str, str], float] = defaultdict(float)
        # (period, agent, payee) -> total. Old periods are dropped on rollover.
        self._payee: dict[tuple[str, str, str], float] = defaultdict(float)
        # Invoice and order numbers already paid. Kept for good, not per day: a
        # bill paid in March is still paid in April.
        self._references: set[str] = set()
        self._fleet_daily: float = 0.0
        self._attempts: dict[str, deque[float]] = defaultdict(deque)
        self._allows: dict[str, deque[float]] = defaultdict(deque)
        if store is not None:
            self._load_day(self._day)
            self._load_payees(time.time())
            self._references = {key for kind, key, amount in store.load_spend(_REFERENCES)
                                if kind == "reference" and amount > 0}

    # -- durability --------------------------------------------------------
    def _load_day(self, day: str) -> None:
        self._agent_daily.clear()
        self._mcc_daily.clear()
        self._agent_mcc_daily.clear()
        self._fleet_daily = 0.0
        for scope_type, scope_key, amount in self.store.load_spend(day):
            if scope_type == "agent":
                self._agent_daily[scope_key] = amount
            elif scope_type == "mcc":
                self._mcc_daily[scope_key] = amount
            elif scope_type == "agent_mcc":
                agent_id, _, mcc = scope_key.partition("|")
                self._agent_mcc_daily[(agent_id, mcc)] = amount
            elif scope_type == "fleet":
                self._fleet_daily = amount

    def _load_payees(self, now: float) -> None:
        keep = {_period(per, now) for per in ("day", "month", "ever")}
        if self.store is None:
            for key in [k for k in self._payee if k[0] not in keep]:
                del self._payee[key]
            return
        self._payee.clear()
        for period in keep:
            for scope_type, scope_key, amount in self.store.load_spend(period):
                if scope_type == "agent_payee":
                    agent_id, _, payee = scope_key.partition("|")
                    self._payee[(period, agent_id, payee)] = amount

    def rehydrate_velocity(self, events: list[tuple[str, float, bool]], now: float) -> None:
        """Rebuild the velocity windows from recorded history at startup, so a
        restart is not a free velocity reset. `events` is (agent_id, ts, allowed)."""
        for agent_id, ts, allowed in events:
            self._attempts[agent_id].append(ts)
            if allowed:
                self._allows[agent_id].append(ts)
        for agent_id in list(self._attempts):
            self._attempts[agent_id] = deque(sorted(self._attempts[agent_id]))
            self._allows[agent_id] = deque(sorted(self._allows[agent_id]))

    # -- day rollover ------------------------------------------------------
    def _roll(self, now: float) -> None:
        d = _day_key(now)
        if d != self._day:
            self._day = d
            self._load_payees(now)
            if self.store is not None:
                self._load_day(d)
            else:
                self._agent_daily.clear()
                self._mcc_daily.clear()
                self._agent_mcc_daily.clear()
                self._fleet_daily = 0.0

    @staticmethod
    def _window_count(win: "deque[float]", per_seconds: int, now: float) -> int:
        cutoff = now - per_seconds
        while win and win[0] < cutoff:
            win.popleft()
        return len(win)

    def _attempt_count(self, agent_id: str, per_seconds: int, now: float) -> int:
        return self._window_count(self._attempts[agent_id], per_seconds, now)

    def _allow_count(self, agent_id: str, per_seconds: int, now: float) -> int:
        return self._window_count(self._allows[agent_id], per_seconds, now)

    # -- checks (read-only) ------------------------------------------------
    def check(self, agent_id: str, amount_usd: float, mcc: str | None,
              caps: Caps, velocity: Velocity | None, now: float, unit: str = "USD"
              ) -> tuple[bool, str, list[CheckResult]]:
        self._roll(now)
        checks: list[CheckResult] = []

        if caps.per_txn is not None:
            ok = amount_usd <= caps.per_txn
            checks.append(CheckResult(name="cap_per_txn", passed=ok,
                detail=f"{amount_usd:,.2f} {unit} <= per-txn {caps.per_txn:,.2f}" if ok
                else f"{amount_usd:,.2f} {unit} exceeds per-txn cap {caps.per_txn:,.2f}"))
            if not ok:
                return False, f"Per-transaction cap exceeded ({amount_usd:,.2f} > {caps.per_txn:,.2f})", checks

        if caps.daily is not None:
            projected = self._agent_daily[agent_id] + amount_usd
            ok = projected <= caps.daily
            checks.append(CheckResult(name="cap_agent_daily", passed=ok,
                detail=f"day total {projected:,.2f} <= {caps.daily:,.2f}" if ok
                else f"day total would reach {projected:,.2f}, cap {caps.daily:,.2f}"))
            if not ok:
                return False, f"Agent daily cap exceeded ({projected:,.2f} > {caps.daily:,.2f})", checks

        # Per-MCC daily ceiling. A cap of 0 for a category is a hard block on it.
        if mcc and caps.per_mcc:
            ceiling = caps.per_mcc.get(mcc)
            if ceiling is not None:
                projected = self._agent_mcc_daily[(agent_id, mcc)] + amount_usd
                ok = projected <= ceiling
                checks.append(CheckResult(name="cap_mcc_daily", passed=ok,
                    detail=f"mcc '{mcc}' day total {projected:,.2f} <= {ceiling:,.2f}" if ok
                    else f"mcc '{mcc}' day total would reach {projected:,.2f}, cap {ceiling:,.2f}"))
                if not ok:
                    return False, (f"Per-MCC daily cap exceeded for '{mcc}' "
                                   f"({projected:,.2f} > {ceiling:,.2f})"), checks

        projected_fleet = self._fleet_daily + amount_usd
        ok = projected_fleet <= self.fleet_daily_cap
        checks.append(CheckResult(name="cap_fleet_daily", passed=ok,
            detail=f"fleet total {projected_fleet:,.2f} <= {self.fleet_daily_cap:,.2f}" if ok
            else f"fleet total would reach {projected_fleet:,.2f}, cap {self.fleet_daily_cap:,.2f}"))
        if not ok:
            return False, f"Fleet-wide daily cap exceeded ({projected_fleet:,.2f} > {self.fleet_daily_cap:,.2f})", checks

        if velocity is not None:
            count = self._attempt_count(agent_id, velocity.per_seconds, now)
            ok = count < velocity.max_count
            checks.append(CheckResult(name="velocity", passed=ok,
                detail=f"{count}/{velocity.max_count} attempts in {velocity.per_seconds}s" if ok
                else f"velocity limit hit ({count} >= {velocity.max_count} attempts in {velocity.per_seconds}s)"))
            if not ok:
                return False, f"Velocity limit exceeded ({count} >= {velocity.max_count} attempts per {velocity.per_seconds}s)", checks

        return True, "Within all spend caps", checks

    # -- per payee ---------------------------------------------------------
    @staticmethod
    def _reference_key(agent_id: str, payee: str | None, reference: str) -> str:
        return f"{agent_id}|{payee or ''}|{normalize_account(reference)}"

    def payee_spent(self, agent_id: str, payee: str | None, now: float,
                    per: str = "day") -> float:
        self._roll(now)
        return self._payee.get((_period(per, now), agent_id, payee or ""), 0.0)

    def is_paid(self, agent_id: str, payee: str | None, reference: str) -> bool:
        return self._reference_key(agent_id, payee, reference) in self._references

    def check_payee(self, agent_id: str, payee: str | None, amount_usd: float,
                    limit: float | None, reference: str, unique_reference: bool,
                    now: float, unit: str = "USD", per: str = "day"
                    ) -> tuple[bool, str, list[CheckResult]]:
        """What one payee may receive in a day, a month or ever, and one payment per
        invoice."""
        checks: list[CheckResult] = []
        if amount_usd <= 0:
            # A zero payment would use up the invoice number and pay nothing.
            detail = "no amount to pay"
            return False, "No amount to pay", [CheckResult(name="amount", passed=False, detail=detail)]
        if unique_reference:
            has_ref = bool(normalize_account(reference))
            paid = has_ref and self._reference_key(agent_id, payee, reference) in self._references
            detail = ("no invoice or order number given" if not has_ref
                      else f"'{reference}' was already paid to '{payee}'" if paid
                      else f"'{reference}' has not been paid before")
            checks.append(CheckResult(name="duplicate_reference",
                                      passed=has_ref and not paid, detail=detail))
            if not has_ref or paid:
                return False, detail[0].upper() + detail[1:], checks
        if limit is not None:
            projected = round(self.payee_spent(agent_id, payee, now, per) + amount_usd, 2)
            ok = projected <= limit
            when = {"day": "today", "month": "this month", "ever": "in all"}[per]
            checks.append(CheckResult(name="payee_limit", passed=ok, detail=(
                f"'{payee}' total {when} {projected:,.2f} {unit} <= {limit:,.2f}" if ok
                else f"'{payee}' would receive {projected:,.2f} {unit} {when}, limit {limit:,.2f}")))
            if not ok:
                return False, f"Payee limit exceeded for '{payee}' ({projected:,.2f} > {limit:,.2f})", checks
        return True, "Within payee limits", checks

    # -- commit ------------------------------------------------------------
    def record_attempt(self, agent_id: str, now: float) -> None:
        """Every decision costs velocity budget, allowed or not. Denied probes are
        no longer free reconnaissance."""
        self._attempts[agent_id].append(now)

    def reserve(self, agent_id: str, amount_usd: float, mcc: str | None, now: float,
                payee: str | None = None, reference: str = "") -> None:
        self._roll(now)
        self._agent_daily[agent_id] += amount_usd
        self._fleet_daily += amount_usd
        entries = [("agent", agent_id, amount_usd), ("fleet", "fleet", amount_usd)]
        if mcc:
            self._mcc_daily[mcc] += amount_usd
            self._agent_mcc_daily[(agent_id, mcc)] += amount_usd
            entries.append(("mcc", mcc, amount_usd))
            entries.append(("agent_mcc", f"{agent_id}|{mcc}", amount_usd))
        self._add_payee(agent_id, payee, amount_usd, now)
        self._allows[agent_id].append(now)
        if self.store is not None:
            self.store.add_spend(self._day, entries)
        self._mark_reference(agent_id, payee, reference, 1.0)

    def _add_payee(self, agent_id: str, payee: str | None, amount: float, at: float,
                   periods: tuple = ("day", "month", "ever")) -> None:
        if not payee or not amount:
            return
        for per in periods:
            period = _period(per, at)
            self._payee[(period, agent_id, payee)] += amount
            if self.store is not None:
                self.store.add_spend(period, [("agent_payee", f"{agent_id}|{payee}", amount)])

    def record_past(self, agent_id: str, payee: str, reference: str, amount: float,
                    now: float) -> None:
        """A payment made earlier this month, before Aegis was watching: it counts for
        this payee and its invoice is spent, but it is no part of today."""
        self._add_payee(agent_id, payee, amount, now, ("month", "ever"))
        self._mark_reference(agent_id, payee, reference, 1.0)

    def _mark_reference(self, agent_id: str, payee: str | None, reference: str,
                        change: float) -> None:
        if not normalize_account(reference):
            return
        key = self._reference_key(agent_id, payee, reference)
        (self._references.add if change > 0 else self._references.discard)(key)
        if self.store is not None:
            self.store.add_spend(_REFERENCES, [("reference", key, change)])

    def release(self, agent_id: str, amount_usd: float, mcc: str | None, now: float,
                payee: str | None = None, reference: str = "",
                at: float | None = None) -> None:
        """Undo `reserve` for a payment that definitely didn't happen. Never call it
        when the answer is unknown: money that may have moved stays counted, and
        its invoice stays spent. `at` is when it was reserved, if not today."""
        self._roll(now)
        at = at or now
        self._add_payee(agent_id, payee, -amount_usd, at)
        self._mark_reference(agent_id, payee, reference, -1.0)
        if _day_key(at) != self._day:
            return                               # that day's budgets are already gone
        self._agent_daily[agent_id] -= amount_usd
        self._fleet_daily -= amount_usd
        entries = [("agent", agent_id, -amount_usd), ("fleet", "fleet", -amount_usd)]
        if mcc:
            self._mcc_daily[mcc] -= amount_usd
            self._agent_mcc_daily[(agent_id, mcc)] -= amount_usd
            entries += [("mcc", mcc, -amount_usd), ("agent_mcc", f"{agent_id}|{mcc}", -amount_usd)]
        if self.store is not None:
            self.store.add_spend(self._day, entries)

    def set_fleet_cap(self, cap: float) -> None:
        self.fleet_daily_cap = cap

    # -- snapshots for dashboard gauges ------------------------------------
    def agent_spent(self, agent_id: str) -> float:
        return self._agent_daily.get(agent_id, 0.0)

    def agent_mcc_spent(self, agent_id: str) -> dict[str, float]:
        return {mcc: v for (aid, mcc), v in self._agent_mcc_daily.items() if aid == agent_id}

    def snapshot(self, agent_id: str, velocity: Velocity | None = None,
                 now: float | None = None) -> dict:
        now = now or time.time()
        per_s = velocity.per_seconds if velocity else 60
        return {
            "agent_daily": self._agent_daily.get(agent_id, 0.0),
            "fleet_daily": self._fleet_daily,
            "velocity_count": self._attempt_count(agent_id, per_s, now) if velocity else 0,
            "allow_count": self._allow_count(agent_id, per_s, now) if velocity else 0,
        }

    def fleet_snapshot(self) -> dict:
        return {
            "fleet_daily": self._fleet_daily,
            "fleet_cap": self.fleet_daily_cap,
            "by_mcc": dict(self._mcc_daily),
            "by_agent": dict(self._agent_daily),
            "day": self._day,
        }

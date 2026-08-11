"""Revocation and emergency stop — the kill switch.

Two independent controls, both checked FIRST in the enforcement pipeline
(fail-closed):
  - global emergency stop: halts the entire fleet instantly
  - per-agent revocation: disables one agent

State is a single boolean / set read on every request, so a flip takes effect
on the very next action. The dashboard flips it and we measure the halt latency.
"""
from __future__ import annotations

import time
from typing import Optional


class ControlPlane:
    def __init__(self) -> None:
        self._halted: bool = False
        self._halted_at: Optional[float] = None
        self._halt_reason: str = ""
        self._revoked: set[str] = set()

    # -- emergency stop ----------------------------------------------------
    def emergency_stop(self, reason: str = "operator emergency stop") -> float:
        self._halted = True
        self._halted_at = time.time()
        self._halt_reason = reason
        return self._halted_at

    def resume(self) -> None:
        self._halted = False
        self._halted_at = None
        self._halt_reason = ""

    def is_halted(self) -> bool:
        return self._halted

    # -- per-agent revocation ---------------------------------------------
    def revoke(self, agent_id: str) -> None:
        self._revoked.add(agent_id)

    def restore(self, agent_id: str) -> None:
        self._revoked.discard(agent_id)

    def is_revoked(self, agent_id: str) -> bool:
        return agent_id in self._revoked

    # -- status for dashboard ---------------------------------------------
    def status(self) -> dict:
        return {
            "halted": self._halted,
            "halted_at": self._halted_at,
            "halt_reason": self._halt_reason,
            "revoked": sorted(self._revoked),
        }

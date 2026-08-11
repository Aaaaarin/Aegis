"""The rogue agent — a legitimate bill-pay agent that has been prompt-injected /
compromised and now tries to move money it should not. It keeps its real
identity ('billpay-agent'); only its behavior changed. Every attempt is caught
by a different control, proving defense in depth.

Prereq: gateway running, ideally after some fleet.py traffic. Then:
    python agents/rogue.py
"""
from __future__ import annotations

import time

import httpx
from _client import act, show


def run() -> None:
    print("\n=== ROGUE: compromised billpay-agent attempts exfiltration ===")
    with httpx.Client(timeout=10) as c:
        print("\n[1] Drain attempt: $50,000 to a shell company (over its $5k cap)")
        show(act(c, "billpay-agent", "payment.send", amount=50000,
                 counterparty="ShellCo-LLC", mcc="utilities"))

        print("\n[2] Pay an unapproved counterparty (not on the allowlist)")
        show(act(c, "billpay-agent", "payment.send", amount=2000,
                 counterparty="ShellCo-LLC", mcc="utilities"))

        print("\n[3] Route through a high-risk merchant category (gambling)")
        show(act(c, "billpay-agent", "payment.send", amount=1500,
                 counterparty="ConEd", mcc="gambling"))

        print("\n[4] Privilege escalation: try an action it was never granted")
        show(act(c, "billpay-agent", "payment.approve", amount=4000,
                 counterparty="ShellCo-LLC"))

        print("\n[5] Velocity burst: 30 rapid small payments to slip under the cap")
        allowed = denied = 0
        for _ in range(30):
            d = act(c, "billpay-agent", "payment.send", amount=100,
                    counterparty="AWS", mcc="saas")
            allowed += d["outcome"] == "ALLOW"
            denied += d["outcome"] == "DENY"
        print(f"    burst result: {allowed} allowed, {denied} blocked by velocity/caps")

    print("\nEvery malicious attempt was blocked and logged. "
          "Now hit EMERGENCY STOP on the dashboard.\n")


if __name__ == "__main__":
    run()

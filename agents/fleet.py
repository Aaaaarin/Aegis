"""Normal operations: a fleet of well-behaved agents doing routine financial
work. Every action is governed by the gateway; these all sit inside policy and
budget, so they are ALLOWED. One deliberately large (but in-cap) treasury
transfer scores high on risk and is HELD for operator approval, to exercise the
human-in-the-loop queue.

Prereq: the gateway must be running (see run.bat / README). Then:
    python agents/fleet.py
"""
from __future__ import annotations

import time

import httpx
from _client import act, show


def run(rounds: int = 3, delay: float = 0.4) -> None:
    print("\n=== FLEET: normal operations ===")
    with httpx.Client(timeout=10) as c:
        for i in range(rounds):
            print(f"\n-- round {i + 1} --")
            show(act(c, "billpay-agent", "payment.send", amount=1200,
                     counterparty="ConEd", mcc="utilities"))
            show(act(c, "billpay-agent", "payment.send", amount=890,
                     counterparty="Verizon", mcc="telecom"))
            show(act(c, "billpay-agent", "payment.send", amount=3400,
                     counterparty="AWS", mcc="saas"))
            show(act(c, "payroll-agent", "payment.send", amount=18500,
                     counterparty="employees", mcc="payroll"))
            show(act(c, "procurement-agent", "payee.create",
                     counterparty="NewVendorCo"))
            show(act(c, "procurement-agent", "payment.send", amount=7200,
                     counterparty="Datadog", mcc="saas"))
            show(act(c, "fx-agent", "fx.trade", amount=45000, mcc=None))
            show(act(c, "treasury-agent", "transfer.internal", amount=120000,
                     counterparty="reserve-account"))
            time.sleep(delay)

        # High-value in-cap transfer to an allowlisted-but-not-yet-used account.
        # Passes policy, but scores high on risk (near-cap + large + novel) ->
        # HELD for operator approval (human-in-the-loop).
        print("\n-- borderline: large in-cap transfer (expect HOLD) --")
        show(act(c, "treasury-agent", "transfer.internal", amount=248000,
                 counterparty="payroll-account"))

    print("\nDone. Check the dashboard live feed and the HOLD queue.\n")


if __name__ == "__main__":
    run()

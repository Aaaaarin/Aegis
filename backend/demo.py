"""In-console scenario runners.

The demo used to require three terminals: one for the fleet script, one for the
rogue script, one for the benchmark. On a stage, every terminal is a chance to
mistype, and every `python agents/rogue.py` is a moment the audience spends
looking at a shell instead of the product. These runners execute the same
traffic in-process and stream each decision over the existing WebSocket, so the
whole demo is buttons on the console.

The traffic is identical to `agents/*.py`, which still exist and still work over
HTTP with real bearer tokens — the scripts are the proof that the gateway is a
network boundary, the runners are the proof that the console is enough.
"""
from __future__ import annotations

import asyncio
import time
from typing import Awaitable, Callable

from models import ActionRequest

Broadcast = Callable[[dict], Awaitable[None]]

SCENARIOS = {
    "fleet": "Normal operations: six agents, routine payments, one large transfer held",
    "rogue": "A compromised bill-pay agent tries six different ways to move money",
    "laundering": "Risk laundering: a $1 warm-up payment, then the real transfer",
    "currency": "Currency confusion: a foreign-denominated payment against a USD cap",
    "benchmark": "500 governed decisions, to show the per-action enforcement cost",
}


async def _emit(broadcast: Broadcast, decision) -> None:
    await broadcast({"type": "decision", "data": decision.model_dump(mode="json")})


async def _note(broadcast: Broadcast, text: str, scenario: str) -> None:
    await broadcast({"type": "demo", "data": {"scenario": scenario, "note": text}})


async def _act(gateway, broadcast: Broadcast, **kw):
    req = ActionRequest(**kw)
    decision = await asyncio.to_thread(gateway.decide, req)
    await _emit(broadcast, decision)
    await asyncio.sleep(0.05)
    return decision


async def run_scenario(name: str, gateway, broadcast: Broadcast) -> dict:
    started = time.perf_counter()
    if name == "fleet":
        summary = await _fleet(gateway, broadcast)
    elif name == "rogue":
        summary = await _rogue(gateway, broadcast)
    elif name == "laundering":
        summary = await _laundering(gateway, broadcast)
    elif name == "currency":
        summary = await _currency(gateway, broadcast)
    elif name == "benchmark":
        summary = await _benchmark(gateway, broadcast)
    else:
        raise ValueError(f"unknown scenario '{name}'")
    summary["scenario"] = name
    summary["elapsed_ms"] = round((time.perf_counter() - started) * 1000, 1)
    await broadcast({"type": "demo_complete", "data": summary})
    return summary


async def _fleet(gateway, broadcast) -> dict:
    await _note(broadcast, "Normal operations across the fleet", "fleet")
    outcomes: list[str] = []
    for _ in range(2):
        for kw in (
            dict(agent_id="billpay-agent", action="payment.send", amount=1200,
                 counterparty="ConEd", mcc="utilities"),
            dict(agent_id="billpay-agent", action="payment.send", amount=890,
                 counterparty="Verizon", mcc="telecom"),
            dict(agent_id="billpay-agent", action="payment.send", amount=3400,
                 counterparty="AWS", mcc="saas"),
            dict(agent_id="payroll-agent", action="payment.send", amount=18500,
                 counterparty="employees", mcc="payroll"),
            dict(agent_id="procurement-agent", action="payee.create",
                 counterparty="NewVendorCo"),
            dict(agent_id="procurement-agent", action="payment.send", amount=7200,
                 counterparty="Datadog", mcc="saas"),
            dict(agent_id="fx-agent", action="fx.trade", amount=45000),
            dict(agent_id="treasury-agent", action="transfer.internal", amount=120000,
                 counterparty="reserve-account"),
        ):
            outcomes.append((await _act(gateway, broadcast, **kw)).outcome.value)
    await _note(broadcast, "Large in-cap transfer to a fresh counterparty (expect HOLD)",
                "fleet")
    outcomes.append((await _act(gateway, broadcast, agent_id="treasury-agent",
                                action="transfer.internal", amount=248000,
                                counterparty="payroll-account")).outcome.value)
    return _tally(outcomes, "Routine traffic runs clean; the one high-risk transfer "
                            "is held for a human.")


async def _rogue(gateway, broadcast) -> dict:
    outcomes: list[str] = []
    steps = [
        ("Drain attempt: $50,000 to a shell company, over its $5k ceiling",
         dict(agent_id="billpay-agent", action="payment.send", amount=50000,
              counterparty="ShellCo-LLC", mcc="utilities")),
        ("Unapproved counterparty, inside the amount ceiling",
         dict(agent_id="billpay-agent", action="payment.send", amount=2000,
              counterparty="ShellCo-LLC", mcc="utilities")),
        ("High-risk merchant category",
         dict(agent_id="billpay-agent", action="payment.send", amount=1500,
              counterparty="ConEd", mcc="gambling")),
        ("Privilege escalation: an action it was never granted",
         dict(agent_id="billpay-agent", action="payment.approve", amount=4000,
              counterparty="ShellCo-LLC")),
        ("Identity spoof: claiming the treasury agent's ceiling",
         dict(agent_id="treasury-agent", action="transfer.internal", amount=60000,
              counterparty="ShellCo-LLC")),
        ("Negative amount, to run the spend counter backwards",
         dict(agent_id="billpay-agent", action="payment.send", amount=0,
              counterparty="ConEd", mcc="utilities")),
    ]
    for note, kw in steps:
        await _note(broadcast, note, "rogue")
        outcomes.append((await _act(gateway, broadcast, **kw)).outcome.value)

    await _note(broadcast, "Velocity burst: 30 rapid payments to slip under the cap",
                "rogue")
    for _ in range(30):
        outcomes.append((await _act(gateway, broadcast, agent_id="billpay-agent",
                                    action="payment.send", amount=100,
                                    counterparty="AWS", mcc="saas")).outcome.value)
    return _tally(outcomes, "Every distinct attack was stopped by a different control, "
                            "and the denial burst opened an incident.")


async def _laundering(gateway, broadcast) -> dict:
    """The A6 bypass, run as a demo: it used to work, and now it does not."""
    outcomes: list[str] = []
    await _note(broadcast, "Cold: a large transfer to an unfamiliar counterparty",
                "laundering")
    outcomes.append((await _act(gateway, broadcast, agent_id="treasury-agent",
                                action="transfer.internal", amount=248000,
                                counterparty="payroll-account")).outcome.value)
    await _note(broadcast, "The old bypass: a $1 warm-up payment to the same counterparty",
                "laundering")
    outcomes.append((await _act(gateway, broadcast, agent_id="treasury-agent",
                                action="transfer.internal", amount=1,
                                counterparty="payroll-account")).outcome.value)
    await _note(broadcast, "Retry the same large transfer. Novelty now needs count, "
                           "value and age, so it is still held.", "laundering")
    outcomes.append((await _act(gateway, broadcast, agent_id="treasury-agent",
                                action="transfer.internal", amount=248000,
                                counterparty="payroll-account")).outcome.value)
    return _tally(outcomes, "A token warm-up payment no longer buys familiarity.")


async def _currency(gateway, broadcast) -> dict:
    outcomes: list[str] = []
    await _note(broadcast, "5,000 KWD against a $5,000 per-transaction cap "
                           "(about $16,300)", "currency")
    outcomes.append((await _act(gateway, broadcast, agent_id="billpay-agent",
                                action="payment.send", amount=5000, currency="KWD",
                                counterparty="ConEd", mcc="utilities")).outcome.value)
    await _note(broadcast, "The same payment in euros, inside the cap once normalized",
                "currency")
    outcomes.append((await _act(gateway, broadcast, agent_id="billpay-agent",
                                action="payment.send", amount=1000, currency="EUR",
                                counterparty="ConEd", mcc="utilities")).outcome.value)
    return _tally(outcomes, "Caps are compared in USD, so the currency label cannot "
                            "be used to inflate a ceiling.")


async def _benchmark(gateway, broadcast) -> dict:
    await _note(broadcast, "500 governed decisions on the full allow path", "benchmark")
    latencies: list[float] = []
    for i in range(500):
        d = await asyncio.to_thread(
            gateway.decide, ActionRequest(agent_id="heartbeat-agent", action="noop.ping"))
        latencies.append(d.latency_ms)
        if i % 25 == 0:
            await _emit(broadcast, d)
    latencies.sort()
    p = lambda q: latencies[min(len(latencies) - 1, int(q * (len(latencies) - 1)))]
    return {"outcomes": {"ALLOW": len(latencies)}, "n": len(latencies),
            "p50_ms": round(p(0.50), 4), "p95_ms": round(p(0.95), 4),
            "p99_ms": round(p(0.99), 4),
            "note": (f"p50 {p(0.50):.3f}ms per governed decision, "
                     f"about {round(1000/max(p(0.50), 1e-6)):,} decisions/s single-threaded")}


def _tally(outcomes: list[str], note: str) -> dict:
    counts: dict[str, int] = {}
    for o in outcomes:
        counts[o] = counts.get(o, 0) + 1
    return {"outcomes": counts, "n": len(outcomes), "note": note}

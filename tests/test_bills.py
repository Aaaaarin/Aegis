"""Bills a company expects, limits that outlast a day, and permission to pay with
your own code."""
import time

import pytest

from conftest import build_gateway
from ledger import Ledger
from models import (ActionRequest, AllowRule, Caps, Conditions, ExpectedBill, Outcome, Payee,
                    Policy)
from test_payee_controls import ScriptedRail, failed

DAY = 86_400
NOON = time.mktime((2027, 3, 10, 12, 0, 0, 0, 0, -1))


def gateway(db=":memory:", **cond):
    gw = build_gateway(db, hitl=False)
    gw.policies["bills"] = Policy(agent_id="bills", allow=[AllowRule(action="pay", conditions=Conditions(
        **{"payees": {"Acme": Payee(account="11112222", limit=1_000, per="month"),
                      "Order 7": Payee(account="4444", limit=500, per="ever")},
           "unique_reference": True, **cond}))], caps=Caps(per_txn=10_000, daily=50_000))
    gw.rail = ScriptedRail()
    gw.ledger = Ledger(gw.store, gw.rail)
    return gw


def pay(gw, amount=100, ref="A-1", payee="Acme", now=None, **kw):
    return gw.decide(ActionRequest(agent_id="bills", action="pay", amount=amount, counterparty=payee,
                                   metadata={"reference": ref}, **kw), now)


def expect(gw, ref, amount, payee="Acme"):
    gw.store.save_bill(ExpectedBill(agent_id="bills", payee=payee, reference=ref, amount=amount))


def test_an_invented_bill_from_a_real_vendor_waits_for_a_person():
    gw = gateway(match_bills=True)
    expect(gw, "A-1", 100)
    assert pay(gw, 100, "a1").outcome == Outcome.ALLOW            # the same number, typed another way
    for d in (pay(gw, 100, "FAKE-9"), pay(gw, 100, "A-1", payee="Order 7")):
        assert d.outcome == Outcome.HOLD and failed(d) == "bill_expected"
    assert len(gw.rail.seen) == 1


@pytest.mark.parametrize("amount", [99.99, 100.01, 1, 900])
def test_the_amount_has_to_be_the_one_expected(amount):
    gw = gateway(match_bills=True)
    expect(gw, "A-1", 100)
    d = pay(gw, amount)
    assert d.outcome == Outcome.HOLD and "expected for 100.00" in d.reason and not gw.rail.seen


def test_a_person_can_let_an_unexpected_bill_through_once():
    gw = gateway(match_bills=True)
    held = pay(gw, 100, "NEW-1")
    assert gw.approve_pending(held.seq).outcome == Outcome.ALLOW
    assert failed(pay(gw, 100, "NEW-1")) == "duplicate_reference"


def test_a_monthly_limit_is_not_reset_by_midnight_and_a_total_never_is(tmp_db):
    gw = gateway(tmp_db)
    assert pay(gw, 600, "a", now=NOON).outcome == Outcome.ALLOW
    assert pay(gw, 400, "o1", payee="Order 7", now=NOON).outcome == Outcome.ALLOW
    assert failed(pay(gw, 600, "b", now=NOON + DAY)) == "payee_limit"
    again = gateway(tmp_db)                                       # nor by a restart
    assert failed(pay(again, 600, "b", now=NOON + 2 * DAY)) == "payee_limit"
    assert pay(again, 600, "b", now=NOON + 30 * DAY).outcome == Outcome.ALLOW
    assert failed(pay(again, 200, "o2", payee="Order 7", now=NOON + 60 * DAY)) == "payee_limit"


def test_nothing_is_paid_for_nothing_so_an_invoice_number_cannot_be_burned():
    gw = gateway()
    assert failed(pay(gw, 0)) == "amount"
    assert pay(gw, 100).outcome == Outcome.ALLOW


def test_a_full_queue_refuses_instead_of_burying_the_person():
    gw = gateway(match_bills=True)
    gw.config.max_waiting, gw.config.deny_burst_threshold = 3, 99
    assert [pay(gw, 10, f"x{i}").outcome.value for i in range(5)] == ["HOLD"] * 3 + ["DENY"] * 2


# -- the caller's own code pays --------------------------------------------
def test_check_only_never_reaches_the_rail_but_uses_up_the_invoice_and_the_budget():
    gw = gateway()
    d = pay(gw, check_only=True)
    assert d.outcome == Outcome.ALLOW and d.settlement is None and not gw.rail.seen
    assert gw.store.ledger_entries() == [] and gw.spend.agent_spent("bills") == 100
    assert failed(pay(gw, check_only=True)) == "duplicate_reference"
    assert failed(pay(gw)) == "duplicate_reference"               # nor by asking the other way


def test_only_a_person_can_free_a_payment_that_failed():
    gw = gateway()
    d = pay(gw, check_only=True)
    assert not gw.report_permission(d.seq, "someone-else", True)
    assert gw.report_permission(d.seq, "bills", False, "card\x00 declined")
    assert not gw.report_permission(d.seq, "bills", True)         # one answer each
    assert failed(pay(gw, check_only=True)) == "duplicate_reference"
    assert [p.note for p in gw.store.unsettled_permissions(0)] == ["card declined"]
    assert gw.settle_permission(d.seq, False, "Asha").status == "freed"
    assert gw.settle_permission(d.seq, False, "Asha") is None
    assert gw.spend.agent_spent("bills") == 0 and gw.spend.payee_spent("bills", "Acme", time.time(), "month") == 0
    assert pay(gw, check_only=True).outcome == Outcome.ALLOW


def test_freeing_yesterdays_payment_leaves_todays_budget_alone():
    gw = gateway()
    d = pay(gw, 300, "old", now=time.time() - DAY, check_only=True)
    pay(gw, 100, "new")
    today = gw.spend.agent_spent("bills")
    gw.settle_permission(d.seq, False, "Asha")
    assert gw.spend.agent_spent("bills") == today
    assert gw.spend.payee_spent("bills", "Acme", time.time(), "ever") == 100


def test_an_approved_payment_is_started_once_and_not_while_stopped():
    gw = gateway(review_above=50)
    held = pay(gw, check_only=True)
    assert held.outcome == Outcome.HOLD and not gw.claim_permission(held.seq, "bills")
    gw.approve_pending(held.seq)
    assert not gw.rail.seen
    gw.control.emergency_stop()
    assert not gw.claim_permission(held.seq, "bills")
    gw.control.resume()
    assert not gw.claim_permission(held.seq, "other")
    assert [gw.claim_permission(held.seq, "bills") for _ in range(3)] == [True, False, False]
    assert gw.report_permission(held.seq, "bills", True, "txn_1")
    assert gw.audit.records(limit=1)[0].action == "payment.paid" and gw.audit.verify_chain()["ok"]


def test_asking_again_about_a_waiting_bill_does_not_pause_the_agent():
    gw = gateway(match_bills=True)
    gw.config.deny_burst_threshold = 3
    first = pay(gw, 100, "NEW-1")
    assert {failed(pay(gw, 100, "NEW-1")) for _ in range(6)} == {"already_waiting"}
    assert not gw.control.is_revoked("bills")
    assert gw.approve_pending(first.seq).outcome == Outcome.ALLOW

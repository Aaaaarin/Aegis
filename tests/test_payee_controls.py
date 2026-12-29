"""Verified payees, one payment per invoice, the split-proof review line, and what
happens when the payment rail says no or says nothing."""
import pytest

from conftest import build_gateway
from ledger import Ledger, RailAdapter
from models import (ActionRequest, AllowRule, Caps, Conditions, Outcome, Payee, Policy,
                    normalize_account)
from fx import FXTable


class ScriptedRail(RailAdapter):
    name = "scripted"
    wants_details = True

    def __init__(self, *answers):
        super().__init__()
        self.answers, self.seen = list(answers), []

    def settle(self, **kw):
        self.seen.append(kw)
        return self.answers.pop(0) if self.answers else {"ok": True, "payment_id": f"p{len(self.seen)}"}


def gateway(rail=None, db=":memory:", **cond):
    gw = build_gateway(db, hitl=False)
    policy = Policy(agent_id="bills", allow=[AllowRule(action="pay", conditions=Conditions(
        **{"payees": {"Acme": Payee(account="1111 2222 3333"), "Bolt": Payee(account="4444", limit=500)},
           "unique_reference": True, **cond}))], caps=Caps(per_txn=10_000, daily=50_000))
    gw.policies["bills"] = policy
    rail = rail or ScriptedRail()
    gw.ledger = Ledger(gw.store, rail)
    return gw, rail


def pay(gw, payee="Acme", amount=100, ref="INV-1", account=None, **kw):
    meta = {"reference": ref} if ref is not None else {}
    if account is not None:
        meta["destination"] = account
    return gw.decide(ActionRequest(agent_id="bills", action="pay", amount=amount,
                                   counterparty=payee, metadata=meta, **kw))


def failed(decision):
    return next(c.name for c in decision.checks if not c.passed)


def test_a_changed_account_is_refused_and_never_reaches_the_rail():
    gw, rail = gateway()
    d = pay(gw, account="9999 8888 7777")
    assert d.outcome == Outcome.DENY and failed(d) == "payee_account"
    assert rail.seen == [] and d.settlement is None


@pytest.mark.parametrize("account", ["111122223333", "1111-2222-3333", None, ""])
def test_the_account_on_file_is_the_one_paid(account):
    gw, rail = gateway()
    assert pay(gw, account=account).outcome == Outcome.ALLOW
    assert rail.seen[0]["account"] == "111122223333"


@pytest.mark.parametrize("payee", ["Acmе", "acme", "Acme ", "", None])      # first is Cyrillic
def test_lookalike_and_missing_payees_are_refused(payee):
    gw, rail = gateway()
    d = pay(gw, payee=payee)
    assert d.outcome == Outcome.DENY and failed(d) == "payee_known" and not rail.seen


def test_lookalike_digits_are_not_the_account_on_file():
    gw, _ = gateway()
    assert failed(pay(gw, account="１１１１２２２２３３３３")) == "payee_account"
    assert normalize_account("１23") == "23"


def test_an_invoice_is_paid_once_even_reformatted_or_after_a_restart(tmp_db):
    gw, _ = gateway(db=tmp_db)
    assert pay(gw).outcome == Outcome.ALLOW
    assert failed(pay(gw, ref="inv 1")) == "duplicate_reference"
    again, _ = gateway(db=tmp_db)
    assert failed(pay(again)) == "duplicate_reference"
    assert pay(again, payee="Bolt").outcome == Outcome.ALLOW       # another vendor's INV-1


@pytest.mark.parametrize("ref", [None, "", "--"])
def test_a_missing_reference_is_refused(ref):
    gw, _ = gateway()
    assert failed(pay(gw, ref=ref)) == "duplicate_reference"


def test_splitting_a_payment_does_not_dodge_the_review_line():
    gw, rail = gateway(review_above=1_000)
    outcomes = [pay(gw, amount=600, ref=f"S-{i}").outcome for i in range(5)]
    assert outcomes == [Outcome.ALLOW] + [Outcome.HOLD] * 4
    assert sum(s["amount_usd"] for s in rail.seen) == 600


def test_the_review_line_holds_even_with_the_handoff_layer_off():
    gw, rail = gateway(review_above=1_000)
    gw.config.intervention_enabled = False
    assert pay(gw, amount=2_000).outcome == Outcome.HOLD and not rail.seen


def test_asking_twice_does_not_queue_twice():
    gw, _ = gateway(review_above=1_000)
    first = pay(gw, amount=2_000)
    assert failed(pay(gw, amount=2_000)) == "already_waiting"
    assert len(gw.pending) == 1
    assert gw.approve_pending(first.seq).outcome == Outcome.ALLOW


def test_approval_cannot_pay_an_invoice_that_was_paid_meanwhile():
    gw, rail = gateway(review_above=1_000)
    held = pay(gw, amount=2_000, ref="A")
    gw.spend.reserve("bills", 0, None, held.timestamp, payee="Acme", reference="A")
    assert gw.approve_pending(held.seq).outcome == Outcome.DENY and not rail.seen


def test_payee_limit_counts_the_whole_day():
    gw, _ = gateway()
    assert pay(gw, payee="Bolt", amount=400, ref="a").outcome == Outcome.ALLOW
    assert failed(pay(gw, payee="Bolt", amount=200, ref="b")) == "payee_limit"


def test_a_refused_settlement_gives_back_the_budget_and_the_invoice():
    gw, _ = gateway(ScriptedRail({"ok": False, "status": "refused", "error": "closed account"}))
    d = pay(gw)
    assert d.outcome == Outcome.ALLOW and d.settlement["ok"] is False
    assert gw.spend.agent_spent("bills") == 0 and gw.store.ledger_entries() == []
    assert any(r.action == "payment.not_sent" for r in gw.audit.records())
    assert pay(gw).settlement["ok"] is True


def test_an_unanswered_settlement_stays_counted_and_cannot_be_retried_into_a_second_payment():
    gw, rail = gateway(ScriptedRail({"ok": False, "status": "unknown", "error": "timeout"}))
    pay(gw)
    assert gw.spend.agent_spent("bills") == 100
    assert failed(pay(gw)) == "duplicate_reference" and len(rail.seen) == 1


def test_books_can_be_kept_in_rupees():
    table = FXTable(base="INR")
    assert table.to_usd(500, "INR") == 500 and table.to_usd(1, "USD") == pytest.approx(83.33, abs=.01)
    gw, _ = gateway(max_amount=5_000)
    gw.fx = table
    d = pay(gw, amount=6_000, currency="INR")
    assert failed(d) == "max_amount" and "INR" in d.reason and "USD" not in d.reason

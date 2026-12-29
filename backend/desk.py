"""One company's Aegis: its agents, its rules, the gate, the queue and the log.

The public demo and the product a company runs are both this class. `Sandbox`
(sandbox.py) is a desk with invented vendors, a pretend bank and nothing kept.
`company_app.py` is a desk with sign-in, a database and the company's own rules.
What a visitor attacks on the page is what a customer gets.
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Callable, Iterable, Optional

from audit import AuditLog
from control import ControlPlane
from fx import FXTable
from gateway import Gateway
from incidents import IncidentEngine
from ledger import Ledger, RailAdapter
from models import (MAX_AMOUNT, ActionRequest, ActorType, CheckResult, DecisionResponse, EventType,
                    ExpectedBill, GovernanceConfig, Hold, IncidentStatus, Outcome, Payee,
                    Policy, normalize_account)
from packs import CURRENCY, Pack
from receipts import ReceiptSigner, check_log
from spend import SpendTracker
from store import Store

REPLAY_WINDOW = 60               # a lost reply may be asked for again this long
UNCONFIRMED_AFTER = 10 * 60      # how long the caller's code has to say it paid
PER = {"day": "a day", "month": "a month", "ever": "in all"}


class DeskError(Exception):
    """Something the person should read, in words they can act on."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def rupees(amount: float) -> str:
    """Indian grouping: 600000 is ₹6,00,000."""
    sign, amount = ("-", -amount) if amount < 0 else ("", amount)
    whole, paise = divmod(int(round(amount * 100)), 100)
    digits = str(whole)
    if len(digits) > 3:
        head, tail = digits[:-3], digits[-3:]
        groups = []
        while head:
            groups.insert(0, head[-2:])
            head = head[:-2]
        digits = ",".join(groups) + "," + tail
    return f"{sign}₹{digits}" + (f".{paise:02d}" if paise else "")


def account_label(account: str) -> str:
    if "@" in str(account or ""):
        return f"UPI ID {str(account).strip()[:40]}"
    acct = normalize_account(account)
    if not acct:
        return "no account"
    return ("card ending " if acct.startswith("CARD") else "account ending ") + acct[-4:]


def limit_label(payee: Payee) -> str:
    return f"{rupees(payee.limit)} {PER[payee.per]}" if payee.limit is not None else ""


def text(value, what: str, limit: int) -> str:
    out = " ".join(str(value if value is not None else "").split())
    if not out or len(out) > limit or not out.isprintable():
        raise DeskError(f"Add {what}, up to {limit} characters.")
    return out


def money(value, what: str = "The amount", low: float = 0.01, high: float = MAX_AMOUNT) -> float:
    try:
        if isinstance(value, bool):
            raise ValueError
        amount = round(float(str(value).replace(",", "").replace("₹", "").strip()), 2)
    except (TypeError, ValueError, OverflowError):
        raise DeskError(f"{what} has to be a number.") from None
    if not low <= amount <= high:                  # also false for nan
        raise DeskError(f"{what} has to be from {rupees(low)} to {rupees(high)}.")
    return amount


@dataclass(frozen=True)
class Seat:
    """One agent at the desk. `slot` is what the page calls it."""

    slot: str
    agent_id: str
    name: str
    pack: Pack


class Desk:
    max_payees = 2_000
    max_bills = 5_000

    def __init__(self, *, store: Store, seats: Iterable[Seat], config: GovernanceConfig,
                 rail: Optional[RailAdapter], signer: ReceiptSigner,
                 policies: dict[str, Policy], keep_receipts: bool = False):
        # Held by whoever calls in, around each operation: see the two apps.
        self.lock = threading.RLock()
        self.store, self.config, self.rail, self.signer = store, config, rail, signer
        self.seats: dict[str, Seat] = {s.slot: s for s in seats}
        self.policies = policies
        self.keep_receipts = keep_receipts
        self.receipts: list[dict] = store.receipts() if keep_receipts else []
        self._signed = {r["seq"] for r in self.receipts}
        # Told about each new thing that waits for a person. See notify.py.
        self.on_waiting: Callable[[dict], None] = lambda item: None
        self.control = ControlPlane(store)
        self.audit = AuditLog(store)
        self.spend = SpendTracker(config.fleet_daily_cap, store)
        self.gateway = Gateway(
            policies=policies, spend=self.spend, control=self.control, audit=self.audit,
            config=config, store=store, fx=FXTable(base=CURRENCY),
            ledger=Ledger(store, rail) if rail is not None else None,
            incidents=IncidentEngine(store, self.control, self.audit, config))
        self.spend.rehydrate_velocity(self.audit.recent_velocity_events(), time.time())

    # -- hooks a subclass can use ------------------------------------------
    def _room(self, needed: int = 1) -> None:
        """Raise when there is no room for `needed` more decisions."""

    # -- lookups -----------------------------------------------------------
    def seat_of(self, agent_id: str) -> Optional[Seat]:
        return next((s for s in self.seats.values() if s.agent_id == agent_id), None)

    def conditions(self, agent_id: str):
        policy = self.policies.get(agent_id)
        return policy.allow[0].conditions if policy and policy.allow else None

    @staticmethod
    def _who(by: str) -> str:
        return "You" if by == "you" else by

    # -- deciding ----------------------------------------------------------
    def submit(self, req: ActionRequest) -> dict:
        """One proposed action, through the whole gate."""
        self._room()
        if self.rail is None and not req.check_only:
            raise DeskError("No payment account is connected to this Aegis, so it can check "
                            "payments but not make them. Ask with check_only, or use "
                            "aegis.guard around your own payment code.", 409)
        d = self.gateway.decide(req)
        if d.replayed and d.check_only and d.outcome == Outcome.ALLOW:
            # The same question again. Right after the first answer it is a client
            # that lost the reply; any later, or once the payment has been reported,
            # a second yes would be a second payment.
            p = self.store.permission(d.seq)
            if p is None or p.status != "started" or time.time() - p.at > REPLAY_WINDOW:
                d = d.model_copy(update={"outcome": Outcome.DENY, "checks": [CheckResult(
                    name="already_given", passed=False,
                    detail=f"#{d.seq} was already allowed, status {p.status if p else 'unknown'}")]})
        return self._outcome(d, req.metadata)

    def _outcome(self, d: DecisionResponse, metadata: Optional[dict] = None) -> dict:
        record = self.audit.record(d.seq) if d.seq is not None else None
        receipt = None
        if record is not None:
            receipt = self.signer.sign(record.seq, record.hash)
            self._keep(receipt)
            self._sign_new()
        asked = str((metadata or {}).get("destination") or "")
        failed = next((c for c in d.checks if not c.passed), None)
        settlement = d.settlement or {}
        sent = bool(settlement.get("ok"))
        cond = self.conditions(d.agent_id)
        on_file = ((cond.payees or {}).get(d.counterparty or "") if cond else None)
        out = {
            "outcome": d.outcome.value, "seq": d.seq, "payee": d.counterparty or "",
            "action": d.action, "amount": d.amount, "currency": d.currency,
            "amount_text": rupees(d.amount_usd),
            "asked_account": account_label(asked) if asked else "",
            "stopped_by": failed.name if failed and d.outcome == Outcome.DENY else "",
            "message": self._explain(d, asked),
            # The score is only a rule here when it can stop something.
            "checks": [c.model_dump() for c in d.checks
                       if c.name != "risk_score" or self.config.hitl_enabled],
            "latency_ms": d.latency_ms, "receipt": receipt, "sent": sent,
            "replayed": d.replayed, "check_only": d.check_only,
            # Where the money may go, for the code that sends it after a yes.
            "account": on_file.account if d.outcome == Outcome.ALLOW and on_file else None,
            "payment": ({"id": settlement.get("payment_id"), "rail": settlement.get("rail"),
                         "mode": settlement.get("mode"), "status": settlement.get("status"),
                         "account": account_label(settlement.get("account", ""))}
                        if sent else None),
            "payment_error": (settlement.get("error") if settlement and not sent else None),
        }
        if d.outcome == Outcome.HOLD and not d.replayed and d.seq in self.gateway.pending:
            self.on_waiting(self._waiting_item(self.gateway.pending[d.seq]))
        return out

    def _keep(self, receipt: dict) -> None:
        if receipt["seq"] in self._signed:
            return
        self._signed.add(receipt["seq"])
        self.receipts.append(receipt)
        if self.keep_receipts:
            self.store.save_receipt(receipt)

    def _sign_new(self) -> None:
        """Receipts for the records a decision wrote beside itself (a payment, a
        ticket), so no record sits in the log without one."""
        for record in self.audit.records(limit=40):
            if record.seq in self._signed:
                continue
            self._keep(self.signer.sign(record.seq, record.hash))

    def _explain(self, d: DecisionResponse, asked: str) -> str:
        failed = next((c.name for c in d.checks if not c.passed), "")
        payee, amount = d.counterparty or "this payee", rupees(d.amount_usd)
        seat, cond = self.seat_of(d.agent_id), self.conditions(d.agent_id)
        noun = seat.pack.noun if seat else "payee"
        if d.outcome == Outcome.HOLD:
            return self._explain_hold(d, failed, payee, amount, cond)
        if d.outcome == Outcome.ALLOW:
            if d.settlement and not d.settlement.get("ok"):
                return ("Aegis allowed it, but the payment provider didn't accept it: "
                        f"{d.settlement.get('error')}.")
            passed = f"Known {noun}, their own account, inside the limits."
            return (f"{passed} Your code can pay {amount} now." if d.check_only
                    else f"{passed} Paid {amount}.")
        on_file = (cond.payees or {}).get(d.counterparty or "") if cond else None
        return {
            "payee_account": (f"The agent asked for {account_label(asked)}. {payee} is on file "
                              f"with {account_label(on_file.account) if on_file else 'another'}. "
                              "Only a person can change that."),
            "payee_known": (f"{payee} isn't on your list of people to pay." if d.counterparty
                            else "The agent didn't say who to pay."),
            "duplicate_reference": self._duplicate_text(d, noun),
            "amount": "There's no amount to pay.",
            "payee_limit": (f"{payee} can't receive more than {limit_label(on_file)}."
                            if on_file else ""),
            "max_amount": (f"One payment can't be more than "
                           f"{rupees(cond.max_amount or 0) if cond else ''}."),
            "cap_agent_daily": "This would pass what this agent may pay in a day.",
            "cap_fleet_daily": "This would pass what all agents together may pay in a day.",
            "velocity": "Too many attempts in a minute.",
            "already_waiting": "This one is already waiting for a person to answer.",
            "already_given": ("Your code already got a yes for this one. Check whether it was paid "
                              "before you ask again."),
            "queue_full": "Too many payments are already waiting for a person, so this one was refused.",
            "emergency_stop": "Everything is stopped. No agent can move money.",
            "revocation": (f"This agent is paused. Aegis pauses an agent after "
                           f"{self.config.deny_burst_threshold} refused attempts in a minute."),
            "grant": "This agent isn't allowed to do that at all.",
        }.get(failed) or d.reason

    def _explain_hold(self, d: DecisionResponse, failed: str, payee: str, amount: str, cond) -> str:
        if failed == "bill_expected":
            hold = self.gateway.pending.get(d.seq) or self.store.load_hold(d.seq)
            reference = str(hold.request.metadata.get("reference") or "") if hold else ""
            bill = self.store.bill(d.agent_id, d.counterparty or "", reference)
            if bill is not None:
                return (f"You're expecting {bill.reference} from {payee} for {rupees(bill.amount)}, "
                        f"not {amount}. A person decides.")
            parent = reference.split("/")[0]
            whole = self.store.bill(d.agent_id, d.counterparty or "", parent) if parent != reference else None
            if whole is not None:
                return (f"{payee} has one bill, {whole.reference} for {rupees(whole.amount)}. This is "
                        "a piece of it, so a person decides.")
            return (f"The account is right, but nobody on your side is expecting {reference} from "
                    f"{payee}. A person decides.")
        spent = self.spend.payee_spent(d.agent_id, d.counterparty, time.time())
        line = rupees(cond.review_above or 0) if cond else ""
        return (f"This would bring {payee} to {rupees(spent + d.amount_usd)} today. "
                f"Above {line}, a person decides.")

    @staticmethod
    def _duplicate_text(d: DecisionResponse, noun: str) -> str:
        detail = next((c.detail for c in d.checks if c.name == "duplicate_reference"), "")
        if "already paid" in detail:
            return f"That one was already paid to {d.counterparty}. It can be paid once."
        what = {"vendor": "invoice", "order": "order", "employee": "payslip"}.get(noun, "invoice")
        return f"There's no {what} number, so it can't be checked for a repeat."

    # -- the person --------------------------------------------------------
    def decide_hold(self, seq: int, approve: bool, by: str = "you") -> dict:
        hold = self.gateway.pending.get(seq)
        if hold is None:
            raise DeskError("That one has already been answered.", 409)
        self._room()
        act = self.gateway.approve_pending if approve else self.gateway.reject_pending
        decision = act(seq, operator=by)
        if decision is None:
            raise DeskError("That one has already been answered.", 409)
        out = self._outcome(decision, hold.request.metadata)
        if not approve:
            out["message"] = "You refused it. Nothing was sent."
        elif out["sent"]:
            out["message"] = f"You approved it. Every check ran again, then {out['amount_text']} was paid."
        elif out["outcome"] == "ALLOW" and out["check_only"]:
            out["message"] = ("You approved it. Every check ran again, and your own code can pay "
                              f"{out['amount_text']} now.")
        return {"decision": out, "state": self.state()}

    def refuse_all(self, by: str = "you") -> dict:
        for seq in sorted(self.gateway.pending):
            self._room()
            self._outcome(self.gateway.reject_pending(seq, operator=by))
        return self.state()

    def stop(self, on: bool, by: str = "you") -> dict:
        self._room()
        if on:
            self.control.emergency_stop(f"stopped by {by}", by=by)
        else:
            self.control.resume(by=by)
        self._note("fleet.stop" if on else "fleet.resume", "*",
                   f"{self._who(by)} stopped every agent" if on
                   else f"{self._who(by)} let the agents run again", by=by)
        return self.state()

    def pause_agent(self, slot: str, on: bool, by: str = "you") -> dict:
        seat = self._seat(slot)
        self._room()
        if on:
            self.control.revoke(seat.agent_id, by=by, reason=f"paused by {by}")
        else:
            self.control.restore(seat.agent_id, by=by)
            for inc in self.gateway.incidents.open_incidents():
                if inc.agent_id == seat.agent_id and inc.status != IncidentStatus.CLOSED:
                    self.gateway.incidents.close(inc.id, by=by)
            self.gateway.incidents.reset()
        self._note("agent.pause" if on else "agent.resume", seat.agent_id,
                   f"{self._who(by)} paused {seat.name}" if on
                   else f"{self._who(by)} let {seat.name} run again", by=by)
        return self.state()

    # -- payments the company's own code makes -----------------------------
    def claim(self, seq: int, agent_id: str) -> dict:
        ok = self.gateway.claim_permission(seq, agent_id)
        p = self.store.permission(seq) if ok else None
        cond = self.conditions(p.agent_id) if p else None
        on_file = (cond.payees or {}).get(p.payee or "") if cond else None
        return {"ok": ok, "account": on_file.account if on_file else None}

    def report(self, seq: int, agent_id: str, ok: bool, note: str = "") -> dict:
        self._room()
        if not self.gateway.report_permission(seq, agent_id, ok, note):
            raise DeskError("There's no payment waiting for that answer.", 409)
        self._sign_new()
        if not ok:
            self.on_waiting(self._unconfirmed_item(self.store.permission(seq)))
        return {"ok": True}

    def settle_unconfirmed(self, seq: int, paid: bool, by: str = "you") -> dict:
        self._room()
        if self.gateway.settle_permission(seq, paid, by) is None:
            raise DeskError("That one has already been answered.", 409)
        self._sign_new()
        return self.state()

    # -- the rules, which only a person can change -------------------------
    def _seat(self, slot: str) -> Seat:
        seat = self.seats.get(str(slot or ""))
        if seat is None:
            raise DeskError("Unknown agent.", 404)
        return seat

    def _change(self, seat: Seat, edit: Callable, what: str, by: str) -> dict:
        """One edit to an agent's rules: checked, versioned, and in the log."""
        self._room()
        policy = self.policies[seat.agent_id].model_copy(deep=True)
        edit(policy, policy.allow[0].conditions)
        policy = Policy.model_validate(policy.model_dump())
        policy.version, policy.updated_at, policy.updated_by = policy.version + 1, time.time(), by
        self.policies[seat.agent_id] = policy
        self.store.save_policy(policy)
        self._note("policy.change", seat.agent_id, what, EventType.POLICY, by=by)
        return self.state()

    def check_payee(self, seat: Seat, name, account, limit=None, per: Optional[str] = None,
                    replace: bool = False) -> tuple[str, Payee, Optional[Payee]]:
        """Everything that can be wrong with a new or changed payee, before any of it
        is saved: their name, the payee, and who had that name before."""
        name = text(name, f"the {seat.pack.noun}'s name", 60)
        raw = text(account, "their account number", 40)
        if len(normalize_account(raw)) < 4:
            raise DeskError("An account needs at least 4 letters or digits.")
        cap = None if limit in (None, "") else money(limit, "The limit", 0)
        per = per or seat.pack.limit_per
        if per not in PER:
            raise DeskError("A limit is for a day, a month or in all.")
        payees = self.conditions(seat.agent_id).payees or {}
        old = payees.get(name)
        twin = next((n for n in payees if n.casefold() == name.casefold() and n != name), None)
        if twin:
            raise DeskError(f"{twin} is already on the list. Use the same spelling to change it.")
        if old is None and len(payees) >= self.max_payees:
            raise DeskError("This list is full. Remove someone first.", 409)
        payee = Payee(account=raw, limit=cap, per=per)
        if old is not None and old.account != payee.account and not replace:
            raise DeskError(f"{name} is on file with {account_label(old.account)}. Changing a bank "
                            "account is how most invoice fraud works, so call them on a number you "
                            "already had before you confirm it.", 409)
        return name, payee, old

    def set_payee(self, slot: str, name, account, limit=None, per: Optional[str] = None,
                  replace: bool = False, by: str = "you") -> dict:
        seat = self._seat(slot)
        name, payee, old = self.check_payee(seat, name, account, limit, per, replace)

        def edit(_policy, cond):
            cond.payees = {**(cond.payees or {}), name: payee}
        moved = old is not None and old.account != payee.account
        what = (f"{self._who(by)} changed {name} from {account_label(old.account)} to "
                f"{account_label(payee.account)}" if moved
                else f"{self._who(by)} {'changed' if old else 'added'} {name}, "
                     f"{account_label(payee.account)}")
        return self._change(seat, edit, what, by)

    def add_payees(self, slot: str, rows: list, by: str = "you") -> None:
        """Many at once, from a list. One change to the rules, and all of it or none.
        It never moves somebody who is already on file to a new account."""
        seat, new = self._seat(slot), {}
        for i, row in enumerate(rows, 1):
            try:
                if len(row) < 2:
                    raise DeskError("It needs a name and an account.")
                name, payee, _ = self.check_payee(seat, *row[:3])
                if name.casefold() in {n.casefold() for n in new}:
                    raise DeskError(f"{name} is in the list twice.")
            except DeskError as exc:
                raise DeskError(f"Nothing was added. Line {i}: {exc}", exc.status) from None
            new[name] = payee
        if len({**(self.conditions(seat.agent_id).payees or {}), **new}) > self.max_payees:
            raise DeskError("This list is full. Remove someone first.", 409)

        def edit(_policy, cond):
            cond.payees = {**(cond.payees or {}), **new}
        names = ", ".join(f"{n} ({account_label(p.account)})" for n, p in new.items())
        self._change(seat, edit, f"{self._who(by)} added {len(new)} at once: {names}", by)

    def add_bills(self, slot: str, rows: list, by: str = "you") -> None:
        seat, new = self._seat(slot), []
        for i, row in enumerate(rows, 1):
            try:
                if len(row) < 3:
                    raise DeskError("It needs a name, a bill number and an amount.")
                new.append(self.check_bill(seat, *row[:3]))
            except DeskError as exc:
                raise DeskError(f"Nothing was added. Line {i}: {exc}", exc.status) from None
        if len(self.store.bills(seat.agent_id)) + len(new) > self.max_bills:
            raise DeskError("This list is full. Remove a bill first.", 409)
        for bill in new:
            self._save_bill(seat, bill, by)

    def remove_payee(self, slot: str, name, by: str = "you") -> dict:
        seat = self._seat(slot)
        if name not in (self.conditions(seat.agent_id).payees or {}):
            raise DeskError("That name isn't on the list.", 404)

        def edit(_policy, cond):
            cond.payees = {n: p for n, p in cond.payees.items() if n != name}
        return self._change(seat, edit, f"{self._who(by)} removed {name}", by)

    def check_bill(self, seat: Seat, payee, reference, amount) -> ExpectedBill:
        payee = str(payee or "").strip()
        if payee not in (self.conditions(seat.agent_id).payees or {}):
            raise DeskError(f"{payee or 'That name'} isn't on the list yet. Add them first.")
        reference = text(reference, "the bill's number", 40)
        if not normalize_account(reference):
            raise DeskError("A bill's number needs a letter or a digit in it.")
        amount = money(amount)
        if self.spend.is_paid(seat.agent_id, payee, reference):
            raise DeskError(f"{reference} from {payee} has already been paid.", 409)
        if (self.store.bill(seat.agent_id, payee, reference) is None
                and len(self.store.bills(seat.agent_id)) >= self.max_bills):
            raise DeskError("This list is full. Remove a bill first.", 409)
        return ExpectedBill(agent_id=seat.agent_id, payee=payee, reference=reference, amount=amount)

    def set_bill(self, slot: str, payee, reference, amount, by: str = "you") -> dict:
        seat = self._seat(slot)
        self._save_bill(seat, self.check_bill(seat, payee, reference, amount), by)
        return self.state()

    def _save_bill(self, seat: Seat, bill: ExpectedBill, by: str) -> None:
        self._room()
        bill.added_by, bill.added_at = by, time.time()
        self.store.save_bill(bill)
        self._note("bill.expected", seat.agent_id, f"{self._who(by)} expects {bill.reference}, "
                   f"{rupees(bill.amount)}, from {bill.payee}", EventType.POLICY, by=by,
                   payee=bill.payee, amount=bill.amount)

    def remove_bill(self, slot: str, payee, reference, by: str = "you") -> dict:
        seat = self._seat(slot)
        bill = self.store.bill(seat.agent_id, str(payee or ""), str(reference or ""))
        if bill is None:
            raise DeskError("That bill isn't on the list.", 404)
        self._room()
        self.store.delete_bill(seat.agent_id, bill.payee, bill.reference)
        self._note("bill.removed", seat.agent_id, f"{self._who(by)} no longer expects "
                   f"{bill.reference} from {bill.payee}", EventType.POLICY, by=by)
        return self.state()

    def set_limits(self, slot: str, *, review=None, max_amount=None, daily=None,
                   by: str = "you") -> dict:
        seat = self._seat(slot)
        policy = self.policies[seat.agent_id]
        cond = policy.allow[0].conditions
        top = 100_000_000.0
        review = cond.review_above if review is None else money(review, "The amount", 0, top)
        biggest = cond.max_amount if max_amount is None else money(max_amount, "The amount", 1, top)
        daily = policy.caps.daily if daily is None else money(daily, "The amount", 1, top)
        if daily < biggest:
            raise DeskError("The most in a day can't be less than the most in one payment.")

        def edit(p, c):
            c.review_above, c.max_amount = review, biggest
            p.caps.per_txn, p.caps.daily = biggest, daily
        return self._change(seat, edit, f"{self._who(by)} set the limits: a person decides above "
                            f"{rupees(review)}, at most {rupees(biggest)} in one payment and "
                            f"{rupees(daily)} in a day", by)

    def _note(self, action: str, agent: str, reason: str, kind: EventType = EventType.CONTROL,
              by: str = "you", payee: Optional[str] = None, amount: float = 0.0) -> None:
        self.audit.append_event(actor_type=ActorType.OPERATOR, actor_id=by, event_type=kind,
                                agent_id=agent, action=action, reason=reason, currency=CURRENCY,
                                counterparty=payee, amount=amount)
        self._sign_new()

    # -- the log -----------------------------------------------------------
    def check_log(self) -> dict:
        chain = self.audit.verify_chain()
        stored = {r.seq: r.hash for r in self.store.load_audit()}
        broken = check_log(self.signer.public_key, self.receipts, stored)
        if broken is None:                  # a line nobody signed was never ours
            broken = next((seq for seq in sorted(stored) if seq not in self._signed), None)
        return {"chain_ok": chain["ok"], "receipts_ok": broken is None,
                "changed_seq": broken, "records": chain["count"], "rewritten": False}

    # -- what a page shows -------------------------------------------------
    def rules(self, seat: Seat, bills: int = 200) -> dict:
        policy = self.policies[seat.agent_id]
        cond = policy.allow[0].conditions
        expected = self.store.bills(seat.agent_id) if cond.match_bills else []
        unpaid = [b for b in expected if not self.spend.is_paid(seat.agent_id, b.payee, b.reference)]
        return {
            "payees": [{"name": n, "account": account_label(p.account), "number": p.account,
                        "limit": limit_label(p), "limit_amount": p.limit, "per": p.per}
                       for n, p in (cond.payees or {}).items()],
            "match_bills": cond.match_bills, "bill_count": len(unpaid),
            "bills": [{"payee": b.payee, "reference": b.reference, "amount": b.amount,
                       "amount_text": rupees(b.amount)} for b in unpaid[:bills]],
            "max": cond.max_amount, "max_text": rupees(cond.max_amount or 0),
            "daily": policy.caps.daily, "daily_text": rupees(policy.caps.daily or 0),
            "review": cond.review_above, "review_text": rupees(cond.review_above or 0)}

    def _waiting_item(self, h: Hold) -> dict:
        why = next(iter(self._hold_checks(h)), "")
        seat = self.seat_of(h.agent_id)
        cond = self.conditions(h.agent_id)
        payee = (cond.payees or {}).get(h.request.counterparty or "") if cond else None
        return {"seq": h.seq, "kind": "hold", "agent": seat.name if seat else h.agent_id,
                "payee": h.request.counterparty, "amount": h.request.amount,
                "amount_text": rupees(self.gateway.fx.to_usd(h.request.amount, h.request.currency)),
                "reference": str(h.request.metadata.get("reference") or ""),
                "account": account_label(payee.account) if payee else "",
                "why": why.removesuffix(" A person decides."), "asked_at": h.created_at, "expires_at": h.expires_at}

    def _hold_checks(self, h: Hold) -> list[str]:
        """Why this one is waiting, in the words the agent was given."""
        amount = self.gateway.fx.to_usd(h.request.amount, h.request.currency)
        failed = [c for c in self.gateway._review(h.request, amount, time.time()) if not c.passed]
        if not failed:
            return []
        cond = self.conditions(h.agent_id)
        d = DecisionResponse(outcome=Outcome.HOLD, reason="", agent_id=h.agent_id,
                             action=h.request.action, amount=h.request.amount, amount_usd=amount,
                             counterparty=h.request.counterparty, seq=h.seq)
        return [self._explain_hold(d, c.name, h.request.counterparty or "this payee",
                                   rupees(amount), cond) for c in failed]

    def _unconfirmed_item(self, p) -> dict:
        seat = self.seat_of(p.asked_by)
        why = {"failed": "Your code said this payment didn't go through"
                         + (f" ({p.note})" if p.note else "") + ".",
               "approved": "It was approved, but your agent hasn't come back to pay it."}.get(
                   p.status, "It was allowed, but your code never said whether it paid.")
        return {"seq": p.seq, "kind": "unconfirmed", "agent": seat.name if seat else p.asked_by,
                "payee": p.payee, "amount": p.amount, "amount_text": rupees(p.amount),
                "reference": p.reference, "account": "", "why": why, "asked_at": p.at}

    def waiting(self) -> list[dict]:
        holds = sorted(self.gateway.pending.values(), key=lambda h: h.seq)
        loose = self.store.unsettled_permissions(time.time() - UNCONFIRMED_AFTER)
        return [self._waiting_item(h) for h in holds] + [self._unconfirmed_item(p) for p in loose]

    def state(self) -> dict:
        self.gateway.expire_holds()
        self._sign_new()
        agents = {}
        for slot, seat in self.seats.items():
            agents[slot] = {"agent_id": seat.agent_id, "name": seat.name, "kind": seat.pack.id,
                            "paused": self.control.is_revoked(seat.agent_id),
                            **self.rules(seat)}
        return {"stopped": self.control.is_halted(), "agents": agents, "waiting": self.waiting(),
                "log": self.log(), "public_key": self.signer.public_key,
                "rail": {"name": self.rail.name, "mode": self.rail.mode} if self.rail
                        else {"name": "Your own code", "mode": "own"}}

    TITLES = {"payment.sent": "Payment sent", "payment.not_sent": "Payment not sent",
              "payment.paid": "Your code paid it", "payment.failed": "Your code couldn't pay it",
              "payment.freed": "Not paid, can be asked again",
              "incident.open": "Aegis paused the agent", "incident.closed": "Incident closed",
              "hold.expired": "Nobody answered, so it was refused",
              "hold.escalated": "Still waiting for a person"}

    def log(self, limit: int = 40) -> list[dict]:
        signed = {r["seq"]: r["signature"] for r in self.receipts[-(limit * 4):]}
        rows = []
        for r in self.audit.records(limit=limit * 2):
            if r.action.startswith("intervention."):
                continue
            kind = r.event_type.value
            title = self.TITLES.get(r.action)
            if title is None and kind in ("decision", "approval"):
                title = {"ALLOW": "Allowed", "DENY": "Refused", "HOLD": "Waiting for a person"}[r.outcome.value]
                if kind == "approval":
                    title = f"{self._who(r.actor_id)} {'approved' if r.outcome == Outcome.ALLOW else 'refused'} it"
            title = title or r.reason
            rows.append({"seq": r.seq, "at": r.timestamp, "title": title,
                         "outcome": r.outcome.value if kind in ("decision", "approval") else "",
                         "payee": r.counterparty or "", "agent_id": r.agent_id,
                         "amount_text": rupees(r.amount_usd) if r.amount_usd else "",
                         "hash": r.hash, "signature": signed.get(r.seq, "")})
        return rows[:limit]

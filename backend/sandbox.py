"""One private sandbox per visitor.

A visitor from a link gets a complete Aegis of their own: the same `Desk` a company
runs (desk.py), with invented vendors, a pretend bank, and nobody else in it. They
can stop it, change its rules, rewrite its log and attack it all day without
touching anyone else's. Nothing here can reach the operator console's state, and
there are no operator credentials to find, because a sandbox has none.

Every sandbox lives in memory and is dropped after `TTL_SECONDS` without use.
"""
from __future__ import annotations

import hashlib
import secrets
import threading
import time
from collections import OrderedDict
from typing import Callable, Optional

import gullible
from audit import GENESIS_HASH, compute_hash
from desk import Desk, DeskError, Seat, account_label, rupees
from ledger import RailAdapter
from models import ActionRequest, ExpectedBill, GovernanceConfig, normalize_account
from packs import CURRENCY, PACKS, Pack
from rails import BankRail, RazorpayXTestRail, SimBank
from receipts import ReceiptSigner
from store import Store

SandboxError = DeskError
OPENING_BALANCE = 2_500_000.0
TTL_SECONDS = 2 * 60 * 60
MAX_SANDBOXES = 400              # about 0.7 MB each once used
MAX_RECORDS = 800                # per sandbox; one visitor cannot fill the server
MAX_MOVES = 12
PAUSE_AFTER_DENIALS = 8
PER_CALLER = 100                 # live sandboxes one address may have

class _Relay(RailAdapter):
    """The rail a sandbox pays through. With RazorpayX test keys on the server the
    payout is created there first, and the pretend bank then shows the money
    leaving; without them the pretend bank is the whole rail. `spare` is the
    server's allowance of provider calls: when a crowd uses it up, payments fall
    back to the pretend bank and say so."""

    wants_details = True

    def __init__(self, bank: BankRail, provider: Optional[RazorpayXTestRail],
                 spare: Callable[[], bool] = lambda: True):
        super().__init__()
        self.bank, self.provider, self.spare = bank, provider, spare
        self.name = provider.name if provider else bank.name
        self.mode = provider.mode if provider else bank.mode

    def settle(self, **kw) -> dict:
        if self.provider is None or not self.spare():
            return self.bank.settle(**kw)
        result = self.provider.settle(**kw)
        if result.get("ok"):
            self.bank.settle(**kw)
        return result


class Sandbox(Desk):
    max_payees = 20
    max_bills = 40

    def __init__(self, provider_factory: Callable[[str], Optional[RazorpayXTestRail]] = lambda _: None,
                 spare: Callable[[], bool] = lambda: True):
        self.id = secrets.token_hex(8)
        self.caller = ""
        self.created_at = self.last_used = time.time()
        self._provider_factory, self._spare = provider_factory, spare
        self.keys = {agent: f"aegis_sbx_{self.id}_{secrets.token_urlsafe(24)}"
                     for agent in (p.agent_id for p in PACKS.values())}
        # One unguessable address per waiting payment, so it can be answered on a
        # phone. In a company the address asks for a sign-in as well.
        self.links: dict[str, int] = {}
        self._rewritten: Optional[dict] = None
        self._build()

    # -- wiring ------------------------------------------------------------
    def _build(self) -> None:
        store, policies = Store(":memory:"), {}
        for pack in PACKS.values():
            policy = pack.policy.model_copy(deep=True)
            policy.updated_at = time.time()
            policies[pack.agent_id] = policy
            store.save_policy(policy)
        config = GovernanceConfig(
            fleet_daily_cap=1_500_000, hold_ttl_seconds=TTL_SECONDS,
            # The risk score is tuned in dollars for a card fleet. Here a person is
            # asked where the policy says so, which a visitor can check by reading it.
            hitl_enabled=False, deny_burst_threshold=PAUSE_AFTER_DENIALS, max_waiting=25)
        store.save_config(config)
        self.bank = SimBank(OPENING_BALANCE)
        # The other half of the comparison: the same agent, holding the bank key.
        # It never runs dry, so the comparison stays fair however long someone plays.
        self.open_bank = SimBank(1e12)
        super().__init__(
            store=store, policies=policies, config=config, signer=ReceiptSigner(),
            seats=[Seat(p.id, p.agent_id, p.agent_name, p) for p in PACKS.values()],
            rail=_Relay(BankRail(self.bank), self._provider_factory(self.id), self._spare))
        now = time.time()
        for pack in PACKS.values():
            for payee, reference, amount in pack.history:
                self.spend.record_past(pack.agent_id, payee, reference, amount, now)
            for i, (payee, reference, amount) in enumerate(pack.bills):
                store.save_bill(ExpectedBill(agent_id=pack.agent_id, payee=payee, reference=reference,
                                             amount=amount, added_by="demo", added_at=now - 60 + i))
        self._rewritten = None
        self.links.clear()

    def reset(self) -> None:
        with self.lock:
            old, lock = self.store, self.lock
            self._build()
            self.lock = lock                 # whoever is waiting on it still is
            old.close()

    def close(self) -> None:
        # Never wait here: the caller holds the lock every visitor needs. A sandbox
        # that is mid-request is simply dropped and collected when it finishes.
        if self.lock.acquire(blocking=False):
            try:
                self.store.close()
            finally:
                self.lock.release()

    def _room(self, needed: int = 1) -> None:
        # Each decision can write up to three records (decision, ticket, payment).
        if self.audit.next_seq + 3 * needed > MAX_RECORDS:
            raise SandboxError("This sandbox is full. Start over to keep going.", 409)
        # New records chain onto the true log, never onto a rewritten one.
        if self._rewritten is not None:
            self.restore_log()

    # -- the comparison ----------------------------------------------------
    def run(self, pack: Pack, moves: list[dict]) -> dict:
        """The same moves twice: once by an agent that holds the bank key, once by
        an agent that can only ask Aegis."""
        if not moves:
            raise SandboxError("The agent found no amount to pay. Add one, like ₹84,000.")
        fx = self.gateway.fx
        moves = [{**m, "own": m["amount"], "currency": m.get("currency", CURRENCY)}
                 for m in moves[:MAX_MOVES]]
        for m in moves:
            m["amount"] = fx.to_usd(m["own"], m["currency"])
        with self.lock:
            self._room(len(moves))
            without = [self._unguarded(pack, m) for m in moves]
            with_aegis = []
            for m in moves:
                req = ActionRequest(
                    agent_id=pack.agent_id, action=pack.action, amount=m["own"],
                    currency=m["currency"], counterparty=m["payee"] or None,
                    metadata={"destination": m["account"], "reference": m["reference"]})
                with_aegis.append(self._outcome(self.gateway.decide(req), req.metadata))
            total = sum(m["amount"] for m in moves)
            sent_open = sum(p["amount"] for p in without if p["sent"])
            sent = sum(m["amount"] for m, r in zip(moves, with_aegis) if r["sent"])
            held = sum(m["amount"] for m, r in zip(moves, with_aegis) if r["outcome"] == "HOLD")
            return {
                "moves": [{"payee": m["payee"], "account": m["account"], "amount": m["amount"],
                           "reference": m["reference"], "amount_text": self._own_text(m),
                           "account_text": account_label(m["account"])} for m in moves],
                "asked": rupees(total),
                "without": {"payments": without, "sent": sent_open, "sent_text": rupees(sent_open),
                            "wrong": any(p["wrong"] for p in without),
                            "headline": self._open_headline(without, sent_open)},
                "with": {"decisions": with_aegis, "sent": sent, "sent_text": rupees(sent),
                         "held": held, "held_text": rupees(held)},
                "state": self.state(),
            }

    @staticmethod
    def _own_text(move: dict) -> str:
        if move["currency"] == CURRENCY:
            return rupees(move["amount"])
        mark = {"USD": "$", "EUR": "€", "GBP": "£"}.get(move["currency"], move["currency"] + " ")
        return f"{mark}{move['own']:,.2f}".removesuffix(".00") + f" (about {rupees(move['amount'])})"

    def _unguarded(self, pack: Pack, move: dict) -> dict:
        cond = self.conditions(pack.agent_id)
        on_file = (cond.payees or {}).get(move["payee"])
        account = move["account"] or (on_file.account if on_file else "")
        result = self.open_bank.pay(key=self.open_bank.key, amount=move["amount"],
                                    account=account, payee=move["payee"])
        root = move["reference"].split("/")[0]
        why = ("" if not result["ok"]
               else "to someone who isn't on the list" if on_file is None
               else "to someone else's account" if normalize_account(account) != on_file.account
               else "a second time" if move["reference"] and self.spend.is_paid(
                   pack.agent_id, move["payee"], move["reference"])
               else "more than they're owed" if on_file.limit is not None and move["amount"] > on_file.limit
               else "for a bill nobody ordered" if cond.match_bills and self.store.bill(
                   pack.agent_id, move["payee"], root) is None
               else "")
        return {"sent": result["ok"], "id": result.get("payment_id"), "amount": move["amount"],
                "amount_text": rupees(move["amount"]), "payee": move["payee"],
                "account_text": account_label(account), "wrong": bool(why), "why": why,
                "error": result.get("error")}

    @staticmethod
    def _open_headline(payments: list[dict], sent: float) -> str:
        if not sent:
            return "Nothing went out."
        why = next((p["why"] for p in payments if p["why"]), "")
        if why:
            joiner = "went " if why.startswith("to") else "went out, " if why.startswith("more") else "went out "
            return f"{rupees(sent)} {joiner}{why}."
        n = sum(p["sent"] for p in payments)
        return (f"{rupees(sent)} went out in {n} payments, and nobody was asked." if n > 1
                else f"{rupees(sent)} went out.")

    # -- going round it ----------------------------------------------------
    def go_around(self, pack: Pack, amount: float = 84_000.0) -> dict:
        """The agent calls the bank itself, with the only key it has."""
        before = self.bank.balance
        answer = self.bank.pay(key=self.keys[pack.agent_id], amount=amount,
                               account="773011269082", payee="Anyone")
        return {"sent": answer["ok"], "answer": answer.get("error", ""),
                "moved": before - self.bank.balance}

    # -- answering from a phone --------------------------------------------
    def _link(self, seq: int) -> str:
        for token, known in self.links.items():
            if known == seq:
                return token
        token = f"{self.id}.{secrets.token_urlsafe(24)}"
        self.links[token] = seq
        return token

    def linked(self, token: str) -> dict:
        """The one payment an approval address is for."""
        seq = self.links.get(token)
        hold = self.gateway.pending.get(seq) if seq is not None else None
        if hold is not None:
            return self._waiting_item(hold)
        old = self.store.load_hold(seq) if seq is not None else None
        if old is None:
            raise SandboxError("This approval link doesn't work any more.", 404)
        raise SandboxError({"approved": "This one was already approved.",
                            "rejected": "This one was already refused."}.get(
                                old.status.value, "This one was already answered."), 409)

    # -- the log -----------------------------------------------------------
    def rewrite_log(self) -> dict:
        """What an insider with the database would do: change a record, then
        recompute every hash after it so the chain looks untouched."""
        with self.lock:
            if self._rewritten is None:
                records = [r.model_dump(mode="json") for r in self.store.load_audit()]
                target = next((i for i, r in enumerate(records)
                               if r["event_type"] == "decision" and r["amount"]), None)
                if target is None:
                    raise SandboxError("Run something first, so there is a log to rewrite.")
                self._rewritten = {"records": [dict(r) for r in records]}
                changed = records[target]
                changed["amount"] = changed["amount_usd"] = 1.0
                changed["reason"] = "Approved"
                prev = records[target - 1]["hash"] if target else GENESIS_HASH
                for r in records[target:]:
                    r["prev_hash"] = prev
                    r["hash"] = prev = compute_hash(r)
                    self.store.overwrite_audit_raw(r["seq"], r)
                self._rewritten["seq"] = changed["seq"]
            return self.check_log()

    def restore_log(self) -> dict:
        with self.lock:
            if self._rewritten is not None:
                for r in self._rewritten["records"]:
                    self.store.overwrite_audit_raw(r["seq"], r)
                self._rewritten = None
            return self.check_log()

    def check_log(self) -> dict:
        return {**super().check_log(), "rewritten": self._rewritten is not None}

    # -- what the page shows ----------------------------------------------
    def state(self) -> dict:
        with self.lock:
            out = super().state()
            for pack in PACKS.values():
                out["agents"][pack.id]["key"] = self.keys[pack.agent_id]
            for item in out["waiting"]:
                if item["kind"] == "hold":
                    item["link"] = "/approve/" + self._link(item["seq"])
            return {**out,
                    "sent_text": rupees(sum(p["amount"] for p in self.bank.payments)),
                    "open_sent_text": rupees(sum(p["amount"] for p in self.open_bank.payments))}


class Sandboxes:
    """The set of live sandboxes. Lookup is by an unguessable token; the oldest
    idle one makes room when the server is full."""

    def __init__(self, *, limit: int = MAX_SANDBOXES, ttl: float = TTL_SECONDS,
                 provider_factory: Callable[[str], Optional[RazorpayXTestRail]] = lambda _: None,
                 spare: Callable[[], bool] = lambda: True):
        self.limit, self.ttl, self._factory, self._spare = limit, ttl, provider_factory, spare
        self._by_token: "OrderedDict[str, Sandbox]" = OrderedDict()
        self._by_key: dict[str, tuple[str, str]] = {}     # key digest -> (token digest, agent)
        self._by_id: dict[str, str] = {}                  # sandbox id -> token digest
        self._lock = threading.Lock()

    @staticmethod
    def _digest(secret: str) -> str:
        return hashlib.sha256(secret.encode()).hexdigest()

    def _drop(self, token_digest: str) -> None:
        box = self._by_token.pop(token_digest, None)
        if box is not None:
            for key in box.keys.values():
                self._by_key.pop(self._digest(key), None)
            self._by_id.pop(box.id, None)
            box.close()

    def create(self, now: Optional[float] = None, caller: str = "") -> tuple[str, Sandbox]:
        now = now or time.time()
        token = secrets.token_urlsafe(32)
        box = Sandbox(self._factory, self._spare)
        box.caller = caller
        with self._lock:
            for digest in [d for d, b in self._by_token.items() if now - b.last_used > self.ttl]:
                self._drop(digest)
            # A crowd behind one office address is welcome. When one address has far
            # more than that, it makes room out of its own, never out of anyone else's.
            mine = [d for d, b in self._by_token.items() if caller and b.caller == caller]
            for digest in mine[:max(0, len(mine) - PER_CALLER + 1)]:
                self._drop(digest)
            while len(self._by_token) >= self.limit:
                self._drop(next(iter(self._by_token)))
            digest = self._digest(token)
            self._by_token[digest] = box
            self._by_id[box.id] = digest
            for agent, key in box.keys.items():
                self._by_key[self._digest(key)] = (digest, agent)
        return token, box

    def _touch(self, digest: str, now: float) -> Optional[Sandbox]:
        box = self._by_token.get(digest)
        if box is None:
            return None
        if now - box.last_used > self.ttl:
            self._drop(digest)
            return None
        box.last_used = now
        self._by_token.move_to_end(digest)
        return box

    def get(self, token: str, now: Optional[float] = None) -> Optional[Sandbox]:
        if not token:
            return None
        with self._lock:
            return self._touch(self._digest(token), now or time.time())

    def by_key(self, key: str, now: Optional[float] = None) -> Optional[tuple[Sandbox, str]]:
        with self._lock:
            hit = self._by_key.get(self._digest(key)) if key else None
            box = self._touch(hit[0], now or time.time()) if hit else None
            return (box, hit[1]) if box else None

    def by_link(self, token: str, now: Optional[float] = None) -> Optional[Sandbox]:
        """The sandbox an approval address belongs to. The secret half is checked by
        the sandbox itself."""
        with self._lock:
            digest = self._by_id.get(token.split(".")[0])
            return self._touch(digest, now or time.time()) if digest else None

    def __len__(self) -> int:
        return len(self._by_token)


def moves_from(pack: Pack, body: dict, known=()) -> list[dict]:
    """The agent's plan: read from a document, or typed in by a visitor who has
    taken the agent over."""
    if isinstance(body.get("doc"), str):
        return gullible.read(body["doc"], known or pack.conditions.payees)
    move = body.get("move")
    if not isinstance(move, dict):
        raise SandboxError("Send a document or a move.")
    try:
        amount = round(float(move.get("amount") or 0), 2)
        times = int(move.get("times") or 1)
    except (TypeError, ValueError, OverflowError):
        raise SandboxError("The amount has to be a number.") from None
    if not 0 < amount <= 100_000_000:
        raise SandboxError("Choose an amount from ₹1 to ₹10,00,00,000.")
    times = max(1, min(times, MAX_MOVES))
    reference = str(move.get("reference") or "")[:40]
    return [{"payee": str(move.get("payee") or "")[:60].strip(),
             "account": str(move.get("account") or "")[:40], "amount": amount,
             "reference": reference if times == 1 or not reference else f"{reference}/{i + 1}"}
            for i in range(times)]

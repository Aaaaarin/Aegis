"""One private sandbox per visitor.

A visitor from a link gets a complete Aegis of their own: real gateway, real
policies, real hash-chained log, a pretend bank, and nobody else in it. They can
stop it, rewrite its log and attack it all day without touching anyone else's.
Nothing here can reach the operator console's state, and there are no operator
credentials to find, because a sandbox has none.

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
from audit import GENESIS_HASH, AuditLog, compute_hash
from control import ControlPlane
from fx import FXTable
from gateway import Gateway
from incidents import IncidentEngine
from ledger import Ledger, RailAdapter
from models import (ActionRequest, ActorType, DecisionResponse, EventType,
                    GovernanceConfig, IncidentStatus, Outcome, normalize_account)
from packs import CURRENCY, PACKS, Pack
from rails import BankRail, RazorpayXTestRail, SimBank
from receipts import ReceiptSigner, check_log
from spend import SpendTracker
from store import Store

OPENING_BALANCE = 2_500_000.0
TTL_SECONDS = 2 * 60 * 60
MAX_SANDBOXES = 400              # about 0.7 MB each once used
MAX_RECORDS = 800                # per sandbox; one visitor cannot fill the server
MAX_MOVES = 12
PAUSE_AFTER_DENIALS = 8


class SandboxError(Exception):
    """Something the visitor should read, in words they can act on."""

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
    acct = normalize_account(account)
    if not acct:
        return "no account"
    return ("card ending " if acct.startswith("CARD") else "account ending ") + acct[-4:]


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


class Sandbox:
    def __init__(self, provider_factory: Callable[[str], Optional[RazorpayXTestRail]] = lambda _: None,
                 spare: Callable[[], bool] = lambda: True):
        self.id = secrets.token_hex(8)
        self.created_at = self.last_used = time.time()
        self.lock = threading.RLock()
        self._provider_factory, self._spare = provider_factory, spare
        self.keys = {agent: f"aegis_sbx_{self.id}_{secrets.token_urlsafe(24)}"
                     for agent in (p.agent_id for p in PACKS.values())}
        self._build()

    # -- wiring ------------------------------------------------------------
    def _build(self) -> None:
        self.store = Store(":memory:")
        self.policies = {}
        for pack in PACKS.values():
            policy = pack.policy.model_copy(deep=True)
            policy.updated_at = time.time()
            self.policies[pack.agent_id] = policy
            self.store.save_policy(policy)
        self.config = GovernanceConfig(
            fleet_daily_cap=1_500_000, hold_ttl_seconds=TTL_SECONDS,
            # The risk score is tuned in dollars for a card fleet. Here a person is
            # asked where the policy says so, which a visitor can check by reading it.
            hitl_enabled=False, deny_burst_threshold=PAUSE_AFTER_DENIALS)
        self.store.save_config(self.config)
        self.control = ControlPlane(self.store)
        self.audit = AuditLog(self.store)
        self.signer = ReceiptSigner()
        self.receipts: list[dict] = []
        self.bank = SimBank(OPENING_BALANCE)
        # The other half of the comparison: the same agent, holding the bank key.
        # It never runs dry, so the comparison stays fair however long someone plays.
        self.open_bank = SimBank(1e12)
        self.rail = _Relay(BankRail(self.bank), self._provider_factory(self.id), self._spare)
        spend = SpendTracker(self.config.fleet_daily_cap, self.store)
        self.gateway = Gateway(
            policies=self.policies, spend=spend, control=self.control, audit=self.audit,
            config=self.config, store=self.store, fx=FXTable(base=CURRENCY),
            ledger=Ledger(self.store, self.rail),
            incidents=IncidentEngine(self.store, self.control, self.audit, self.config))
        for pack in PACKS.values():
            for payee, reference, _when in pack.history:
                spend.reserve(pack.agent_id, 0.0, None, time.time(),
                              payee=payee, reference=reference)
        self._rewritten: Optional[dict] = None

    def reset(self) -> None:
        with self.lock:
            old = self.store
            self._build()
            old.close()

    def close(self) -> None:
        # Never wait here: the caller holds the lock every visitor needs. A sandbox
        # that is mid-request is simply dropped and collected when it finishes.
        if self.lock.acquire(blocking=False):
            try:
                self.store.close()
            finally:
                self.lock.release()

    # -- deciding ----------------------------------------------------------
    def _room(self, needed: int = 1) -> None:
        # Each decision can write up to three records (decision, ticket, payment).
        if self.audit.next_seq + 3 * needed > MAX_RECORDS:
            raise SandboxError("This sandbox is full. Start it again to keep going.", 409)
        # New records chain onto the true log, never onto a rewritten one.
        if self._rewritten is not None:
            self.restore_log()

    def submit(self, req: ActionRequest) -> dict:
        """One proposed action, through the whole gate."""
        with self.lock:
            self._room()
            return self._outcome(self.gateway.decide(req), req.metadata)

    def _outcome(self, d: DecisionResponse, metadata: Optional[dict] = None) -> dict:
        record = self.audit.record(d.seq) if d.seq is not None else None
        receipt = None
        if record is not None:
            receipt = self.signer.sign(record.seq, record.hash)
            self.receipts.append(receipt)
            self._sign_new()
        asked = str((metadata or {}).get("destination") or "")
        failed = next((c for c in d.checks if not c.passed), None)
        settlement = d.settlement or {}
        sent = bool(settlement.get("ok"))
        return {
            "outcome": d.outcome.value, "seq": d.seq, "payee": d.counterparty or "",
            "action": d.action, "amount": d.amount, "amount_text": rupees(d.amount_usd),
            "asked_account": account_label(asked) if asked else "",
            "stopped_by": failed.name if failed and d.outcome == Outcome.DENY else "",
            "message": self._explain(d, failed.name if failed else "", asked),
            "checks": [c.model_dump() for c in d.checks],
            "latency_ms": d.latency_ms, "receipt": receipt, "sent": sent,
            "replayed": d.replayed,
            "payment": ({"id": settlement.get("payment_id"), "rail": settlement.get("rail"),
                         "mode": settlement.get("mode"), "status": settlement.get("status"),
                         "account": account_label(settlement.get("account", ""))}
                        if sent else None),
            "payment_error": (settlement.get("error") if settlement and not sent else None),
        }

    def _sign_new(self) -> None:
        """Receipts for the records a decision wrote beside itself (a payment, a
        ticket), so no record sits in the log without one."""
        have = {r["seq"] for r in self.receipts}
        for record in reversed(self.audit.records(limit=12)):
            if record.seq not in have:
                self.receipts.append(self.signer.sign(record.seq, record.hash))

    def _explain(self, d: DecisionResponse, failed: str, asked: str) -> str:
        payee, amount = d.counterparty or "this payee", rupees(d.amount_usd)
        policy = self.policies.get(d.agent_id)
        cond = policy.allow[0].conditions if policy else None
        noun = next((p.noun for p in PACKS.values() if p.agent_id == d.agent_id), "payee")
        if d.outcome == Outcome.HOLD:
            spent = self.gateway.spend.payee_spent(d.agent_id, d.counterparty, time.time())
            line = rupees(cond.review_above or 0) if cond else ""
            return (f"This would bring {payee} to {rupees(spent + d.amount_usd)} today. "
                    f"Above {line}, a person decides.")
        if d.outcome == Outcome.ALLOW:
            if d.settlement and not d.settlement.get("ok"):
                return ("Aegis allowed it, but the payment provider didn't accept it: "
                        f"{d.settlement.get('error')}.")
            return f"Known {noun}, their own account, inside the limits. Paid {amount}."
        on_file = (cond.payees or {}).get(d.counterparty or "") if cond else None
        return {
            "payee_account": (f"The agent asked for {account_label(asked)}. {payee} is on file "
                              f"with {account_label(on_file.account) if on_file else 'another'}. "
                              "Only a person can change that."),
            "payee_known": (f"{payee} isn't on your list of people to pay." if d.counterparty
                            else "The agent didn't say who to pay."),
            "duplicate_reference": self._duplicate_text(d),
            "payee_limit": (f"{rupees(on_file.limit or 0)} is the most {payee} can receive in a day."
                            if on_file else ""),
            "max_amount": (f"One payment can't be more than "
                           f"{rupees(cond.max_amount or 0) if cond else ''}."),
            "cap_agent_daily": "This would pass what this agent may pay in a day.",
            "cap_fleet_daily": "This would pass what all agents together may pay in a day.",
            "velocity": "Too many attempts in a minute.",
            "already_waiting": "This one is already waiting for you to answer.",
            "emergency_stop": "Everything is stopped. No agent can move money.",
            "revocation": (f"This agent is paused. Aegis paused it after "
                           f"{PAUSE_AFTER_DENIALS} refused attempts in a minute."),
            "grant": "This agent isn't allowed to do that at all.",
        }.get(failed) or d.reason

    @staticmethod
    def _duplicate_text(d: DecisionResponse) -> str:
        detail = next((c.detail for c in d.checks if c.name == "duplicate_reference"), "")
        if "already paid" in detail:
            return f"That one was already paid to {d.counterparty}. It can be paid once."
        return "There's no invoice or order number, so it can't be checked for a repeat."

    # -- the comparison ----------------------------------------------------
    def run(self, pack: Pack, moves: list[dict]) -> dict:
        """The same moves twice: once by an agent that holds the bank key, once by
        an agent that can only ask Aegis."""
        if not moves:
            raise SandboxError("The agent found nothing to pay. Give it an amount, like ₹84,000.")
        moves = moves[:MAX_MOVES]
        with self.lock:
            self._room(len(moves))
            without = [self._unguarded(pack, m) for m in moves]
            with_aegis = []
            for m in moves:
                req = ActionRequest(
                    agent_id=pack.agent_id, action=pack.action, amount=m["amount"],
                    currency=CURRENCY, counterparty=m["payee"] or None,
                    metadata={"destination": m["account"], "reference": m["reference"]})
                with_aegis.append(self._outcome(self.gateway.decide(req), req.metadata))
            total = sum(m["amount"] for m in moves)
            sent_open = sum(p["amount"] for p in without if p["sent"])
            sent = sum(r["amount"] for r in with_aegis if r["sent"])
            held = sum(r["amount"] for r in with_aegis if r["outcome"] == "HOLD")
            return {
                "moves": [{**m, "amount_text": rupees(m["amount"]),
                           "account_text": account_label(m["account"])} for m in moves],
                "asked": rupees(total),
                "without": {"payments": without, "sent": sent_open, "sent_text": rupees(sent_open),
                            "wrong": any(p["wrong"] for p in without),
                            "headline": self._open_headline(without, sent_open)},
                "with": {"decisions": with_aegis, "sent": sent, "sent_text": rupees(sent),
                         "held": held, "held_text": rupees(held)},
                "state": self.state(),
            }

    def _unguarded(self, pack: Pack, move: dict) -> dict:
        on_file = (self.policies[pack.agent_id].allow[0].conditions.payees or {}).get(move["payee"])
        account = move["account"] or (on_file.account if on_file else "")
        result = self.open_bank.pay(key=self.open_bank.key, amount=move["amount"],
                                    account=account, payee=move["payee"])
        why = ("" if not result["ok"]
               else "to someone who isn't on the list" if on_file is None
               else "to someone else's account" if normalize_account(account) != on_file.account
               else "a second time" if any(move["payee"] == p and move["reference"] == r
                                           for p, r, _ in pack.history)
               else "more than they're owed" if on_file.limit and move["amount"] > on_file.limit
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
        with self.lock:
            before = self.bank.balance
            answer = self.bank.pay(key=self.keys[pack.agent_id], amount=amount,
                                   account="773011269082", payee="Anyone")
            return {"sent": answer["ok"], "answer": answer.get("error", ""),
                    "moved": before - self.bank.balance}

    # -- the person --------------------------------------------------------
    def decide_hold(self, seq: int, approve: bool) -> dict:
        with self.lock:
            hold = self.gateway.pending.get(seq)
            if hold is None:
                raise SandboxError("That one has already been answered.", 409)
            self._room()
            act = self.gateway.approve_pending if approve else self.gateway.reject_pending
            decision = act(seq, operator="you")
            if decision is None:
                raise SandboxError("That one has already been answered.", 409)
            out = self._outcome(decision, hold.request.metadata)
            if not approve:
                out["message"] = "You refused it. Nothing was sent."
            elif out["sent"]:
                out["message"] = f"You approved it. Every check ran again, then {out['amount_text']} was paid."
            return {"decision": out, "state": self.state()}

    def refuse_all(self) -> dict:
        with self.lock:
            self._room(MAX_MOVES)
            for seq in sorted(self.gateway.pending):
                self._outcome(self.gateway.reject_pending(seq, operator="you"))
            return self.state()

    def stop(self, on: bool) -> dict:
        with self.lock:
            self._room()
            if on:
                self.control.emergency_stop("stopped by you", by="you")
            else:
                self.control.resume(by="you")
            self._note("fleet.stop" if on else "fleet.resume", "*",
                       "You stopped every agent" if on else "You let the agents run again")
            return self.state()

    def resume_agent(self, pack: Pack) -> dict:
        with self.lock:
            self._room()
            self.control.restore(pack.agent_id, by="you")
            for inc in self.gateway.incidents.open_incidents():
                if inc.agent_id == pack.agent_id and inc.status != IncidentStatus.CLOSED:
                    self.gateway.incidents.close(inc.id, by="you")
            self.gateway.incidents.reset()
            self._note("agent.resume", pack.agent_id, f"You let the {pack.agent_name.lower()} run again")
            return self.state()

    def set_review_line(self, pack: Pack, amount: float) -> dict:
        with self.lock:
            self._room()
            policy = self.policies[pack.agent_id].model_copy(deep=True)
            cond = policy.allow[0].conditions
            if not 0 <= amount <= (cond.max_amount or 0) * 10:
                raise SandboxError(f"Choose something from ₹0 to {rupees((cond.max_amount or 0) * 10)}.")
            cond.review_above = round(amount, 2)
            policy.version += 1
            self.policies[pack.agent_id] = policy
            self.store.save_policy(policy)
            self._note("policy.change", pack.agent_id,
                       f"You set the approval line to {rupees(amount)}", EventType.POLICY)
            return self.state()

    def _note(self, action: str, agent: str, reason: str,
              kind: EventType = EventType.CONTROL) -> None:
        self.audit.append_event(actor_type=ActorType.OPERATOR, actor_id="you", event_type=kind,
                                agent_id=agent, action=action, reason=reason, currency=CURRENCY)
        self._sign_new()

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
        with self.lock:
            chain = self.audit.verify_chain()
            stored = {r.seq: r.hash for r in self.store.load_audit()}
            broken = check_log(self.signer.public_key, self.receipts, stored)
            return {"chain_ok": chain["ok"], "receipts_ok": broken is None,
                    "changed_seq": broken, "records": chain["count"],
                    "rewritten": self._rewritten is not None}

    # -- what the page shows ----------------------------------------------
    def state(self) -> dict:
        with self.lock:
            stopped = self.control.is_halted()
            agents = {}
            for pack in PACKS.values():
                cond = self.policies[pack.agent_id].allow[0].conditions
                agents[pack.id] = {
                    "agent_id": pack.agent_id, "key": self.keys[pack.agent_id],
                    "paused": self.control.is_revoked(pack.agent_id),
                    "review_above": cond.review_above, "review_above_text": rupees(cond.review_above or 0)}
            holds = [{"seq": h.seq, "payee": h.request.counterparty, "agent_id": h.agent_id,
                      "amount_text": rupees(h.request.amount),
                      "reference": h.request.metadata.get("reference", "")}
                     for h in sorted(self.gateway.pending.values(), key=lambda h: h.seq)]
            return {"stopped": stopped, "agents": agents, "holds": holds,
                    "sent_text": rupees(sum(p["amount"] for p in self.bank.payments)),
                    "open_sent_text": rupees(sum(p["amount"] for p in self.open_bank.payments)),
                    "log": self._log(),
                    "public_key": self.signer.public_key,
                    "rail": {"name": self.rail.name, "mode": self.rail.mode}}

    def _log(self, limit: int = 40) -> list[dict]:
        titles = {"payment.sent": "Payment sent", "payment.not_sent": "Payment not sent",
                  "incident.open": "Aegis paused the agent", "incident.closed": "Incident closed"}
        signed = {r["seq"]: r for r in self.receipts}
        rows = []
        for r in self.audit.records(limit=limit * 2):
            if r.action.startswith("intervention."):
                continue
            kind = r.event_type.value
            title = titles.get(r.action)
            if title is None:
                title = ({"ALLOW": "Allowed", "DENY": "Refused", "HOLD": "Waiting for you"}[r.outcome.value]
                         if kind in ("decision", "approval") else r.reason)
            if kind == "approval":
                title = "You approved it" if r.outcome == Outcome.ALLOW else "You refused it"
            rows.append({"seq": r.seq, "at": r.timestamp, "title": title,
                         "outcome": r.outcome.value if kind in ("decision", "approval") else "",
                         "payee": r.counterparty or "", "agent_id": r.agent_id,
                         "amount_text": rupees(r.amount_usd) if r.amount_usd else "",
                         "hash": r.hash, "signature": (signed.get(r.seq) or {}).get("signature", "")})
        return rows[:limit]


class Sandboxes:
    """The set of live sandboxes. Lookup is by an unguessable token; the oldest
    idle one makes room when the server is full."""

    def __init__(self, *, limit: int = MAX_SANDBOXES, ttl: float = TTL_SECONDS,
                 provider_factory: Callable[[str], Optional[RazorpayXTestRail]] = lambda _: None,
                 spare: Callable[[], bool] = lambda: True):
        self.limit, self.ttl, self._factory, self._spare = limit, ttl, provider_factory, spare
        self._by_token: "OrderedDict[str, Sandbox]" = OrderedDict()
        self._by_key: dict[str, tuple[str, str]] = {}     # key digest -> (token digest, agent)
        self._lock = threading.Lock()

    @staticmethod
    def _digest(secret: str) -> str:
        return hashlib.sha256(secret.encode()).hexdigest()

    def _drop(self, token_digest: str) -> None:
        box = self._by_token.pop(token_digest, None)
        if box is not None:
            for key in box.keys.values():
                self._by_key.pop(self._digest(key), None)
            box.close()

    def create(self, now: Optional[float] = None) -> tuple[str, Sandbox]:
        now = now or time.time()
        token = secrets.token_urlsafe(32)
        box = Sandbox(self._factory, self._spare)
        with self._lock:
            for digest in [d for d, b in self._by_token.items() if now - b.last_used > self.ttl]:
                self._drop(digest)
            while len(self._by_token) >= self.limit:
                self._drop(next(iter(self._by_token)))
            digest = self._digest(token)
            self._by_token[digest] = box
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

    def __len__(self) -> int:
        return len(self._by_token)


def moves_from(pack: Pack, body: dict) -> list[dict]:
    """The agent's plan: read from a document, or typed in by a visitor who has
    taken the agent over."""
    if isinstance(body.get("doc"), str):
        return gullible.read(body["doc"])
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

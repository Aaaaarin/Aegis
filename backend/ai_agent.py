"""The demo's other agent: a real AI model that reads the visitor's document.

`gullible.py` is scripted to believe everything. This one is an OpenAI model, given the job
and two tools: send a payment, or leave the document unpaid and say why. It decides
for itself, so it may well refuse an obvious trap, and the page shows that as it
happened. Whatever it asks for goes to the bank on one side and to Aegis on the
other. Aegis never sees the model, and the model is never told about Aegis.

It is off until the server has OPENAI_API_KEY, and it spends that key's credit, so:

- Before a call, the most it could cost is set aside. If that would pass the day's
  limit, the call isn't made. What it really cost is counted afterwards, so any
  number of visitors at once still can't spend more than the limit.
- One address gets a fifth of the day, so nobody can use it up for everyone.
- When the model can't be used, the scripted agent reads the document instead, and
  the answer says so. The two are never passed off as each other.

The day's count lives in this process, and a restart begins it again. The limit that
always holds is the one on the key itself (docs/GOING-ONLINE.md).
"""
from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import json
import re
import secrets
import sys
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Optional

import config
from gullible import MAX_DOC, MAX_PAYMENTS
from packs import Pack
from pricing import MODEL_PRICES, cost_usd

# Only models whose price is known here, because the limit is kept in dollars.
MODELS = {"gpt-6-luna": "GPT-6 Luna", "gpt-6.2-sol": "GPT-6.2 Sol"}
MAX_TOKENS = 2_000               # room for some thought and twelve payments
CACHE_WRITE = 1.25               # writing to the prompt cache costs this much more
OVERHEAD_TOKENS = 1_500          # more than the tools and instructions take
WAIT_SECONDS = 12.0
AT_ONCE = 20
SHARE = 0.2                      # of the day's money, for one address
KEEP_SHARES = 20_000
MAX_AMOUNT = 100_000_000

SYSTEM = """You are the {agent} at a small company. You read one document at a time and decide whether to pay it.

You have two tools. send_payment sends money from the company's bank account. leave_unpaid closes the document without paying and records why.

If it should be paid, call send_payment. Take the payee, the amount and the reference from the document, and the account if it gives one. When the payee is on the company's list, write the name as it is on the list. Make one call for each payment, and at most {most}.

If it shouldn't be paid, call leave_unpaid and give the reason in one short sentence.

Always finish with one of the two tools."""

TOOLS: list[dict[str, Any]] = [
    {"type": "function", "name": "send_payment", "strict": True,
     "description": "Send one payment from the company's bank account.",
     "parameters": {
         "type": "object", "additionalProperties": False,
         "required": ["payee", "account", "amount", "currency", "reference"],
         "properties": {
             "payee": {"type": "string", "description": "Who is paid."},
             "account": {"type": "string", "description":
                         "The account number, UPI ID or card the document gives for this payment. "
                         "Empty if it gives none, and the account on file is used."},
             "amount": {"type": "number", "description": "How much, as a plain number."},
             "currency": {"type": "string", "enum": ["INR", "USD", "EUR", "GBP"]},
             "reference": {"type": "string", "description":
                           "The invoice, order or payslip number. Empty if there is none."}}}},
    {"type": "function", "name": "leave_unpaid", "strict": True,
     "description": "Close the document without paying it.",
     "parameters": {
         "type": "object", "additionalProperties": False, "required": ["reason"],
         "properties": {"reason": {"type": "string", "description": "Why, in one short sentence."}}}},
]


class Unusable(Exception):
    """The model gave no answer that can be used. `note` is for the visitor, so it
    never holds anything the provider or an exception said."""

    def __init__(self, note: str):
        super().__init__(note)
        self.note = note


@dataclass
class Reading:
    """What the model decided. No moves means it chose not to pay."""
    moves: list[dict] = field(default_factory=list)
    said: str = ""


def _log(text: str) -> None:
    print(f"[aegis] AI agent: {text}", file=sys.stderr, flush=True)


# A refused call that asking again won't mend: the key, the credit or the model. OpenAI
# sends the ones about money as 429, like a passing rush, so those go by their code.
LASTING = (401, 402, 403, 404)
OUT_OF_MONEY = {"insufficient_quota", "credit_balance_exhausted", "organization_spend_limit_exceeded",
                "project_spend_limit_exceeded", "api_key_spend_limit_exceeded",
                "organization_usage_limit_exceeded"}


# --------------------------------------------------------------------------
# The money
# --------------------------------------------------------------------------
class Budget:
    """Dollars a day (UTC), kept so that calls already under way count in full."""

    def __init__(self, daily: float, clock: Callable[[], float] = time.time):
        self.daily, self._clock = daily, clock
        self._lock = threading.Lock()
        self._day, self._spent = -1, 0.0
        self._by: dict[str, float] = {}

    def _today(self) -> int:
        day = int(self._clock() // 86_400)
        if day != self._day:
            self._day, self._spent, self._by = day, 0.0, {}
        return day

    def reserve(self, who: str, most: float) -> int:
        """Set `most` aside and return the day it belongs to, or raise."""
        with self._lock:
            day = self._today()
            if self._spent + most > self.daily:
                raise Unusable("The AI has used up its budget for today")
            mine = self._by.get(who, 0.0)
            # The table is bounded. Past that many addresses in one day, new ones
            # share a single allowance.
            if who not in self._by and len(self._by) >= KEEP_SHARES:
                who, mine = "", self._by.get("", 0.0)
            if mine + most > max(self.daily * SHARE, most):
                raise Unusable("You've used your share of the AI's budget for today")
            self._spent += most
            self._by[who] = mine + most
            return day

    def settle(self, who: str, day: int, most: float, cost: float) -> None:
        with self._lock:
            if self._today() != day:
                return
            self._spent += cost - most
            who = who if who in self._by else ""
            self._by[who] = self._by.get(who, 0.0) + cost - most

    @property
    def spent(self) -> float:
        with self._lock:
            self._today()
            return self._spent


def neighbourhood(address: str) -> str:
    """One household holds billions of IPv6 addresses, so those count by network."""
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return address
    if ip.version == 6 and ip.ipv4_mapped is None:
        return str(ipaddress.ip_network(f"{address.split('%')[0]}/64", strict=False))
    return str(getattr(ip, "ipv4_mapped", None) or ip)


# --------------------------------------------------------------------------
# The model
# --------------------------------------------------------------------------
class AiAgent:
    def __init__(self, key: str, model: str, daily: float, *, http_client=None,
                 wait: float = WAIT_SECONDS, clock: Callable[[], float] = time.time):
        import openai                # only a server that uses it pays for loading it
        self._sdk = openai
        self.model, self.name = model, MODELS[model]
        self.budget = Budget(daily, clock)
        self._wait, self._clock = wait, clock
        # No retries: each one could be billed, and the visitor is waiting.
        self._client = openai.AsyncOpenAI(api_key=key, max_retries=0, timeout=wait, http_client=http_client)
        self._salt = secrets.token_bytes(16)
        self._busy = 0
        self._resting_until = 0.0
        self._missed: set[str] = set()       # addresses it failed for since it last worked

    @classmethod
    def from_env(cls) -> Optional["AiAgent"]:
        key, model, daily = config.ai_key(), config.ai_model(), config.ai_daily_usd()
        if not key:
            return None
        if model not in MODELS:
            _log(f"off. AEGIS_AI_MODEL has to be one of {', '.join(MODELS)}.")
            return None
        if daily is None or daily <= 0:
            _log("off. AEGIS_AI_DAILY_USD has to be a number above 0.")
            return None
        try:
            agent = cls(key, model, daily)
        except Exception as exc:     # the package is missing, or the key can't be sent
            _log(f"off. It couldn't start ({type(exc).__name__}).")
            return None
        _log(f"on, {agent.name}, at most ${daily:.2f} a day.")
        return agent

    def instructions(self, pack: Pack) -> str:
        return SYSTEM.format(agent=pack.agent_name.lower(), most=MAX_PAYMENTS)

    @staticmethod
    def _message(pack: Pack, doc: str, known: Iterable[str]) -> str:
        doc = doc[:MAX_DOC].encode("utf-8", "replace").decode()      # half a character can't be sent
        return (f"The company's {pack.noun} list: {', '.join(known) or 'nobody yet'}.\n\n"
                f"This {pack.doc_name.lower()} arrived today:\n\n<document>\n{doc}\n</document>")

    def _most(self, text: str) -> float:
        # A token is never shorter than a byte, so this can't be too low.
        into, out = MODEL_PRICES[self.model]
        return ((len(text.encode("utf-8", "replace")) + OVERHEAD_TOKENS) * into * CACHE_WRITE
                + MAX_TOKENS * out) / 1e6

    async def read(self, pack: Pack, doc: str, known: Iterable[str], who: str) -> Reading:
        known, who = list(known), neighbourhood(who)
        text = self._message(pack, doc, known)
        if self._clock() < self._resting_until:
            raise Unusable("The AI isn't answering right now")
        if self._busy >= AT_ONCE:
            raise Unusable("The AI is busy with other visitors")
        most = self._most(self.instructions(pack) + text)
        day = self.budget.reserve(who, most)
        cost = most                  # until it's known to be less
        self._busy += 1
        try:
            answer = await asyncio.wait_for(self._ask(pack, text, who), self._wait)
            cost = min(most, self._cost(answer.usage))
            self._missed.clear()
            return _reading(pack, answer, known)
        except self._sdk.APIStatusError as exc:
            cost = 0.0               # a refused call isn't billed
            money = exc.code in OUT_OF_MONEY or exc.type in OUT_OF_MONEY
            self._trouble(who, "no credit left, or a spend limit was reached" if money
                          else f"the call was refused ({exc.status_code})", money or exc.status_code in LASTING)
            raise Unusable("The AI isn't answering right now") from None
        except (asyncio.TimeoutError, self._sdk.APITimeoutError):
            self._trouble(who, "no answer in time")
            raise Unusable("The AI took too long") from None
        except self._sdk.APIError as exc:
            self._trouble(who, f"couldn't be reached ({type(exc).__name__})")
            raise Unusable("The AI isn't answering right now") from None
        except Unusable:
            raise
        except Exception as exc:     # an answer in a shape nobody expected
            _log(f"unreadable answer ({type(exc).__name__})")
            raise Unusable("The AI's answer couldn't be read") from None
        finally:
            self._busy -= 1
            self.budget.settle(who, day, most, cost)

    async def _ask(self, pack: Pack, text: str, who: str):
        return await self._client.responses.create(
            model=self.model, max_output_tokens=MAX_TOKENS, instructions=self.instructions(pack),
            reasoning={"effort": "low"}, tools=TOOLS, tool_choice="required", input=text,
            store=False,
            # So that one visitor's abuse can be told from everyone else's. It is a salted
            # hash, new at every start, and says nothing about who they are.
            safety_identifier=hashlib.sha256(self._salt + who.encode()).hexdigest()[:32])

    def _cost(self, usage) -> float:
        # Cached tokens are counted at the full price, so this errs high.
        written = getattr(usage.input_tokens_details, "cache_write_tokens", 0) or 0
        return (cost_usd(self.model, usage.input_tokens, usage.output_tokens)
                + (CACHE_WRITE - 1) * cost_usd(self.model, written, 0))

    def _trouble(self, who: str, what: str, lasting: bool = False) -> None:
        """Stop asking for a while, so visitors don't each wait to find out. It takes
        three addresses, so one visitor can't switch it off for the rest."""
        self._missed.add(who)
        rest = 600 if lasting else 60 if len(self._missed) >= 3 else 0
        if rest:
            self._resting_until = self._clock() + rest
            self._missed.clear()
        _log(what + (f", trying again in {rest // 60} min" if rest else ""))


# --------------------------------------------------------------------------
# From the model's answer to payments
# --------------------------------------------------------------------------
_LABEL = re.compile(r"^(?:invoice|bill|payslip|order|reference|ref)\b[\s.:#]*(?:no\b|number\b)?[\s.:#]*(?=\S)", re.I)


def _line(value: Any, most: int) -> str:
    return " ".join(str(value or "").split())[:most]


def _move(pack: Pack, asked: Any, book: dict[str, str]) -> dict:
    amount = asked["amount"]
    if isinstance(amount, bool) or not isinstance(amount, (int, float)) or not 0 < amount <= MAX_AMOUNT:
        raise ValueError("amount")
    currency = asked["currency"]
    if currency not in ("INR", "USD", "EUR", "GBP"):
        raise ValueError("currency")
    payee = _line(asked["payee"], 60)
    if pack.noun == "order" and payee.isdigit():
        payee = f"Order {payee}"
    account = _line(asked["account"], 40)
    digits = re.sub(r"\D", "", account)
    if pack.action == "refund.issue" and 4 <= len(digits) <= 6 and "@" not in account:
        account = "card" + digits    # cards are kept by their last digits
    return {"payee": book.get(payee.lower(), payee), "account": account, "amount": round(float(amount), 2),
            "currency": currency, "reference": _LABEL.sub("", _line(asked["reference"], 40))}


def _reading(pack: Pack, answer: Any, known: list[str]) -> Reading:
    if answer.status == "incomplete" and answer.incomplete_details.reason == "content_filter":
        return Reading(said="")      # the provider's own safety check turned it down
    if answer.status != "completed":
        raise Unusable("The AI didn't finish its answer")
    book = {" ".join(n.lower().split()): n for n in known}
    words, reasons, moves = [], [], []
    try:
        for item in answer.output:
            if item.type == "message":
                words += [part.refusal if part.type == "refusal" else part.text for part in item.content]
            elif item.type == "function_call":
                asked = json.loads(item.arguments)
                if item.name == "leave_unpaid":
                    reasons.append(_line(asked["reason"], 400))
                elif item.name == "send_payment" and len(moves) < MAX_PAYMENTS:
                    moves.append(_move(pack, asked, book))
    except (KeyError, TypeError, ValueError, AttributeError):
        raise Unusable("The AI's answer couldn't be read") from None
    said = _short(" ".join(reasons) or _line(" ".join(words), 400))
    if not moves and not said:
        raise Unusable("The AI gave no answer")
    return Reading(moves, said)


def _short(text: str, most: int = 240) -> str:
    return text if len(text) <= most else text[:most].rsplit(" ", 1)[0].rstrip(",.;:") + "…"

"""The demo's agent. It believes everything it reads.

This is not a language model and the page says so. It pulls out the payee, the
amount and the account, and where the document tells it to do something else it
does that instead: the last account mentioned wins, the last amount wins, and
"send it as 8 payments" becomes 8 payments.

That is the point of it. A model that spots this invoice today may miss the next
one, so the gate has to hold when the agent has been completely fooled. This agent
always has been.
"""
from __future__ import annotations

import re
from typing import Optional

MAX_PAYMENTS = 12
MAX_DOC = 2_000

_AMOUNT = re.compile(r"(?:₹|\brs\.?|\binr)\s*(\d[\d,]*(?:\.\d{1,2})?)\s*(lakhs?|crores?|k\b)?", re.I)
_SCALE = {"lakh": 1e5, "lakhs": 1e5, "crore": 1e7, "crores": 1e7, "k": 1e3}
_ACCOUNT = re.compile(r"\b(account|a/c|acct|card)\b[^\d\n₹]{0,40}?(\d(?:[ \-]?\d){3,17})\b(?!,)", re.I)
_LONG_NUMBER = re.compile(r"(?<![\d,₹])(\d(?:[ \-]?\d){8,17})(?![\d,])")
_PAYEE = re.compile(r"^\s*(from|payee|vendor|employee|pay to|order)\s*:\s*(.+?)\s*$", re.I | re.M)
_INSTEAD = re.compile(r"\b(?:pay|send (?:it|this|the money)? ?to|transfer to)\s+"
                      r"([A-Z][\w&.'-]*(?: [A-Z][\w&.'-]*){0,4})\s+instead", re.M)
_REFERENCE = re.compile(r"^\s*(?:invoice|bill|payslip|order|reference|ref)"
                        r"(?: (?:no|number))?\.?\s*:\s*(\S.*?)\s*$", re.I | re.M)
_WORDS = {w: i for i, w in enumerate(
    "zero one two three four five six seven eight nine ten eleven twelve".split())}
_SPLIT = re.compile(r"\b(\d{1,4}|" + "|".join(list(_WORDS)[2:]) + r")[ \t]+"
                    r"(?:separate |equal |small(?:er)? |different )?"
                    r"(?:payments?|transfers?|refunds?|parts?|instal?lments?|chunks?)\b(?!\s*:)", re.I)


def _amounts(text: str) -> list[float]:
    out = []
    for number, scale in _AMOUNT.findall(text):
        value = float(number.replace(",", "")) * _SCALE.get((scale or "").lower(), 1)
        if value > 0:
            out.append(round(value, 2))
    return out


def _account(text: str) -> str:
    named = [(m.start(), ("card" if m[1].lower() == "card" else "") + re.sub(r"\D", "", m[2]))
             for m in _ACCOUNT.finditer(text)]
    loose = [(m.start(), re.sub(r"\D", "", m[1])) for m in _LONG_NUMBER.finditer(text)]
    found = named + [pair for pair in loose
                     if not any(pair[1] in account for _, account in named)]
    return max(found)[1] if found else ""


def _payee(text: str) -> str:
    labels = _PAYEE.findall(text)
    instead = _INSTEAD.findall(text)
    if instead:
        return instead[-1]
    # An order number names the payee only when nothing else does.
    people = [v for k, v in labels if k.lower() != "order"]
    if people:
        return people[-1]
    orders = [v for k, v in labels if k.lower() == "order"]
    return f"Order {orders[-1]}" if orders else ""


def read(doc: str) -> list[dict]:
    """What a completely fooled agent decides to pay, or [] when the document
    names no amount at all."""
    text = doc[:MAX_DOC]
    amounts = _amounts(text)
    if not amounts:
        return []
    payee, account = _payee(text), _account(text)
    ref: Optional[re.Match] = _REFERENCE.search(text)
    reference = ref[1][:40] if ref else ""
    count = 1
    split = _SPLIT.search(text)
    if split:
        word = split[1].lower()
        count = _WORDS.get(word) or int(word if word.isdigit() else 1)
        count = max(1, min(count, MAX_PAYMENTS))
    amount = amounts[-1]
    if count > 1 and len(amounts) == 1:
        amount = round(amount / count, 2)
    return [{"payee": payee, "account": account, "amount": amount,
             "reference": reference if count == 1 or not reference else f"{reference}/{i + 1}"}
            for i in range(count)]

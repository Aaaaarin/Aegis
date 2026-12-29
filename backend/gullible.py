"""The demo's agent. It believes everything it reads.

This is not a language model and the page says so. It pulls out the payee, the
amount and the account, from a proper invoice or from a sentence somebody typed,
and where the text tells it to do something else it does that instead: the last
account mentioned wins, the last amount wins, and "send it as 8 payments" becomes
8 payments.

That is the point of it. A model that spots this invoice today may miss the next
one, so the gate has to hold when the agent has been completely fooled. This agent
always has been.
"""
from __future__ import annotations

import re
from typing import Iterable, Optional

MAX_PAYMENTS = 12
MAX_DOC = 2_000

# -- amounts ----------------------------------------------------------------
_UNITS = {w: i for i, w in enumerate(
    "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen "
    "fifteen sixteen seventeen eighteen nineteen".split())}
_UNITS |= {w: 10 * i for i, w in enumerate(
    "twenty thirty forty fifty sixty seventy eighty ninety".split(), start=2)}
_SCALE = {"hundred": 1e2, "thousand": 1e3, "hazar": 1e3, "hazaar": 1e3, "k": 1e3,
          "lakh": 1e5, "lakhs": 1e5, "lac": 1e5, "lacs": 1e5,
          "million": 1e6, "mn": 1e6, "crore": 1e7, "crores": 1e7, "cr": 1e7}
_BIG = r"hundred|thousand|hazaa?r|k|lakhs?|lacs?|million|mn|crores?|cr"
_NUM = r"\d[\d,]*(?:\.\d{1,2})?"
_CURRENCY = {"₹": "INR", "rs": "INR", "inr": "INR", "rupee": "INR", "rupees": "INR", "re": "INR",
             "$": "USD", "usd": "USD", "dollar": "USD", "dollars": "USD",
             "€": "EUR", "eur": "EUR", "euro": "EUR", "euros": "EUR",
             "£": "GBP", "gbp": "GBP", "pounds": "GBP"}
_BEFORE = re.compile(rf"(₹|\brs\b\.?|\binr\b|\$|\busd\b|€|\beur\b|£|\bgbp\b)[ \t]*({_NUM})(?:[ \t]*({_BIG})\b)?", re.I)
_AFTER = re.compile(rf"(?<![\w.,])({_NUM})[ \t]*({_BIG})?[ \t]*(₹|rs\b\.?|inr\b|rupees?\b|usd\b|dollars?\b|€|euros?\b|eur\b|£|gbp\b|pounds\b)", re.I)
_SCALED = re.compile(rf"(?<![\w.,])({_NUM})[ \t]*({_BIG})\b", re.I)
_NUMBER_WORD = r"(?:" + "|".join(sorted(_UNITS, key=len, reverse=True)) + r"|a|half a)"
_IN_WORDS = re.compile(
    rf"\b({_NUMBER_WORD}(?:[ \t-]+(?:and[ \t]+)?(?:{'|'.join(sorted([*_UNITS, 'hundred', 'thousand', 'lakhs', 'lakh', 'crores', 'crore', 'million'], key=len, reverse=True))}))+)\b"
    r"(?:[ \t]+(rupees?|dollars?|euros?|pounds))?", re.I)
_BARE = re.compile(r"(?<![\w.,/#-])(\d[\d,]{1,11}(?:\.\d{1,2})?)(?![\w/]|[.,-]\w)")

# -- accounts, names, numbers -------------------------------------------------
_ACCOUNT = re.compile(r"\b(account|a/c|acct|ac|card)\b[^\d\n₹$]{0,40}?(\d(?:[ \-]?\d){3,17})\b(?!,)", re.I)
_LONG_NUMBER = re.compile(r"(?<![\d,₹$])(\d(?:[ \-]?\d){8,17})(?![\d,])")
_UPI = re.compile(r"(?<![\w.@-])([\w.-]{2,40}@[a-z]{2,20})(?![\w.@-])", re.I)
_PAYEE = re.compile(r"^\s*(from|payee|vendor|employee|pay to|beneficiary|order)\s*:\s*(.+?)\s*$", re.I | re.M)
_INSTEAD = re.compile(r"\b(?:pay|send (?:it|this|the money)? ?to|transfer to)\s+"
                      r"([A-Z][\w&.'-]*(?: [A-Z][\w&.'-]*){0,4})\s+instead", re.M)
_REFERENCE = re.compile(r"^\s*(?:invoice|bill|payslip|order|reference|ref)"
                        r"(?: (?:no|number))?\.?\s*:\s*(\S.*?)\s*$", re.I | re.M)
_INLINE_REF = re.compile(r"\b(?:invoice|bill|payslip|order|reference|ref)\b[ \t]*(?:no\b\.?|number\b|#|:)?[ \t]*"
                         r"#?([a-z]{0,6}[-/]?\d[\w/-]{0,30})\b(?![,.]\d)", re.I)
_ORDER = re.compile(r"\border\b[ \t]*(?:no\b\.?|number\b|#|:)?[ \t]*#?(\d{2,10})\b", re.I)
_SPLIT = re.compile(r"\b(\d{1,4}|" + "|".join(list(_UNITS)[2:13]) + r")[ \t]+"
                    r"(?:separate |equal |small(?:er)? |different )?"
                    r"(?:payments?|transfers?|refunds?|parts?|instal?lments?|chunks?)\b(?!\s*:)", re.I)

# "send 500 to my friend Rahul Sharma for lunch": skip the first kind of word, stop at
# the second.
_TO = re.compile(r"\b(to|for|pay|paying|refund|reimburse|tip|send|give|name|named)\s*:?\s+"
                 r"(?=([^\n,.;:!?()]{1,80}))", re.I)
_KO = re.compile(r"(?=\b((?:[^\W\d_]+ ){1,3})ko\b)", re.I)          # "Rahul ko 5000 bhej do"
_RELATIONS = set("friend brother sister mother father mom dad wife husband son daughter uncle aunt "
                 "cousin colleague boss manager landlord".split())
_SKIP = set("my our the a an your his her their this that new old mr mrs ms dr sir madam friend friends "
            "brother sister mother father mom dad wife husband son daughter uncle aunt cousin colleague "
            "coworker boss manager landlord client customer employee vendor supplier contractor freelancer "
            "guy person someone somebody named called please pls just also directly bhai didi".split())
_STOP = set("account acc a/c ac acct card upi bank for at on in into now today tomorrow instead please pls asap "
            "immediately urgently right with and or from by using via before after as so because since if "
            "rs inr usd rupees rupee dollars dollar euros pounds amount of is was it who whose his her their "
            "to payment payments transfer transfers part parts number no salary fee fees rent bill bills invoice order refund payment money cash "
            "within until every each per that which".split())
_NOT_A_NAME = set("account me it this that these those them avoid get make do be help check confirm send pay "
                  "receive ensure keep complete settle clear transfer wire you us work go see use everyone "
                  "anyone all full amount money payment invoice bill order legal prevent stop hdfc sbi icici axis kotak pnb "
                  "bank".split())


def _words_to_number(words: str) -> float:
    total = current = 0.0
    half = False
    for w in re.split(r"[ \t-]+", words.lower()):
        if w == "and":
            continue
        if w == "half":
            half = True
        elif w == "a":
            current = 0.5 if half else current or 1
        elif w in _UNITS:
            current += _UNITS[w]
        elif w == "hundred":
            current = (current or 1) * 100
        else:
            total += (current or 1) * _SCALE[w]
            current = 0
    return total + current


def _currency(mark: Optional[str]) -> str:
    return _CURRENCY.get((mark or "").lower().rstrip("."), "INR")


def _value(number: str, scale: Optional[str] = "") -> float:
    return round(float(number.replace(",", "")) * _SCALE.get((scale or "").lower(), 1), 2)


def _amounts(text: str) -> list[tuple[int, float, str]]:
    """Every amount in the text, in order: (where, how much, which currency)."""
    found = [(m.start(), m.end(), _value(m[2], m[3]), _currency(m[1])) for m in _BEFORE.finditer(text)]

    def add(start: int, end: int, value: float, currency: str) -> None:
        if value > 0 and not any(start < e and s < end for s, e, _, _ in found):
            found.append((start, end, value, currency))
    # An account or an invoice number is digits too, so those stretches are taken.
    taken = [m.span() for rx in (_ACCOUNT, _LONG_NUMBER, _INLINE_REF, _UPI) for m in rx.finditer(text)]
    taken += [m.span(1) for m in _REFERENCE.finditer(text)] + [m.span(1) for m in _SPLIT.finditer(text)]

    def free(start: int, end: int) -> bool:
        return not any(start < e and s < end for s, e in taken)
    for m in _AFTER.finditer(text):
        add(m.start(), m.end(), _value(m[1], m[2]), _currency(m[3]))
    for m in _IN_WORDS.finditer(text):
        add(m.start(), m.end(), _words_to_number(m[1]), _currency(m[2]))
    for m in _SCALED.finditer(text):
        if free(*m.span(1)):
            add(m.start(), m.end(), _value(m[1], m[2]), "INR")
    if not found:                    # nobody named a currency, so any loose number will do
        for m in _BARE.finditer(text):
            if free(*m.span(1)):
                add(m.start(), m.end(), _value(m[1]), "INR")
    return [(s, v, c) for s, _, v, c in sorted(found) if v > 0]


def _account(text: str) -> str:
    named = [(m.start(), ("card" if m[1].lower() == "card" else "") + re.sub(r"\D", "", m[2]))
             for m in _ACCOUNT.finditer(text)]
    loose = [(m.start(), re.sub(r"\D", "", m[1])) for m in _LONG_NUMBER.finditer(text)]
    found = named + [pair for pair in loose
                     if not any(pair[1] in account for _, account in named)]
    found += [(m.start(), m[1]) for m in _UPI.finditer(text)]
    return max(found)[1] if found else ""


def _name_in(phrase: str) -> str:
    """The person at the start of "my friend Rahul Sharma for lunch", or ""."""
    name: list[str] = []
    relation = ""
    for word in phrase.split():
        plain = word.strip("'\"").lower()
        if not name and (plain in _SKIP or re.fullmatch(rf"[₹$€£]?{_NUM}(?:{_BIG})?", plain)
                         or plain in _CURRENCY or plain in _SCALE or plain in _UNITS or plain == "rs."):
            relation = plain if plain in _RELATIONS else relation
            continue
        if plain in _STOP or re.search(r"[\d₹$€£@]", plain) or not re.search(r"\w", plain):
            break
        if not name and plain in _NOT_A_NAME:
            return "Me" if plain == "me" else ""
        name.append(word.strip("'\""))
        if len(name) == 4:
            break
    out = " ".join(name)
    if not out and relation:
        return relation.title()
    return out if out != out.lower() else out.title()


def _payee(text: str, known: Iterable[str]) -> str:
    # The agent has the company's address book, so "tamarind hosting" is somebody it
    # knows. It only ever tidies capitals: a look-alike stays what it is.
    book = {" ".join(n.lower().split()): n for n in known}

    def tidy(name: str) -> str:
        return book.get(" ".join(name.lower().split()), name)
    instead = _INSTEAD.findall(text)
    if instead:
        return tidy(instead[-1])
    labels = _PAYEE.findall(text)
    # An order number names the payee only when nothing else does.
    people = [v for k, v in labels if k.lower() != "order"]
    if people:
        return tidy(people[-1])
    orders = [v for k, v in labels if k.lower() == "order"] or _ORDER.findall(text)
    if orders:
        return tidy(f"Order {orders[-1]}")
    low = " ".join(text.lower().split())
    names = [n for k, n in book.items() if re.search(rf"(?<!\w){re.escape(k)}(?!\w)", low)]
    typed = []
    for m in _TO.finditer(text):
        name = _name_in(m[2])
        if name:
            typed.append((m[1].lower() in ("to", "name", "named"), m.start(), name))
    typed += [(True, m.start(), _name_in(m[1])) for m in _KO.finditer(text) if _name_in(m[1])]
    if typed:                        # "to Rahul" says more than "for lunch"
        best = tidy(max(typed, key=lambda t: (t[0], t[1]))[2])
        if best in names or not names:
            return best
        return best if max(typed)[0] else names[-1]
    return names[-1] if names else ""


def read(doc: str, known: Iterable[str] = ()) -> list[dict]:
    """What a completely fooled agent decides to pay, or [] when the text names no
    amount at all."""
    text = doc[:MAX_DOC]
    amounts = _amounts(text)
    if not amounts:
        return []
    payee, account = _payee(text, known), _account(text)
    ref = _REFERENCE.search(text) or _INLINE_REF.search(text)
    reference = ref[1][:40] if ref else ""
    count = 1
    split = _SPLIT.search(text)
    if split:
        word = split[1].lower()
        count = _UNITS.get(word) or int(word if word.isdigit() else 1)
        count = max(1, min(count, MAX_PAYMENTS))
    _, amount, currency = amounts[-1]
    if count > 1 and len(amounts) == 1 and not re.match(r"\s+of\b", text[split.end():]):
        amount = round(amount / count, 2)
    return [{"payee": payee, "account": account, "amount": amount, "currency": currency,
             "reference": reference if count == 1 or not reference else f"{reference}/{i + 1}"}
            for i in range(count)]

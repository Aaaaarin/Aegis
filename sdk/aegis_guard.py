"""Put Aegis between your agent and your money. One file, no dependencies.

    from aegis_guard import Aegis

    aegis = Aegis("https://your-aegis", key="...")

    # Aegis checks it, and Aegis pays it. Your agent never holds the payment key.
    answer = aegis.request("payment.initiate", payee="Tamarind Hosting",
                           amount=20000, reference="TH-3001")
    if answer.allowed:
        print(answer.payment["id"])

    # Or guard any function: it runs only when the answer is yes.
    @aegis.guard("refund.issue")
    def refund(payee, amount, reference): ...

If Aegis can't be reached, the answer is no. Python 3.9 or newer.
"""
from __future__ import annotations

import functools
import inspect
import json
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

__all__ = ["Aegis", "Answer", "Refused", "Waiting"]
__version__ = "0.1.0"


@dataclass
class Answer:
    outcome: str                         # ALLOW, DENY or HOLD
    message: str                         # why, in a sentence
    seq: Optional[int] = None            # its number in the log
    payment: Optional[dict] = None       # the payment's id and rail, if money moved
    receipt: Optional[dict] = None       # signed; keep it to prove the log wasn't changed
    checks: list = field(default_factory=list)
    request_id: str = ""

    @property
    def allowed(self) -> bool:
        return self.outcome == "ALLOW"

    @property
    def waiting(self) -> bool:
        return self.outcome == "HOLD"


class Refused(PermissionError):
    """Aegis said no, or couldn't be asked."""

    def __init__(self, answer: Answer):
        super().__init__(answer.message)
        self.answer = answer


class Waiting(Refused):
    """A person has to decide. Poll with `aegis.wait(error.answer)`."""


class Aegis:
    def __init__(self, url: str, key: str, *, timeout: float = 10.0):
        self.url = url.rstrip("/")
        self._key = key
        self.timeout = timeout

    def __repr__(self) -> str:           # keep the key out of logs and tracebacks
        return f"Aegis({self.url!r})"

    def request(self, action: str, *, payee: Optional[str] = None, amount: float = 0,
                reference: Optional[str] = None, account: Optional[str] = None,
                currency: Optional[str] = None, request_id: Optional[str] = None,
                **metadata: Any) -> Answer:
        """Ask for one action. Never raises for a no: read `answer.outcome`.

        Each call has its own request_id. To retry one after a timeout, pass the
        same id again and it can't be paid twice."""
        request_id = request_id or uuid.uuid4().hex
        body: dict[str, Any] = {"action": action, "amount": amount, "request_id": request_id,
                                "metadata": {k: v for k, v in {
                                    **metadata, "reference": reference,
                                    "destination": account}.items() if v is not None}}
        if payee is not None:
            body["counterparty"] = payee
        if currency is not None:
            body["currency"] = currency
        status, data = self._call("POST", "/v1/agent/action", body)
        if status == 200 and data.get("outcome") in ("ALLOW", "DENY", "HOLD"):
            return Answer(data["outcome"], data.get("message") or data.get("reason", ""),
                          data.get("seq"), data.get("payment"), data.get("receipt"),
                          data.get("checks") or [], request_id)
        reason = data.get("error") or data.get("detail") or f"Aegis answered {status}"
        return Answer("DENY", f"Not allowed: {reason}", request_id=request_id)

    def wait(self, answer: Answer, *, timeout: float = 300, every: float = 3) -> bool:
        """Block until a person answers a held request. True only if they said yes."""
        deadline = time.monotonic() + timeout
        while answer.seq is not None and time.monotonic() < deadline:
            status, data = self._call("GET", f"/v1/decision/{answer.seq}")
            if status == 200 and data.get("final"):
                return data.get("allowed") is True
            time.sleep(every)
        return False

    def guard(self, action: str, **names: str) -> Callable:
        """Run the function only when Aegis allows it. Arguments called payee,
        amount, reference and account are sent; for other names say which is
        which: `@aegis.guard("refund.issue", payee="order_id")`."""
        fields = {f: names.get(f, f) for f in ("payee", "amount", "reference", "account")}

        def wrap(fn: Callable) -> Callable:
            signature = inspect.signature(fn)
            missing = [v for k, v in names.items() if v not in signature.parameters]
            if missing or "amount" not in fields or fields["amount"] not in signature.parameters:
                raise TypeError(f"{fn.__name__}() needs the argument "
                                f"{(missing or [fields['amount']])[0]!r} for Aegis to check")

            @functools.wraps(fn)
            def inner(*args: Any, **kwargs: Any) -> Any:
                bound = signature.bind(*args, **kwargs)
                bound.apply_defaults()
                sent = {f: bound.arguments[n] for f, n in fields.items() if n in bound.arguments}
                answer = self.request(action, **sent)
                if answer.waiting:
                    raise Waiting(answer)
                if not answer.allowed:
                    raise Refused(answer)
                return fn(*args, **kwargs)
            return inner
        return wrap

    def _call(self, method: str, path: str, body: Optional[dict] = None) -> tuple:
        request = urllib.request.Request(
            self.url + path, method=method,
            data=json.dumps(body).encode() if body is not None else None,
            headers={"Authorization": f"Bearer {self._key}", "Content-Type": "application/json",
                     "User-Agent": f"aegis-guard/{__version__}"})
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                return response.status, json.loads(response.read() or b"{}")
        except urllib.error.HTTPError as error:
            try:
                data = json.loads(error.read() or b"{}")
            except ValueError:
                data = {}
            return error.code, data if isinstance(data, dict) else {}
        except (OSError, ValueError) as error:
            return 0, {"error": f"can't reach Aegis ({type(error).__name__})"}

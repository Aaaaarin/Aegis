"""Put Aegis between your agent and your money. One file, no dependencies.

    from aegis_guard import Aegis

    aegis = Aegis("https://your-aegis", key="...")

Your code pays. Aegis checks, your function runs only on a yes, and what happened
is written to the log. Keep the payment key with that function, somewhere the agent
can't read it. Aegis never needs it:

    @aegis.guard("payment.initiate")
    def pay(payee, amount, reference, account):
        ...                                  # your own payment code

To try it with no payment code of your own, the public sandbox (or a copy with
RazorpayX test keys) can make the payment itself:

    answer = aegis.request("payment.initiate", payee="Tamarind Hosting",
                           amount=20000, reference="TH-3001")
    print(answer.outcome, answer.message, answer.payment)

Never do both for one payment. If Aegis can't be reached, the answer is no.
Python 3.9 or newer.
"""
from __future__ import annotations

import asyncio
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
__version__ = "0.2.0"


@dataclass
class Answer:
    outcome: str                         # ALLOW, DENY or HOLD
    message: str                         # why, in a sentence
    seq: Optional[int] = None            # its number in the log
    payment: Optional[dict] = None       # the payment's id and rail, if Aegis paid
    receipt: Optional[dict] = None       # signed; keep it to prove the log wasn't changed
    checks: list = field(default_factory=list)
    request_id: str = ""
    account: Optional[str] = None        # after check(): the account on file, pay only this one

    @property
    def allowed(self) -> bool:
        return self.outcome == "ALLOW"

    @property
    def waiting(self) -> bool:
        return self.outcome == "HOLD"


class Refused(PermissionError):
    """Aegis said no, or couldn't be asked. Your function did not run."""

    def __init__(self, answer: Answer):
        super().__init__(answer.message)
        self.answer = answer


class Waiting(Refused):
    """A person has to decide, so your function has not run yet.

    `error.resume(timeout=600)` waits for them and then runs it, once. To carry on
    in another process, keep `error.answer.seq` and use `aegis.wait` and
    `aegis.claim` there."""

    def __init__(self, answer: Answer, resume: Callable):
        super().__init__(answer)
        self.resume = resume


class Aegis:
    def __init__(self, url: str, key: str, *, timeout: float = 10.0):
        self.url = url.rstrip("/")
        self._key = key
        self.timeout = timeout

    def __repr__(self) -> str:           # keep the key out of logs and tracebacks
        return f"Aegis({self.url!r})"

    # -- asking ------------------------------------------------------------
    def request(self, action: str, *, payee: Optional[str] = None, amount: float = 0,
                reference: Optional[str] = None, account: Optional[str] = None,
                currency: Optional[str] = None, request_id: Optional[str] = None,
                **metadata: Any) -> Answer:
        """Ask Aegis to make one payment. Never raises for a no: read `answer.outcome`.

        Each call has its own request_id. To retry one after a timeout, pass the
        same id again and it can't be paid twice."""
        return self._ask(False, action, payee, amount, reference, account, currency,
                         request_id, metadata)

    def check(self, action: str, *, payee: Optional[str] = None, amount: float = 0,
              reference: Optional[str] = None, account: Optional[str] = None,
              currency: Optional[str] = None, request_id: Optional[str] = None,
              **metadata: Any) -> Answer:
        """Ask whether your own code may make one payment. Aegis pays nothing. After
        a yes, pay `answer.account` and call `report`. `guard` does all of this."""
        return self._ask(True, action, payee, amount, reference, account, currency,
                         request_id, metadata)

    def report(self, answer: Answer, ok: bool, note: str = "") -> bool:
        """Say whether your code made the payment. A failed one stays used up until a
        person says it can be asked for again, because a failure can be a lost reply."""
        status, _ = self._call("POST", f"/v1/decision/{answer.seq}/result",
                               {"ok": ok, "note": str(note)[:120]})
        return status == 200

    def payees(self) -> list:
        """The names this agent may pay. Names have to match exactly."""
        status, data = self._call("GET", "/v1/payees")
        return data.get("payees", []) if status == 200 else []

    # -- a person's answer -------------------------------------------------
    def wait(self, answer: Answer, *, timeout: float = 300, every: float = 3) -> bool:
        """Block until a person answers a held request. True only if they said yes."""
        deadline = time.monotonic() + timeout
        while answer.seq is not None:
            status, data = self._call("GET", f"/v1/decision/{answer.seq}")
            if status == 200 and data.get("final"):
                return data.get("allowed") is True
            if status in (401, 404) or time.monotonic() >= deadline:
                return False
            time.sleep(min(every, max(0.0, deadline - time.monotonic())))
        return False

    def claim(self, answer: Answer) -> bool:
        """Start a checked payment that a person approved. True once, however many
        processes ask."""
        status, data = self._call("POST", f"/v1/decision/{answer.seq}/claim", {})
        if status == 200 and data.get("ok") is True:
            answer.outcome, answer.account = "ALLOW", data.get("account")
            return True
        return False

    # -- guarding your own function ----------------------------------------
    def guard(self, action: str, *, wait: float = 0, **names: str) -> Callable:
        """Run your function only when Aegis allows it. Aegis pays nothing itself.

        Arguments called payee, amount, reference and account are what gets checked;
        for other names say which is which: `@aegis.guard("refund.issue",
        payee="order_id")`. If your function takes the account and the caller left it
        out, it gets the one on file.

        When a person has to decide, the call raises `Waiting`. Give `wait` a number of
        seconds to have it wait for them instead."""
        fields = {f: names.get(f, f) for f in ("payee", "amount", "reference", "account")}
        unknown = set(names) - set(fields)
        if unknown:
            raise TypeError(f"guard() doesn't know {sorted(unknown)[0]!r}")

        def wrap(fn: Callable) -> Callable:
            signature = inspect.signature(fn)
            missing = [v for k, v in names.items() if v not in signature.parameters]
            if missing or fields["amount"] not in signature.parameters:
                raise TypeError(f"{fn.__name__}() needs the argument "
                                f"{(missing or [fields['amount']])[0]!r} for Aegis to check")
            slot = fields["account"]

            def ask(args: tuple, kwargs: dict) -> tuple:
                bound = signature.bind_partial(*args, **kwargs)
                if slot in signature.parameters:
                    bound.arguments.setdefault(slot, None)
                # A call with an argument missing fails here, before it uses up a yes.
                bound = signature.bind(*bound.args, **bound.kwargs)
                bound.apply_defaults()
                sent = {f: bound.arguments.get(n) for f, n in fields.items()}
                return bound, self.check(action, **{k: v for k, v in sent.items() if v is not None})

            def ready(bound: inspect.BoundArguments, answer: Answer) -> tuple:
                if slot in signature.parameters and bound.arguments.get(slot) in (None, ""):
                    bound.arguments[slot] = answer.account
                return bound.args, bound.kwargs

            def cleared(answer: Answer, seconds: float) -> bool:
                return self.wait(answer, timeout=seconds) and self.claim(answer)

            def turned_down(answer: Answer) -> Refused:
                return Refused(Answer("DENY", "Not approved: the answer was no, or nobody "
                                      "answered in time.", answer.seq, request_id=answer.request_id))

            def finish(answer: Answer, ok: bool, note: Any) -> None:
                note = note if isinstance(note, (str, int)) else type(note).__name__
                self.report(answer, ok, str(note))        # the money has moved: never raise here

            if inspect.iscoroutinefunction(fn):
                async def run_async(bound: inspect.BoundArguments, answer: Answer) -> Any:
                    args, kwargs = ready(bound, answer)
                    try:
                        result = await fn(*args, **kwargs)
                    except BaseException as error:
                        await asyncio.shield(asyncio.to_thread(finish, answer, False, error))
                        raise
                    await asyncio.to_thread(finish, answer, True, result)
                    return result

                @functools.wraps(fn)
                async def guarded_async(*args: Any, **kwargs: Any) -> Any:
                    bound, answer = await asyncio.to_thread(ask, args, kwargs)

                    async def resume(timeout: float = 300) -> Any:
                        if not await asyncio.to_thread(cleared, answer, timeout):
                            raise turned_down(answer)
                        return await run_async(bound, answer)
                    if answer.waiting and not wait:
                        raise Waiting(answer, resume)
                    if answer.waiting:
                        return await resume(wait)
                    if not answer.allowed:
                        raise Refused(answer)
                    return await run_async(bound, answer)
                return guarded_async

            def run(bound: inspect.BoundArguments, answer: Answer) -> Any:
                args, kwargs = ready(bound, answer)
                try:
                    result = fn(*args, **kwargs)
                except BaseException as error:
                    finish(answer, False, error)
                    raise
                finish(answer, True, result)
                return result

            @functools.wraps(fn)
            def guarded(*args: Any, **kwargs: Any) -> Any:
                bound, answer = ask(args, kwargs)

                def resume(timeout: float = 300) -> Any:
                    if not cleared(answer, timeout):
                        raise turned_down(answer)
                    return run(bound, answer)
                if answer.waiting and not wait:
                    raise Waiting(answer, resume)
                if answer.waiting:
                    return resume(wait)
                if not answer.allowed:
                    raise Refused(answer)
                return run(bound, answer)
            return guarded
        return wrap

    # -- the wire ----------------------------------------------------------
    def _ask(self, check_only: bool, action: str, payee, amount, reference, account, currency,
             request_id, metadata: dict) -> Answer:
        request_id = request_id or uuid.uuid4().hex
        body: dict[str, Any] = {"action": action, "amount": amount, "request_id": request_id,
                                "check_only": check_only,
                                "metadata": {k: v for k, v in {
                                    **metadata, "reference": reference,
                                    "destination": account}.items() if v is not None}}
        if payee is not None:
            body["counterparty"] = payee
        if currency is not None:
            body["currency"] = currency
        status, data = self._call("POST", "/v1/agent/action", body)
        if status == 0:                  # no reply: ask again with the same id, once
            time.sleep(0.5)
            status, data = self._call("POST", "/v1/agent/action", body)
        if status == 200 and data.get("outcome") in ("ALLOW", "DENY", "HOLD"):
            if check_only and data.get("check_only") is not True:
                # An older Aegis would have paid. Running your code as well is a second payment.
                return Answer("DENY", "Not allowed: this Aegis is too old for guard. Update it, and "
                              "check the log, because it may have made this payment itself.",
                              data.get("seq"), request_id=request_id)
            return Answer(data["outcome"], data.get("message") or data.get("reason", ""),
                          data.get("seq"), data.get("payment"), data.get("receipt"),
                          data.get("checks") or [], request_id, data.get("account"))
        reason = data.get("error") or data.get("detail") or f"Aegis answered {status}"
        return Answer("DENY", f"Not allowed: {reason}", request_id=request_id)

    def _call(self, method: str, path: str, body: Optional[dict] = None) -> tuple:
        try:
            request = urllib.request.Request(
                self.url + path, method=method,
                data=json.dumps(body, default=str).encode() if body is not None else None,
                headers={"Authorization": f"Bearer {self._key}", "Content-Type": "application/json",
                         "User-Agent": f"aegis-guard/{__version__}"})
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                data = json.loads(response.read() or b"{}")
                return response.status, data if isinstance(data, dict) else {}
        except urllib.error.HTTPError as error:
            try:
                data = json.loads(error.read() or b"{}")
            except (OSError, ValueError):
                data = {}
            return error.code, data if isinstance(data, dict) else {}
        except (OSError, ValueError, TypeError) as error:
            return 0, {"error": f"can't reach Aegis ({type(error).__name__})"}

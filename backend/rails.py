"""Payment rails that actually answer.

`RailAdapter` in ledger.py is the seam. Two adapters live here:

* `BankRail` pays through `SimBank`, an in-process bank that checks a payment key
  on every call. It moves no real money and says so in its name, but it is a real
  counterpart: without the key it refuses, which is how the demo shows that an
  agent holding only an Aegis key cannot go around Aegis.
* `RazorpayXTestRail` creates a payout in RazorpayX **test mode** and returns its
  `pout_` id. It refuses to start on anything but a test key.

The credential is held by the rail object, inside the gateway process. Nothing
that an agent can reach returns it.
"""
from __future__ import annotations

import base64
import hmac
import json
import os
import re
import secrets
import threading
import time
import urllib.error
import urllib.request
from typing import Callable, Optional

from ledger import RailAdapter
from models import normalize_account

PURPOSES = {"payment.initiate": ("vendor bill", "vendor"),
            "refund.issue": ("refund", "customer"),
            "payroll.pay": ("salary", "employee")}


class SimBank:
    """A pretend bank. Whoever holds the key can pay anyone, which is exactly the
    position an agent is in today when it is given the payment key."""

    def __init__(self, opening_balance: float):
        self.key = "bank_" + secrets.token_urlsafe(18)
        self.opening_balance = opening_balance
        self.balance = opening_balance
        self.payments: list[dict] = []
        self._by_reference: dict[str, dict] = {}
        self._lock = threading.Lock()

    def pay(self, *, key: str, amount: float, account: str, payee: str = "",
            reference: str = "") -> dict:
        if not hmac.compare_digest(str(key).encode(), self.key.encode()):
            return {"ok": False, "status": "refused", "error": "This key can't make payments"}
        with self._lock:
            if reference and reference in self._by_reference:
                return self._by_reference[reference]
            if amount <= 0 or amount > self.balance:
                return {"ok": False, "status": "refused", "error": "Not enough money in the account"}
            self.balance = round(self.balance - amount, 2)
            result = {"ok": True, "status": "sent", "payment_id": "sim_" + secrets.token_hex(6),
                      "amount": amount, "account": normalize_account(account), "payee": payee,
                      "at": time.time()}
            self.payments.append(result)
            if reference:
                self._by_reference[reference] = result
            return result


class BankRail(RailAdapter):
    name = "Simulated bank"
    mode = "simulated"
    wants_details = True

    def __init__(self, bank: SimBank):
        super().__init__()
        self._bank = bank

    def settle(self, *, reference: str, debit: str, credit: str, amount_usd: float,
               payee: str = "", account: str = "", invoice: str = "",
               action: str = "") -> dict:
        result = self._bank.pay(key=self._bank.key, amount=amount_usd, account=account,
                                payee=payee, reference=reference)
        return {**result, "rail": self.name, "mode": self.mode, "reference": reference}


Transport = Callable[[urllib.request.Request, float], tuple[int, dict]]


def _urlopen(request: urllib.request.Request, timeout: float) -> tuple[int, dict]:
    try:
        with urllib.request.urlopen(request, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read() or b"{}")
        except ValueError:
            return exc.code, {}


class RazorpayXTestRail(RailAdapter):
    """Test-mode payouts through RazorpayX's composite payout call.

    A test payout moves no money and lands on an invented account, so the
    beneficiary's number here is the demo's, never a person's. The request amount
    is in paise. `X-Payout-Idempotency` is derived from the caller's reference,
    so a retry of one decision can never create a second payout."""

    name = "RazorpayX"
    mode = "test"
    wants_details = True
    URL = "https://api.razorpay.com/v1/payouts"

    def __init__(self, key_id: str, key_secret: str, account_number: str, *,
                 ifsc: str = "HDFC0000053", timeout: float = 8.0,
                 transport: Transport = _urlopen, scope: str = ""):
        super().__init__()
        if not key_id.startswith("rzp_test_"):
            raise ValueError("only RazorpayX test keys (rzp_test_...) are accepted here")
        if not key_secret or not account_number:
            raise ValueError("a RazorpayX test secret and account number are both needed")
        self._auth = "Basic " + base64.b64encode(f"{key_id}:{key_secret}".encode()).decode()
        self._account_number = account_number
        self._ifsc = ifsc
        self._timeout = timeout
        self._transport = transport
        # Sequence numbers restart in every workspace, so the workspace is part
        # of the idempotency key: two visitors' first payments are two payments.
        self._scope = re.sub(r"[^A-Za-z0-9]", "", scope)[:16]

    @classmethod
    def from_env(cls, scope: str = "", transport: Transport = _urlopen
                 ) -> Optional["RazorpayXTestRail"]:
        key_id = os.environ.get("RAZORPAY_KEY_ID", "").strip()
        if not key_id:
            return None
        return cls(key_id, os.environ.get("RAZORPAY_KEY_SECRET", "").strip(),
                   os.environ.get("RAZORPAYX_ACCOUNT_NUMBER", "").strip(),
                   scope=scope, transport=transport)

    def settle(self, *, reference: str, debit: str, credit: str, amount_usd: float,
               payee: str = "", account: str = "", invoice: str = "",
               action: str = "") -> dict:
        with self._lock:
            done = self._settled.get(reference)
        if done is not None:
            return done
        purpose, contact_type = PURPOSES.get(action, ("payout", "vendor"))
        name = (re.sub(r"[^A-Za-z0-9 .\-_/()]", "", payee).strip() or "Demo payee")[:50]
        if len(name) < 4:
            name = f"Payee {name}"
        unique = f"{self._scope}-{reference}" if self._scope else reference
        body = {
            "account_number": self._account_number,
            "amount": int(round(amount_usd * 100)), "currency": "INR",
            "mode": "IMPS", "purpose": purpose, "queue_if_low_balance": True,
            "reference_id": unique[:40],
            "narration": re.sub(r"[^A-Za-z0-9 ]", "", f"Demo {invoice}")[:30],
            "fund_account": {
                "account_type": "bank_account",
                "bank_account": {"name": name, "ifsc": self._ifsc,
                                 "account_number": (account or "").rjust(5, "0")},
                "contact": {"name": name, "type": contact_type}},
        }
        request = urllib.request.Request(
            self.URL, method="POST", data=json.dumps(body).encode(),
            headers={"Authorization": self._auth, "Content-Type": "application/json",
                     "X-Payout-Idempotency": unique[:36]})
        base = {"rail": self.name, "mode": self.mode, "reference": reference}
        try:
            status, data = self._transport(request, self._timeout)
        except Exception as exc:
            # No answer is not a no. The payout may exist, so it stays counted
            # against every limit and the invoice stays spent.
            return {**base, "ok": False, "status": "unknown",
                    "error": f"no answer from the payment provider ({type(exc).__name__})"}
        if status in (200, 201) and str(data.get("id", "")).startswith("pout_"):
            result = {**base, "ok": True, "payment_id": data["id"],
                      "status": data.get("status", "processing"), "amount": amount_usd,
                      "account": account, "payee": payee, "at": time.time()}
            with self._lock:
                self._settled[reference] = result
            return result
        error = data.get("error") if isinstance(data.get("error"), dict) else {}
        return {**base, "ok": False,
                "status": "unknown" if status >= 500 else "refused",
                "error": str(error.get("description") or f"provider answered {status}")[:200]}

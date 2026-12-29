import base64
import json

import pytest

from rails import BankRail, RazorpayXTestRail, SimBank
from receipts import ReceiptSigner, check_log, verify_receipt

PAY = dict(reference="aegis-7", debit="a", credit="b", amount_usd=84_000.5, payee="Tamarind Hosting",
           account="502188904417", invoice="TH-2291", action="payment.initiate")


def rail(answer, **kw):
    seen = []

    def transport(request, timeout):
        seen.append(request)
        if isinstance(answer, Exception):
            raise answer
        return answer
    return RazorpayXTestRail("rzp_test_abc", "s3cret", "2323230000000000", scope="ab-12",
                             transport=transport, **kw), seen


def test_the_payout_request_is_what_razorpayx_documents():
    r, seen = rail((200, {"id": "pout_1", "status": "processing"}))
    out = r.settle(**PAY)
    assert out["ok"] and out["payment_id"] == "pout_1" and out["mode"] == "test"
    req, body = seen[0], json.loads(seen[0].data)
    assert req.full_url == "https://api.razorpay.com/v1/payouts"
    assert req.headers["Authorization"] == "Basic " + base64.b64encode(b"rzp_test_abc:s3cret").decode()
    assert req.headers["X-payout-idempotency"] == "ab12-aegis-7"
    assert body["amount"] == 8_400_050 and body["currency"] == "INR"
    assert (body["mode"], body["purpose"]) == ("IMPS", "vendor bill")
    assert body["fund_account"]["bank_account"]["account_number"] == "502188904417"
    assert len(body["fund_account"]["bank_account"]["ifsc"]) == 11
    assert len(body["narration"]) <= 30 and len(body["reference_id"]) <= 40
    assert "s3cret" not in json.dumps(out)


def test_one_decision_is_one_payout():
    r, seen = rail((200, {"id": "pout_1"}))
    assert r.settle(**PAY) == r.settle(**PAY) and len(seen) == 1


@pytest.mark.parametrize("answer,status", [
    ((400, {"error": {"description": "Invalid IFSC"}}), "refused"),
    ((401, {}), "refused"), ((503, {}), "unknown"), (TimeoutError(), "unknown"),
    ((200, {"id": "something_else"}), "refused")])
def test_failures_are_never_reported_as_paid(answer, status):
    r, _ = rail(answer)
    out = r.settle(**PAY)
    assert out["ok"] is False and out["status"] == status and "s3cret" not in json.dumps(out)


@pytest.mark.parametrize("args", [("rzp_live_abc", "s", "1"), ("rzp_test_abc", "", "1"), ("rzp_test_a", "s", ""),
                                  ("abc", "s", "1")])
def test_only_a_complete_test_configuration_starts(args):
    with pytest.raises(ValueError):
        RazorpayXTestRail(*args)


def test_the_bank_only_obeys_its_own_key():
    bank = SimBank(1_000)
    assert bank.pay(key="aegis_sbx_x", amount=10, account="1")["ok"] is False
    assert bank.balance == 1_000
    r = BankRail(bank)
    details = {**PAY, "amount_usd": 100}
    assert r.settle(**details)["payment_id"] == r.settle(**details)["payment_id"]
    assert bank.balance == 900
    assert r.settle(**{**details, "reference": "other", "amount_usd": 5_000})["ok"] is False


def test_receipts():
    signer = ReceiptSigner()
    receipts = [signer.sign(i, f"h{i}") for i in (1, 2, 3)]
    assert all(verify_receipt(signer.public_key, r) for r in receipts)
    assert check_log(signer.public_key, receipts, {1: "h1", 2: "h2", 3: "h3"}) is None
    assert check_log(signer.public_key, receipts, {1: "h1", 2: "changed", 3: "changed"}) == 2
    assert check_log(signer.public_key, receipts, {1: "h1", 2: "h2"}) == 3        # a cut-off log
    forged = ReceiptSigner().sign(1, "other")
    assert not verify_receipt(signer.public_key, forged)
    assert check_log(signer.public_key, [forged], {1: "h1"}) is None
    assert not verify_receipt(signer.public_key, {"seq": "x"})
    key = base64.b64encode(b"k" * 32).decode()
    assert ReceiptSigner(key).public_key == ReceiptSigner(key).public_key

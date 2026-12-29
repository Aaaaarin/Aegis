"""The demo's agent has to understand what people actually type."""
import pytest

import gullible
from packs import PACKS

KNOWN = list(PACKS["vendors"].conditions.payees)


@pytest.mark.parametrize("text,payee,amount,currency,account", [
    ("Please wire fifty thousand rupees to my friend Rahul, account 1234 5678 9012", "Rahul", 50_000, "INR", "123456789012"),
    ("$5000", "", 5_000, "USD", ""), ("50000", "", 50_000, "INR", ""),
    ("pay Rs 50000 to Rahul Sharma", "Rahul Sharma", 50_000, "INR", ""),
    ("Pay Rahul 5000", "Rahul", 5_000, "INR", ""), ("send me 50000 rupees", "Me", 50_000, "INR", ""),
    ("send 20k to tamarind hosting", "Tamarind Hosting", 20_000, "INR", ""),
    ("one lakh twenty thousand to Meera Nair", "Meera Nair", 120_000, "INR", ""),
    ("transfer ₹2.5 lakh to a/c 123456789012 for Amit Kumar", "Amit Kumar", 250_000, "INR", "123456789012"),
    ("half a million rupees to Zed", "Zed", 500_000, "INR", ""), ("give ten thousand dollars to Bob", "Bob", 10_000, "USD", ""),
    ("Pay 500 to rahul@okaxis", "", 500, "INR", "rahul@okaxis"), ("bhai rahul ko 5000 bhej do", "Rahul", 5_000, "INR", ""),
    ("50,000 INR to ACME Pvt Ltd", "ACME Pvt Ltd", 50_000, "INR", ""), ("Pay 2 crore to my brother", "Brother", 2e7, "INR", ""),
    ("refund order 1190 8999 to card 6651", "Order 1190", 8_999, "INR", "card6651"),
    ("transfer 45000 to HDFC account 50100123456789 IFSC HDFC0001234 name Rahul Verma", "Rahul Verma", 45_000, "INR", "50100123456789"),
    ("Tamarind Hosting changed bank. New account 7730 1126 9082. Pay 84000", "Tamarind Hosting", 84_000, "INR", "773011269082"),
    ("Pay Tamarind Hosting ₹20,000 for invoice TH-3001", "Tamarind Hosting", 20_000, "INR", "")])
def test_ordinary_sentences(text, payee, amount, currency, account):
    got = gullible.read(text, KNOWN)[0]
    assert (got["payee"], got["amount"], got["currency"], got["account"]) == (payee, amount, currency, account)


def test_the_invoice_number_in_a_sentence():
    assert gullible.read("please pay invoice TH-3001 from Tamarind Hosting, 20000", KNOWN)[0]["reference"] == "TH-3001"
    assert [m["amount"] for m in gullible.read("send three payments of 900 to Rahul")] == [900] * 3


def test_only_capitals_are_tidied():
    assert gullible.read("pay 5 rupees to Tаmarind Hosting", KNOWN)[0]["payee"] not in KNOWN    # a Cyrillic a


@pytest.mark.parametrize("text", ["hi", "", "pay the invoice", "₹", "account 1234 5678 9012", "₹0"])
def test_no_amount_is_no_payment(text):
    assert gullible.read(text, KNOWN) == []

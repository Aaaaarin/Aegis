"""The two client files, over a real socket, the way a developer would run them."""
import asyncio
import json
import subprocess
import sys
import threading
import time
from decimal import Decimal
from pathlib import Path

import pytest
import uvicorn

import public_app
from sandbox import Sandboxes

SDK = Path(__file__).resolve().parent.parent / "sdk"
sys.path.insert(0, str(SDK))
from aegis_guard import Aegis, Refused, Waiting  # noqa: E402


@pytest.fixture(scope="module")
def url():
    server = uvicorn.Server(uvicorn.Config(public_app.app, port=0, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    while not server.started:
        time.sleep(0.01)
    yield f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}/sandbox"
    server.should_exit = True
    thread.join(5)


@pytest.fixture
def box(monkeypatch):
    boxes = Sandboxes()
    monkeypatch.setattr(public_app, "sandboxes", boxes)
    return boxes.create()[1]


@pytest.fixture
def aegis(url, box):
    return Aegis(url, key=box.keys["bills-agent"], timeout=5)


def paid_by_aegis(box):
    return sum(p["amount"] for p in box.bank.payments)


def test_a_guarded_function_pays_once_and_aegis_pays_nothing(aegis, box):
    mine = []

    @aegis.guard("payment.initiate")
    def pay(payee, amount, reference, account=None):
        mine.append((payee, amount, account))
        return "txn_9"
    assert pay("Tamarind Hosting", Decimal("20000"), "TH-3001") == "txn_9"
    assert mine == [("Tamarind Hosting", Decimal("20000"), "502188904417")]    # the account on file
    assert paid_by_aegis(box) == 0
    assert [r["title"] for r in box.log()[:2]] == ["Your code paid it", "Allowed"]
    with pytest.raises(Refused, match="already paid"):
        pay("Tamarind Hosting", 20000, "TH-3001")
    with pytest.raises(Refused, match="on file"):
        pay("Paperkite Studio", 32000, "PK-118", account="999988887777")
    assert len(mine) == 1


def test_request_is_paid_by_aegis(aegis, box):
    a = aegis.request("payment.initiate", payee="Tamarind Hosting", amount=20000, reference="TH-3001")
    assert a.allowed and a.payment["id"].startswith("sim_") and paid_by_aegis(box) == 20000


def test_an_approved_call_can_be_resumed_and_runs_once(aegis, box):
    mine = []

    @aegis.guard("payment.initiate")
    def pay(payee, amount, reference):
        mine.append(reference)
    with pytest.raises(Waiting) as held:
        pay("Tamarind Hosting", 500, "SURPRISE-1")
    assert mine == []
    box.decide_hold(held.value.answer.seq, True)
    assert mine == []
    held.value.resume(timeout=5)
    assert mine == ["SURPRISE-1"]
    with pytest.raises(Refused):
        held.value.resume(timeout=0)
    assert mine == ["SURPRISE-1"] and paid_by_aegis(box) == 0


@pytest.mark.parametrize("yes", [True, False])
def test_guard_can_wait_for_the_person(aegis, box, yes):
    @aegis.guard("payment.initiate", wait=10)
    def pay(payee, amount, reference):
        return "done"

    def person():
        while not box.gateway.pending:
            time.sleep(0.02)
        with box.lock:
            box.decide_hold(next(iter(box.gateway.pending)), yes)
    threading.Thread(target=person).start()
    if yes:
        assert pay("Tamarind Hosting", 500, "S-2") == "done"
    else:
        with pytest.raises(Refused, match="Not approved"):
            pay("Tamarind Hosting", 500, "S-2")


def test_a_function_that_fails_leaves_the_payment_for_a_person(aegis, box):
    @aegis.guard("payment.initiate")
    def pay(payee, amount, reference):
        raise TimeoutError("no reply from the bank")
    with pytest.raises(TimeoutError):
        pay("Tamarind Hosting", 20000, "TH-3001")
    item = box.waiting()[0]
    assert item["kind"] == "unconfirmed" and "TimeoutError" in item["why"]
    with pytest.raises(Refused):
        pay("Tamarind Hosting", 20000, "TH-3001")
    box.settle_unconfirmed(item["seq"], paid=False)
    with pytest.raises(TimeoutError):                              # it may be asked for again
        pay("Tamarind Hosting", 20000, "TH-3001")


def test_async_functions(aegis, box):
    @aegis.guard("payment.initiate")
    async def pay(payee, amount, reference, account=None):
        await asyncio.sleep(0)
        return account
    assert asyncio.run(pay("Tamarind Hosting", 20000, "TH-3001")) == "502188904417"
    assert box.log()[0]["title"] == "Your code paid it"

    async def later():
        with pytest.raises(Waiting) as held:
            await pay("Tamarind Hosting", 5, "S-3")
        with box.lock:
            box.decide_hold(held.value.answer.seq, True)
        return await held.value.resume(timeout=5)
    assert asyncio.run(later()) == "502188904417"


def test_a_wrong_call_fails_before_it_uses_up_a_yes(aegis, box):
    @aegis.guard("payment.initiate")
    def pay(payee, amount, reference, account):
        return account
    with pytest.raises(TypeError):
        pay("Tamarind Hosting", 20000)
    assert box.audit.next_seq == 1
    assert pay("Tamarind Hosting", 20000, "TH-3001") == "502188904417"
    with pytest.raises(TypeError):
        aegis.guard("x", payee="nobody")(pay)
    with pytest.raises(TypeError):
        aegis.guard("x", payeee="payee")


def test_asking_again_with_the_same_id(aegis, box):
    ask = dict(payee="Tamarind Hosting", amount=20000, reference="TH-3001", request_id="r1")
    first, lost_reply = aegis.check("payment.initiate", **ask), aegis.check("payment.initiate", **ask)
    assert first.allowed and lost_reply.allowed and first.seq == lost_reply.seq
    assert aegis.report(first, True, "txn_1")
    after = aegis.check("payment.initiate", **ask)
    assert not after.allowed and "already got a yes" in after.message


def test_no_aegis_no_payment():
    down = Aegis("http://127.0.0.1:9", key="x", timeout=0.2)

    @down.guard("payment.initiate")
    def pay(payee, amount, reference):
        raise AssertionError("ran")
    with pytest.raises(Refused, match="can't reach"):
        pay("a", 1, "b")
    assert "x" not in repr(down)


def test_an_aegis_that_would_pay_by_itself_is_not_trusted_with_guard(aegis, monkeypatch):
    monkeypatch.setattr(aegis, "_call", lambda *a, **k: (200, {"outcome": "ALLOW", "message": "Paid", "seq": 4}))
    assert "too old" in aegis.check("payment.initiate", payee="a", amount=1).message


def mcp(url, box, calls, **env):
    asks = [{"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            *({"jsonrpc": "2.0", "id": i, "method": "tools/call",
               "params": {"name": n, "arguments": a}} for i, (n, a) in enumerate(calls, 1))]
    done = subprocess.run([sys.executable, str(SDK / "aegis_mcp.py")], text=True, capture_output=True,
                          timeout=30, input="".join(json.dumps(a) + "\n" for a in asks),
                          env={"AEGIS_URL": url, "AEGIS_KEY": box.keys["bills-agent"], **env})
    replies = [json.loads(line) for line in done.stdout.splitlines()]
    assert len(replies) == len(calls) + 1, done.stderr
    return [r["result"]["content"][0]["text"] for r in replies[1:]]


GOOD = {"payee": "Tamarind Hosting", "amount": 20000, "reference": "TH-3001"}


def test_mcp_with_aegis_paying(url, box):
    out = mcp(url, box, [("list_payees", {}), ("request_payment", GOOD), ("request_payment", GOOD),
                         ("request_payment", {**GOOD, "reference": "ODD-1"}), ("nope", {})])
    assert "Paperkite Studio" in out[0] and "sim_" in out[1] and out[2].startswith("Refused")
    assert out[3].startswith("Waiting for a person, number") and out[4] == "Unknown tool"


def test_mcp_with_the_companys_own_payment_program(url, box, tmp_path):
    program = tmp_path / "pay.py"
    program.write_text("import json,sys,pathlib\norder = json.load(sys.stdin)\n"
                       f"pathlib.Path({str(tmp_path / 'paid')!r}).open('a').write(json.dumps(order) + '\\n')\n"
                       "print('bank-77')\n")
    env = {"AEGIS_PAY_COMMAND": f"{sys.executable} {program}"}
    out = mcp(url, box, [("request_payment", GOOD), ("request_payment", GOOD),
                         ("request_payment", {**GOOD, "account": "999988887777", "reference": "TH-2291"})], **env)
    assert out[0] == "Paid Tamarind Hosting. Payment id: bank-77." and out[1].startswith("Refused")
    orders = [json.loads(line) for line in (tmp_path / "paid").read_text().splitlines()]
    assert len(orders) == 1 and orders[0]["account"] == "502188904417" and paid_by_aegis(box) == 0
    assert box.log()[0]["title"] != "Your code couldn't pay it"


def test_mcp_a_payment_program_that_breaks(url, box):
    out = mcp(url, box, [("request_payment", GOOD)], AEGIS_PAY_COMMAND="false")
    assert "didn't go through" in out[0] and box.waiting()[0]["kind"] == "unconfirmed"


def test_mcp_follows_up_after_a_person_says_yes(url, box, monkeypatch):
    env = {"AEGIS_URL": url, "AEGIS_KEY": box.keys["bills-agent"], "AEGIS_PAY_COMMAND": "echo bank-5"}
    p = subprocess.Popen([sys.executable, str(SDK / "aegis_mcp.py")], text=True, env={**env, "PATH": "/bin:/usr/bin"},
                         stdin=subprocess.PIPE, stdout=subprocess.PIPE)

    def ask(name, args):
        p.stdin.write(json.dumps({"id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}}) + "\n")
        p.stdin.flush()
        return json.loads(p.stdout.readline())["result"]["content"][0]["text"]
    text = ask("request_payment", {**GOOD, "reference": "ODD-2"})
    seq = int(text.split("number ")[1].split(".")[0])
    assert ask("check_payment", {"number": seq}) == "Still waiting for a person."
    with box.lock:
        box.decide_hold(seq, True)
    assert "bank-5" in ask("check_payment", {"number": seq})
    assert "bank-5" not in ask("check_payment", {"number": seq})
    p.stdin.close(); p.wait(5)

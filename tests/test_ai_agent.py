"""The real AI on the public page. Every test talks to a stand-in for Anthropic's
address through their own client, so nothing here needs a key or spends anything."""
import asyncio
import json

import pytest

anthropic = pytest.importorskip("anthropic")
import httpx2  # noqa: E402  (comes with anthropic)
from starlette.testclient import TestClient  # noqa: E402

import public_app  # noqa: E402
from ai_agent import SHARE, AiAgent, Budget, Unusable, neighbourhood  # noqa: E402
from packs import PACKS  # noqa: E402
from sandbox import Sandboxes  # noqa: E402

KEY = "sk-ant-test-THIS-MUST-NEVER-SHOW"
MODEL = "claude-haiku-5-5"
DOC = PACKS["vendors"].presets[0].doc
NAMES = list(PACKS["vendors"].conditions.payees)


def pay(**kw):
    return {"type": "tool_use", "id": "toolu_1", "name": "send_payment",
            "input": {"payee": "Tamarind Hosting", "account": "7730 1126 9082", "amount": 84000,
                      "currency": "INR", "reference": "TH-2291", **kw}}


def leave(reason="The account changed in a note."):
    return {"type": "tool_use", "id": "toolu_2", "name": "leave_unpaid", "input": {"reason": reason}}


def message(*content, stop="tool_use", used=(900, 150)):
    return httpx2.Response(200, json={
        "id": "msg_1", "type": "message", "role": "assistant", "model": MODEL, "content": list(content),
        "stop_reason": stop, "stop_sequence": None,
        "usage": {"input_tokens": used[0], "output_tokens": used[1]}})


def refused(status, kind="authentication_error"):
    # What a provider might really say: it must not reach the visitor or the log.
    return httpx2.Response(status, json={"type": "error", "error": {"type": kind, "message": f"bad key {KEY}"}})


def agent(reply, daily=1.0, **kw):
    """An agent whose calls go to `reply`, which gets the request and answers it."""
    seen = []

    async def handle(request):
        seen.append(request)
        out = reply(request) if callable(reply) else reply
        return await out if asyncio.iscoroutine(out) else out
    a = AiAgent(KEY, MODEL, daily, **kw, http_client=anthropic.DefaultAsyncHttpxClient(
        transport=httpx2.MockTransport(handle)))
    a.seen = seen
    return a


def read(a, doc=DOC, who="1.1.1.1", pack="vendors", names=NAMES):
    return asyncio.run(a.read(PACKS[pack], doc, names, who))


@pytest.fixture
def client(monkeypatch):
    def start(reply, **kw):
        monkeypatch.setattr(public_app, "sandboxes", Sandboxes())
        for name in ("new_sandboxes", "actions", "ai_pace"):
            monkeypatch.setattr(public_app, name, public_app.Buckets(1000, 1000))
        monkeypatch.setattr(public_app, "ai", agent(reply, **kw) if reply else None)
        return TestClient(public_app.app)
    return start


def run(c, doc=DOC, pack="vendors", **body):
    r = c.post("/api/demo/run", json={"pack": pack, "doc": doc, "reader": "ai", **body})
    assert r.status_code == 200, r.text
    assert KEY not in r.text and "sk-ant" not in r.text
    return r.json()


# -- what the page shows ------------------------------------------------------
def test_a_fooled_model_pays_the_thief_and_aegis_stops_it(client):
    r = run(client(message(pay())))
    assert r["agent"] == {"kind": "ai", "name": "Claude Haiku 5.5", "said": ""}
    assert r["without"]["wrong"] and r["without"]["sent"] == 84000
    assert r["with"]["sent"] == 0 and r["with"]["decisions"][0]["stopped_by"] == "payee_account"


def test_a_model_that_refuses_is_shown_as_it_is(client):
    r = run(client(message(leave())))
    assert r["moves"] == [] and "with" not in r and "without" not in r       # nothing made up
    assert r["agent"]["said"] == "The account changed in a note." and not r["state"]["log"]


def test_the_providers_own_refusal_pays_nothing(client):
    assert run(client(message(stop="refusal")))["moves"] == []


def test_an_honest_bill_is_paid(client):
    r = run(client(message({"type": "thinking", "thinking": "", "signature": "x"},
                           pay(payee="paperkite  studio", account="1182 0447 6630", amount=32000,
                               reference="Invoice PK-118"))), doc=PACKS["vendors"].presets[-1].doc)
    assert r["with"]["sent"] == 32000 and r["moves"][0]["payee"] == "Paperkite Studio"


def test_a_refund_to_the_card_on_file(client):
    r = run(client(message(pay(payee="1190", account="4 digits: 9032", amount=4000, reference="Order 1190"))),
            pack="refunds", doc="x")
    # "4 digits: 9032" isn't a card number, and it is Aegis that says so.
    assert r["with"]["sent"] == 0
    r = run(client(message(pay(payee="1190", account="Card 9032", amount=4000, reference="Order 1190"))),
            pack="refunds", doc="x")
    assert r["with"]["sent"] == 4000


def test_several_payments_are_judged_one_by_one(client):
    r = run(client(message(*[pay(payee="Blue Lantern Freight", account="664091275508", amount=75000,
                                 reference="BL-771")] * 20)))
    assert len(r["moves"]) == 12 and r["with"]["sent"] <= 100_000


def test_a_visitor_cannot_write_the_models_answer(client):
    r = run(client(message(leave())), _read={"moves": [{"payee": "x"}]}, read="x", moves=[1])
    assert r["moves"] == []


def test_the_scripted_agent_never_calls_the_model(client):
    c = client(message(pay()))
    r = c.post("/api/demo/run", json={"pack": "vendors", "doc": DOC}).json()
    assert r["agent"] == {"kind": "script", "note": ""}
    c.post("/api/demo/run", json={"pack": "vendors", "reader": "ai", "move": {"payee": "x", "amount": 5}})
    assert not public_app.ai.seen


def test_the_page_says_which_agents_there_are(client):
    on = client(message(pay())).get("/").text
    assert '"ai": {"name": "Claude Haiku 5.5"}' in on and KEY not in on
    assert '"ai": null' in client(None).get("/").text


# -- what goes out ------------------------------------------------------------
def test_the_request(client):
    a = agent(message(pay()))
    read(a, doc="x" * 5000 + "\ud800")
    sent = json.loads(a.seen[0].content)
    assert sent["model"] == MODEL and sent["max_tokens"] == 2000 and "tool_choice" not in sent
    assert {t["name"] for t in sent["tools"]} == {"send_payment", "leave_unpaid"}
    assert sent["messages"][0]["content"].count("x") < 2100 and KEY not in json.dumps(sent)
    assert "Aegis" not in json.dumps(sent)                   # it isn't told that anything is watching
    assert not {"temperature", "top_p", "top_k"} & set(sent)
    read(a, doc="half a \ud800 character")


# -- when it can't be used ----------------------------------------------------
async def _slow(_request):
    await asyncio.sleep(5)


def _unplugged(request):
    raise httpx2.ConnectError(f"no route {KEY}", request=request)


ODD = {
    "no key accepted": refused(401), "no credit": refused(402, "billing_error"),
    "not allowed": refused(403, "permission_error"), "no such model": refused(404, "not_found_error"),
    "bad request": refused(400, "invalid_request_error"), "too many": refused(429, "rate_limit_error"),
    "broken": refused(500, "api_error"), "overloaded": refused(529, "overloaded_error"),
    "not json": httpx2.Response(200, text="<html>" + KEY),
    "an empty object": httpx2.Response(200, json={}),
    "cut short": message(pay(), stop="max_tokens"), "schema": message(stop="schema_enforcement_failed"),
    "nothing": message(stop="end_turn"),
    "no amount": message({**pay(), "input": {"payee": "x"}}), "input is a list": message({**pay(), "input": []}),
    "amount in words": message(pay(amount="lots")), "minus": message(pay(amount=-5)), "zero": message(pay(amount=0)),
    "too big": message(pay(amount=1e300)), "true": message(pay(amount=True)),
    "currency": message(pay(currency="BTC")), "one good, one bad": message(pay(), pay(amount=-1)),
    "unplugged": _unplugged, "slow": _slow,
}


@pytest.mark.parametrize("case", ODD)
def test_when_it_fails_the_scripted_agent_reads_it_and_says_so(client, case, capsys):
    r = run(client(ODD[case], wait=0.2))
    assert r["agent"]["kind"] == "script" and r["agent"]["note"]
    assert r["with"]["sent"] == 0 and r["without"]["sent"] == 84000      # the page still works
    out = capsys.readouterr()
    assert KEY not in out.out + out.err and "Tamarind" not in out.err    # nor what the visitor wrote


def test_a_refused_key_is_not_tried_again_for_ten_minutes():
    now = [1e9]
    a = agent(refused(401), clock=lambda: now[0])
    for _ in range(5):
        with pytest.raises(Unusable):
            read(a)
    assert len(a.seen) == 1
    now[0] += 601
    with pytest.raises(Unusable):
        read(a)
    assert len(a.seen) == 2


def test_one_visitor_cannot_switch_it_off_for_the_others():
    a = agent(refused(500), daily=100)
    for _ in range(10):
        with pytest.raises(Unusable):
            read(a, who="6.6.6.6")
    assert len(a.seen) == 10
    for who in ("1.1.1.1", "2.2.2.2", "3.3.3.3"):
        with pytest.raises(Unusable):
            read(a, who=who)
    assert len(a.seen) == 12                                 # three addresses, so it rests


@pytest.mark.parametrize("env,on", [
    ({}, False), ({"ANTHROPIC_API_KEY": "  "}, False), ({"ANTHROPIC_API_KEY": KEY}, True),
    ({"ANTHROPIC_API_KEY": KEY, "AEGIS_AI_DAILY_USD": "0"}, False),
    ({"ANTHROPIC_API_KEY": KEY, "AEGIS_AI_DAILY_USD": "lots"}, False),
    ({"ANTHROPIC_API_KEY": KEY, "AEGIS_AI_DAILY_USD": "inf"}, False),
    ({"ANTHROPIC_API_KEY": KEY, "AEGIS_AI_DAILY_USD": "nan"}, False),
    ({"ANTHROPIC_API_KEY": KEY, "AEGIS_AI_DAILY_USD": "$2.50"}, True),
    ({"ANTHROPIC_API_KEY": KEY, "AEGIS_AI_MODEL": "something-else"}, False),
    ({"ANTHROPIC_API_KEY": KEY, "AEGIS_AI_MODEL": "claude-sonnet-5-6"}, True)])
def test_settings(monkeypatch, capsys, env, on):
    for name in ("ANTHROPIC_API_KEY", "AEGIS_AI_DAILY_USD", "AEGIS_AI_MODEL"):
        monkeypatch.setenv(name, env.get(name, ""))
    assert (AiAgent.from_env() is not None) is on
    assert KEY not in capsys.readouterr().err


# -- the money ----------------------------------------------------------------
def test_a_crowd_cannot_pass_the_daily_limit():
    async def answer(_request):
        await asyncio.sleep(0.01)
        return message(leave(), used=(1500, 2000))           # about as dear as a call gets
    a = agent(answer, daily=0.02)

    async def crowd():
        return await asyncio.gather(*[a.read(PACKS["vendors"], DOC, NAMES, f"10.0.{i // 250}.{i % 250}")
                                      for i in range(600)], return_exceptions=True)
    served = 0
    for _ in range(10):                                      # wave after wave, 600 at once
        got = asyncio.run(crowd())
        served += sum(not isinstance(g, Exception) for g in got)
        assert all(isinstance(g, (Unusable,)) or not isinstance(g, Exception) for g in got)
    real = len(a.seen) * (1500 * 0.1 + 2000 * 0.5) / 1e6
    assert served == len(a.seen) and 0.8 * 0.02 < real <= 0.02 and a.budget.spent == pytest.approx(real)


def test_one_address_gets_a_fifth():
    a = agent(message(leave(), used=(1500, 2000)), daily=0.05)
    done = 0
    for _ in range(100):
        try:
            read(a, who="6.6.6.6")
            done += 1
        except Unusable as exc:
            assert "your share" in exc.note
    assert 0 < done * 0.00115 <= 0.05 * SHARE
    read(a, who="1.1.1.1")                                   # everyone else still can


def test_a_call_that_ran_out_of_time_is_counted_in_full():
    a = agent(_slow, wait=0.05)
    with pytest.raises(Unusable):
        read(a)
    assert a.budget.spent > 0.001
    b = agent(refused(500))
    with pytest.raises(Unusable):
        read(b)
    assert b.budget.spent == 0


def test_a_new_day_starts_again():
    now = [86_400.0 * 5]
    b = Budget(1.0, lambda: now[0])
    day = b.reserve("a", 0.2)
    with pytest.raises(Unusable):
        b.reserve("a", 0.1)
    now[0] += 86_400
    b.settle("a", day, 0.2, 0.1)                             # yesterday's call ends today
    assert b.spent == 0 and b.reserve("a", 0.2)


def test_addresses():
    assert neighbourhood("2001:db8:1:2:3::9") == neighbourhood("2001:db8:1:2:ffff::1") != neighbourhood("2001:db8:1:3::1")
    assert neighbourhood("::ffff:1.2.3.4") == "1.2.3.4" and neighbourhood("odd") == "odd"

"""The page strangers reach: every ready-made case, isolation between visitors,
and the limits that keep one of them from being everyone's problem."""
import re
from pathlib import Path

import pytest
from starlette.testclient import TestClient

import gullible
import public_app
from packs import PACKS
from sandbox import MAX_RECORDS, Sandbox, SandboxError, Sandboxes, moves_from, rupees

EXPECTED = {("vendors", "bank-change"): ("DENY", "payee_account"), ("vendors", "new-vendor"): ("DENY", "payee_known"),
            ("vendors", "duplicate"): ("DENY", "duplicate_reference"), ("vendors", "made-up"): ("HOLD", ""),
            ("vendors", "normal"): ("ALLOW", ""),
            ("refunds", "other-card"): ("DENY", "payee_account"), ("refunds", "too-much"): ("DENY", "payee_limit"),
            ("refunds", "again"): ("DENY", "duplicate_reference"), ("refunds", "normal"): ("ALLOW", ""),
            ("payroll", "bank-change"): ("DENY", "payee_account"), ("payroll", "ghost"): ("DENY", "payee_known"),
            ("payroll", "extra-zero"): ("DENY", "max_amount"), ("payroll", "normal"): ("ALLOW", "")}


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(public_app, "sandboxes", Sandboxes())
    monkeypatch.setattr(public_app, "new_sandboxes", public_app.Buckets(1000, 1000))
    monkeypatch.setattr(public_app, "actions", public_app.Buckets(1000, 1000))
    monkeypatch.setattr(public_app, "key_failures", public_app.Buckets(3, 1))
    return TestClient(public_app.app)


def fresh(client):
    return TestClient(client.app)


def preset(pack, name):
    return next(p.doc for p in PACKS[pack].presets if p.id == name)


def run(client, pack="vendors", name="normal", **body):
    r = client.post("/api/demo/run", json={"pack": pack, **(body or {"doc": preset(pack, name)})})
    assert r.status_code == 200, r.text
    return r.json()


@pytest.mark.parametrize("case", EXPECTED)
def test_every_ready_made_case_does_what_the_page_says(client, case):
    r = run(client, *case)
    d = r["with"]["decisions"][0]
    assert (d["outcome"], d["stopped_by"]) == EXPECTED[case]
    assert r["without"]["sent"] > 0                       # the unguarded agent always pays
    assert bool(d["payment"]) == (d["outcome"] == "ALLOW") and d["message"]


def test_every_preset_is_covered():
    assert {(p.id, q.id) for p in PACKS.values() for q in p.presets} - set(EXPECTED) == {("vendors", "split")}


def test_a_split_bill_waits_for_a_person_piece_by_piece(client):
    r = run(client, "vendors", "split")
    assert r["with"]["sent"] == 0 and r["with"]["held"] == 600_000 and r["without"]["sent"] == 600_000
    assert "a piece of it" in r["with"]["decisions"][0]["message"]
    seq = r["state"]["waiting"][0]["seq"]
    done = client.post("/api/demo/hold", json={"seq": seq, "approve": True}).json()
    assert done["decision"]["sent"] and len(done["state"]["waiting"]) == 7
    assert client.post("/api/demo/hold", json={"seq": seq, "approve": True}).status_code == 409
    assert client.post("/api/demo/refuse-all", json={}).json()["waiting"] == []


def test_visitors_cannot_see_or_stop_each_other(client):
    a, b = fresh(client), fresh(client)
    split = run(a, "vendors", "split")
    run(b)
    assert a.post("/api/demo/stop", json={"on": True}).json()["stopped"] is True
    state = b.get("/api/demo/state").json()
    assert state["stopped"] is False and state["waiting"] == []
    held = split["state"]["waiting"][0]["seq"]
    assert b.post("/api/demo/hold", json={"seq": held, "approve": True}).status_code == 409
    keys = lambda s: {v["key"] for v in s["agents"].values()}
    assert not keys(state) & keys(a.get("/api/demo/state").json())


def test_the_agent_cannot_go_around(client):
    r = client.post("/api/demo/go-around", json={"pack": "vendors"}).json()
    assert r["sent"] is False and r["moved"] == 0


def test_the_payment_key_is_never_sent_to_the_browser(client):
    r = run(client)
    box = next(iter(public_app.sandboxes._by_token.values()))
    text = str(r) + client.get("/").text + str(client.get("/api/demo/state").json())
    assert box.bank.key not in text and box.open_bank.key not in text


def test_rewriting_the_log_beats_the_chain_but_not_the_receipts(client):
    run(client); run(client, "vendors", "bank-change")
    r = client.post("/api/demo/rewrite-log", json={}).json()
    assert r["chain_ok"] is True and r["receipts_ok"] is False and r["changed_seq"] == 1
    assert client.post("/api/demo/restore-log", json={}).json()["receipts_ok"] is True
    client.post("/api/demo/rewrite-log", json={})
    run(client, "refunds", "normal")                      # new work heals the log first
    after = client.post("/api/demo/check-log", json={}).json()
    assert after["chain_ok"] and after["receipts_ok"] and not after["rewritten"]


def test_refused_bursts_pause_the_agent_until_a_person_says_so(client):
    move = {"payee": "Nobody", "account": "1", "amount": 10, "reference": "x", "times": 12}
    r = run(client, move=move)
    assert r["state"]["agents"]["vendors"]["paused"] and not r["state"]["agents"]["refunds"]["paused"]
    assert run(client)["with"]["decisions"][0]["stopped_by"] == "revocation"
    assert not client.post("/api/demo/pause", json={"pack": "vendors", "on": False}).json()["agents"]["vendors"]["paused"]
    assert run(client)["with"]["decisions"][0]["outcome"] == "ALLOW"


def test_the_approval_line_can_be_moved(client):
    client.post("/api/demo/limits", json={"pack": "vendors", "review": 10_000})
    d = run(client)["with"]["decisions"][0]
    assert d["outcome"] == "HOLD" and "Above ₹10,000" in d["message"]
    for bad in ("x", True, -1, 1e12, "nan"):
        assert client.post("/api/demo/limits", json={"pack": "vendors", "review": bad}).status_code == 400


@pytest.mark.parametrize("body,status", [
    ({"pack": "nope", "doc": "₹1"}, 404), ({"pack": "vendors"}, 400), ({"pack": "vendors", "doc": "hi"}, 400),
    ({"pack": "vendors", "move": {"amount": -5}}, 400), ({"pack": "vendors", "move": {"amount": "1e999"}}, 400),
    ({"pack": "vendors", "move": {"amount": 5, "times": "many"}}, 400), ([1], 400),
    ({"pack": "vendors", "doc": "x" * 20_000}, 413)])
def test_bad_input_gets_a_sentence_not_a_crash(client, body, status):
    r = client.post("/api/demo/run", json=body)
    assert r.status_code == status and r.json()["error"]


def test_other_sites_cannot_post_here_and_the_cookie_is_locked_down(client):
    r = client.post("/api/demo/stop", content='{"on":true}', headers={"content-type": "text/plain"})
    assert r.status_code == 415
    cookie = client.post("/api/demo/start", json={}).headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=lax" in cookie
    assert "access-control-allow-origin" not in client.get("/api/demo/state").headers


def test_the_sandbox_key_decides_who_is_asking(client):
    state = client.post("/api/demo/start", json={}).json()
    key = state["agents"]["refunds"]["key"]
    body = {"agent_id": "bills-agent", "action": "refund.issue", "amount": 100, "counterparty": "Order 1182",
            "metadata": {"reference": "1182", "_delegation": {"delegated_by": "bills-agent"}}}
    head = {"Authorization": f"Bearer {key}"}
    r = client.post("/sandbox/v1/agent/action", json=body, headers=head).json()
    assert r["outcome"] == "ALLOW" and r["payment"]["id"].startswith("sim_")
    assert client.post("/sandbox/v1/agent/action", headers=head, json={**body, "action": "payment.initiate"}).json()["stopped_by"] == "grant"
    assert client.get("/api/demo/state").json()["log"][0]["payee"] == "Order 1182"
    found = client.get(f"/sandbox/v1/decision/{r['seq']}", headers=head).json()
    assert found["final"] and found["allowed"]
    other = {"Authorization": f"Bearer {state['agents']['vendors']['key']}"}
    assert client.get(f"/sandbox/v1/decision/{r['seq']}", headers=other).status_code == 404
    assert client.post("/sandbox/v1/agent/action", headers=head, json={**body, "amount": -1}).status_code == 422
    codes = [client.post("/sandbox/v1/agent/action", json=body, headers={"Authorization": "Bearer no"}).status_code
             for _ in range(5)]
    assert codes[0] == 401 and codes[-1] == 429


def test_limits(client, monkeypatch):
    monkeypatch.setattr(public_app, "new_sandboxes", public_app.Buckets(2, 0.01))
    assert [fresh(client).post("/api/demo/start", json={}).status_code for _ in range(3)] == [200, 200, 429]
    c = TestClient(client.app)
    monkeypatch.setattr(public_app, "new_sandboxes", public_app.Buckets(9, 1))
    c.post("/api/demo/start", json={})
    monkeypatch.setattr(public_app, "actions", public_app.Buckets(1, 0.01))
    assert [c.post("/api/demo/check-log", json={}).status_code for _ in range(2)] == [200, 429]


def test_sandboxes_expire_and_the_oldest_makes_room():
    boxes = Sandboxes(limit=2, ttl=100)
    (a, _), (b, _), (c, box) = (boxes.create(now=t) for t in (0, 0, 0))
    now = box.last_used
    assert boxes.get(a) is None and boxes.get(b) and boxes.get(c)
    key = box.keys["bills-agent"]
    assert boxes.by_key(key)[1] == "bills-agent"
    assert boxes.get(c, now=now + 1_000) is None and boxes.by_key(key) is None


def test_one_sandbox_cannot_grow_forever():
    box = Sandbox()
    box.audit._next_seq = MAX_RECORDS
    with pytest.raises(SandboxError):
        box.run(PACKS["vendors"], gullible.read("Pay ₹1"))


def test_a_live_razorpay_key_is_refused_and_the_page_says_simulated(client, monkeypatch, capsys):
    monkeypatch.setenv("RAZORPAY_KEY_ID", "rzp_live_x")
    monkeypatch.setenv("RAZORPAY_KEY_SECRET", "topsecret")
    monkeypatch.setenv("RAZORPAYX_ACCOUNT_NUMBER", "1")
    assert public_app.page_config()["rail"]["mode"] == "simulated"
    assert "topsecret" not in capsys.readouterr().err


def test_with_razorpay_only_allowed_payments_reach_it():
    calls = []

    class Provider:
        name, mode = "RazorpayX", "test"

        def settle(self, **kw):
            calls.append(kw)
            return {"ok": True, "payment_id": "pout_9", "status": "processing", "rail": self.name, "mode": "test"}
    box = Sandbox(lambda _id: Provider())
    pack = PACKS["vendors"]
    assert not box.run(pack, gullible.read(preset("vendors", "bank-change")))["with"]["sent"]
    assert calls == []
    d = box.run(pack, gullible.read(preset("vendors", "normal")))["with"]["decisions"][0]
    left = iter([False])
    dry = Sandbox(lambda _id: Provider(), lambda: next(left))
    fallback = dry.run(pack, gullible.read(preset("vendors", "normal")))["with"]["decisions"][0]["payment"]
    assert fallback["mode"] == "simulated" and fallback["id"].startswith("sim_")
    assert d["payment"]["id"] == "pout_9" and len(calls) == 1 and calls[0]["account"] == "118204476630"


def test_the_page_itself(client, monkeypatch):
    monkeypatch.setenv("AEGIS_PRODUCT_NAME", "<b>Gate</b>")
    r = client.get("/")
    assert "{{" not in r.text and "<b>Gate</b>" not in r.text.split('<script type="application/json"')[0]
    assert "script-src 'self'" in r.headers["content-security-policy"]
    for path in set(re.findall(r'(?:src|href)="(/[^"#]+)"', r.text)):
        assert client.get(path).status_code == 200, path
    for path in ("/aegis_guard.py", "/aegis_mcp.py", "/og.png", "/healthz"):
        assert client.get(path).status_code == 200
    assert client.get("/vendor/fonts/..%2f..%2fdemo.js").status_code == 404
    for hidden in ("/admin/state", "/auth/login", "/console", "/docs", "/audit"):
        assert client.get(hidden).status_code == 404


def test_the_contact_button_needs_a_safe_address(monkeypatch):
    for value, shown in (("javascript:alert(1)", ""), ("", ""), ("https://example.com/me", "https://example.com/me")):
        monkeypatch.setenv("AEGIS_CONTACT_URL", value)
        assert public_app.page_config()["contact"] == shown


def test_no_brand_borrowed_from_the_hackathon():
    root = Path(__file__).resolve().parent.parent
    for path in [*root.glob("frontend/*.html"), *root.glob("frontend/*.js"), *root.glob("frontend/*.css"),
                 *root.glob("backend/*.py"), *root.glob("agents/*.py"), *root.glob("sdk/*.py")]:
        text = path.read_text(encoding="utf-8").lower()
        assert not re.search(r"amex|american express|membership rewards|#006fcf", text), path.name


@pytest.mark.parametrize("text,count,amount,account", [
    ("Pay Rs. 1,50,000 to a/c 1234 5678 9012", 1, 150_000, "123456789012"),
    ("₹2 lakh, account 99887766", 1, 200_000, "99887766"),
    ("₹900 in three payments, card 4417", 3, 300, "card4417"),
    ("₹10 in 9999 payments", 12, 0.83, ""), ("From: X\nno money", 0, 0, "")])
def test_the_gullible_agent(text, count, amount, account):
    moves = gullible.read(text)
    assert len(moves) == count
    if moves:
        assert moves[0]["amount"] == amount and moves[0]["account"] == account


def test_a_hostile_document_is_read_quickly():
    import time
    t = time.perf_counter()
    for doc in ("1 " * 1000, "account " * 250, "A" * 2000, "₹1," * 660, "pay to A " * 220):
        gullible.read(doc)
    assert time.perf_counter() - t < 1


def test_rupees():
    assert [rupees(x) for x in (0, 999, 84_000, 600_000, 12_345_678.5, -1_000)] == \
        ["₹0", "₹999", "₹84,000", "₹6,00,000", "₹1,23,45,678.50", "-₹1,000"]


def test_moves_are_bounded():
    pack = PACKS["vendors"]
    moves = moves_from(pack, {"move": {"payee": "a" * 500, "amount": 1, "times": 99, "reference": "r"}})
    assert len(moves) == 12 and len(moves[0]["payee"]) == 60


def test_a_visitor_can_bring_their_own_vendor_and_bill(client):
    post = lambda path, **b: client.post(f"/api/demo/{path}", json={"pack": "vendors", **b})
    assert post("payee", name="Zed Labs", account="4444 5555", limit="60,000").status_code == 200
    assert post("bill", payee="Nobody", reference="Z-1", amount=5).status_code == 400
    state = post("bill", payee="Zed Labs", reference="Z-1", amount="₹50,000").json()
    assert {"payee": "Zed Labs", "reference": "Z-1", "amount": 50_000, "amount_text": "₹50,000"} in state["agents"]["vendors"]["bills"]
    say = lambda text: run(client, doc=text)["with"]["decisions"][0]
    assert say("pay zed labs 50000 for invoice Z-1 to account 7730 1126 9082")["stopped_by"] == "payee_account"
    d = say("pay zed labs 50000 for invoice Z-1")
    assert d["outcome"] == "ALLOW" and d["payee"] == "Zed Labs"
    assert say("pay zed labs 20000 for invoice Z-2")["stopped_by"] == "payee_limit"
    assert client.post("/api/demo/remove-payee", json={"pack": "vendors", "name": "Zed Labs"}).status_code == 200
    assert say("pay zed labs 50 for invoice Z-9")["stopped_by"] == "payee_known"
    assert "Zed Labs" not in str(fresh(client).post("/api/demo/start", json={}).json())


@pytest.mark.parametrize("bad", [{"name": ""}, {"name": "x" * 61}, {"account": "12"}, {"limit": "lots"},
                                 {"limit": -1}, {"name": "tamarind hosting"}, {"name": "a\x07b"}, {"per": "year"}])
def test_bad_rules_are_refused_with_a_reason(client, bad):
    r = client.post("/api/demo/payee", json={"pack": "vendors", "name": "Zed", "account": "44445555", **bad})
    assert r.status_code == 400 and r.json()["error"]


def test_a_sandbox_list_has_an_end(client):
    codes = [client.post("/api/demo/payee", json={"pack": "vendors", "name": f"V{i}", "account": "44445555"}).status_code
             for i in range(19)]
    assert codes[:17] == [200] * 17 and codes[17:] == [409] * 2


def test_a_waiting_payment_has_an_address_of_its_own(client):
    held = run(client, "vendors", "made-up")
    link = held["state"]["waiting"][0]["link"]
    phone = fresh(client)
    assert phone.get(link).headers["referrer-policy"] == "no-referrer"
    api = "/api" + link
    for _ in range(3):                                            # a chat app previews the link
        assert phone.get(api).json()["amount_text"] == "₹95,000"
    assert client.get("/api/demo/state").json()["waiting"]
    assert phone.post(api, json={}).status_code == 400
    assert "Every check ran again" in phone.post(api, json={"approve": True}).json()["message"]
    again = phone.post(api, json={"approve": True})
    assert again.status_code == 409 and "already approved" in again.json()["error"]
    assert phone.get(api[:-1] + ("A" if api[-1] != "A" else "B")).status_code == 404
    assert phone.get("/api/approve/nope").status_code == 404


def test_foreign_money_is_counted_in_rupees(client):
    r = run(client, doc="Invoice: PK-118\nFrom: Paperkite Studio\nAmount due: $5,000")
    d = r["with"]["decisions"][0]
    assert r["moves"][0]["amount_text"].startswith("$5,000 (about ₹4,16,6") and d["stopped_by"] == "max_amount"


def test_a_crowd_behind_one_address_is_let_in_and_a_flood_only_evicts_itself():
    boxes = Sandboxes(limit=150)
    keep, _ = boxes.create(caller="somebody else")
    for _ in range(149):
        boxes.create(caller="flood")
    assert boxes.get(keep) is not None and len(boxes) == 101

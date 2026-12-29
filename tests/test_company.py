"""A company's own copy: who gets in, who may do what, and what survives a restart."""
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
from starlette.testclient import TestClient

import company_app
from notify import Notifier

PW = "correct horse battery"


@pytest.fixture
def boot(tmp_path, monkeypatch):
    """Start the company's Aegis on the same folder, as often as a test likes."""
    for name in ("AEGIS_SECRET", "AEGIS_RECEIPT_KEY", "AEGIS_APPROVAL_WEBHOOK", "RAZORPAY_KEY_ID"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AEGIS_DATA", str(tmp_path / "data"))
    running = []

    def start(**env):
        for k, v in env.items():
            monkeypatch.setenv(k, v)
        monkeypatch.delenv("AEGIS_SECRET", raising=False)
        for name in ("logins", "asks", "key_failures"):
            monkeypatch.setattr(company_app, name, company_app.Buckets(1000, 1000))
        client = TestClient(company_app.app)
        client.__enter__()
        running.append(client)
        return client

    def stop(client):
        running.remove(client)
        client.__exit__(None, None, None)
    start.stop = stop
    yield start
    for client in running:
        client.__exit__(None, None, None)


@pytest.fixture
def owner(boot):
    c = boot()
    r = c.post("/api/setup", json={"code": company_app.C.setup_code, "name": "Asha", "password": PW})
    assert r.status_code == 200, r.text
    return c


def ok(r):
    assert r.status_code == 200, r.text
    return r.json()


def with_agent(owner):
    key = ok(owner.post("/api/agent", json={"name": "Bills bot", "kind": "vendors"}))["key"]
    ok(owner.post("/api/payee", json={"pack": "bills-bot", "name": "Acme", "account": "1111 2222 3333", "limit": "2,00,000"}))
    ok(owner.post("/api/bill", json={"pack": "bills-bot", "payee": "Acme", "reference": "A-1", "amount": "12,000"}))
    return key


def ask(client, key, amount=12_000, ref="A-1", payee="Acme", **kw):
    return client.post("/v1/agent/action", headers={"Authorization": f"Bearer {key}"}, json={
        "action": "payment.initiate", "amount": amount, "counterparty": payee, "check_only": True,
        "metadata": {"reference": ref}, **kw})


def sign_in(client, name, password=PW):
    other = TestClient(client.app)
    assert other.post("/api/login", json={"name": name, "password": password}).status_code == 200
    return other


def test_setup_needs_the_code_and_works_once(boot):
    c = boot()
    code = company_app.C.setup_code
    assert c.post("/api/setup", json={"code": "guess", "name": "x", "password": PW}).status_code == 403
    assert c.post("/api/setup", json={"code": code, "name": "Asha", "password": "short"}).status_code == 400
    assert c.post("/api/setup", json={"code": code, "name": "Asha", "password": PW}).status_code == 200
    assert c.post("/api/setup", json={"code": code, "name": "Eve", "password": PW}).status_code == 403
    assert c.post("/api/setup", json={"code": "", "name": "Eve", "password": PW}).status_code == 403


def test_strangers_see_nothing(owner):
    stranger = TestClient(owner.app)
    for path in ("/api/state", "/api/log.csv", "/api/approve/1"):
        assert stranger.get(path).status_code == 401
    posts = [r.path for r in company_app.app.routes if "POST" in (getattr(r, "methods", None) or [])
             and r.path.startswith("/api/") and r.path not in ("/api/setup", "/api/login", "/api/logout")]
    assert len(posts) > 14
    for path in posts:
        assert stranger.post(path.replace("{seq:int}", "1"), json={}).status_code == 401, path
    assert "Asha" not in stranger.get("/").text
    assert stranger.post("/api/login", json={"name": "Asha", "password": "wrong password"}).status_code == 401
    assert owner.post("/api/stop", content='{"on":true}', headers={"content-type": "text/plain"}).status_code == 415


def test_guessing_a_password_is_slowed_down(owner, monkeypatch):
    monkeypatch.setattr(company_app, "logins", company_app.Buckets(3, 1))
    codes = [owner.post("/api/login", json={"name": "Asha", "password": "nope nope nope"}).status_code for _ in range(4)]
    assert codes[0] == 401 and codes[-1] == 429


def test_a_payment_from_the_agent_to_the_approver_and_back(owner):
    key = with_agent(owner)
    d = ok(ask(owner, key))
    assert d["outcome"] == "ALLOW" and d["account"] == "111122223333" and d["payment"] is None
    assert ok(ask(owner, key))["stopped_by"] == "duplicate_reference"
    held = ok(ask(owner, key, 9_000, "FAKE-1"))
    assert held["outcome"] == "HOLD" and "nobody on your side is expecting FAKE-1" in held["message"]
    ok(owner.post("/api/person", json={"name": "Ben", "role": "approver", "password": PW}))
    ben = sign_in(owner, "ben")
    item = ok(ben.get(f"/api/approve/{held['seq']}"))
    assert item["amount_text"] == "₹9,000" and item["account"] == "account ending 3333"
    assert "own code can pay" in ok(ben.post(f"/api/approve/{held['seq']}", json={"approve": True}))["message"]
    again = ben.post(f"/api/approve/{held['seq']}", json={"approve": True})
    assert again.status_code == 409 and "Ben already approved" in again.json()["error"]
    head = {"Authorization": f"Bearer {key}"}
    assert ok(owner.post(f"/v1/decision/{held['seq']}/claim", json={}, headers=head)) == {"ok": True, "account": "111122223333"}
    ok(owner.post(f"/v1/decision/{held['seq']}/result", json={"ok": True, "note": "utr 5"}, headers=head))
    log = ok(owner.get("/api/state"))["log"]
    assert log[0]["title"] == "Your code paid it" and any(r["title"] == "Ben approved it" for r in log)


def test_each_role_can_do_its_own_part_only(owner):
    key = with_agent(owner)
    seq = ok(ask(owner, key, 5, "X-1"))["seq"]
    for name, role in (("Ben", "approver"), ("Vi", "viewer")):
        ok(owner.post("/api/person", json={"name": name, "role": role, "password": PW}))
    ben, vi = sign_in(owner, "Ben"), sign_in(owner, "Vi")
    for c in (ben, vi):
        for path in ("payee", "bill", "limits", "paste", "agent", "key", "person", "remove-person"):
            assert c.post(f"/api/{path}", json={"pack": "bills-bot"}).status_code == 403, path
        assert ok(c.get("/api/state"))["people"] == []
    for path in ("hold", "stop", "pause", "unconfirmed", "refuse-all", f"approve/{seq}"):
        assert vi.post(f"/api/{path}", json={"seq": seq, "approve": True}).status_code == 403, path
    assert ok(ben.post("/api/hold", json={"seq": seq, "approve": False}))["decision"]["outcome"] == "DENY"
    ok(ben.post("/api/stop", json={"on": True}))
    assert ok(ask(owner, key))["stopped_by"] == "emergency_stop"


def test_removing_someone_ends_their_session(owner):
    ok(owner.post("/api/person", json={"name": "Ben", "role": "approver", "password": PW}))
    ben = sign_in(owner, "Ben")
    ok(owner.post("/api/remove-person", json={"name": "Ben"}))
    assert ben.get("/api/state").status_code == 401
    assert owner.post("/api/remove-person", json={"name": "Asha"}).status_code == 400
    assert owner.post("/api/password", json={"old": "wrong", "new": PW + "2"}).status_code == 403
    ok(owner.post("/api/password", json={"old": PW, "new": PW + "2"}))
    assert owner.get("/api/state").status_code == 401 and sign_in(owner, "Asha", PW + "2")


def test_changing_a_bank_account_has_to_be_confirmed(owner):
    with_agent(owner)
    body = {"pack": "bills-bot", "name": "Acme", "account": "9999 0000", "limit": ""}
    r = owner.post("/api/payee", json=body)
    assert r.status_code == 409 and "call them" in r.json()["error"]
    state = ok(owner.post("/api/payee", json={**body, "replace": True}))
    assert "changed Acme from account ending 3333 to account ending 0000" in state["log"][0]["title"]
    assert owner.post("/api/payee", json={**body, "name": "ACME"}).status_code == 400


def test_pasting_lists_is_all_or_nothing(owner):
    with_agent(owner)
    paste = lambda what, lines: owner.post("/api/paste", json={"pack": "bills-bot", "what": what, "lines": lines})
    r = paste("payees", "Bolt, 5555 6666, 50000\nCrane Co\t\n")
    assert r.status_code == 400 and "Line" in r.json()["error"]
    r = paste("payees", "Bolt, 5555 6666, 50000\nAcme, 1234 5678")
    assert r.status_code == 409 and "Line 2" in r.json()["error"]
    assert ok(paste("payees", "Bolt, 5555 6666, 1,20,000\nCrane, 7777 8888\n"))["added"] == 2
    rules = ok(owner.get("/api/state"))["agents"]["bills-bot"]
    assert {p["name"]: p["limit_amount"] for p in rules["payees"]} == {"Acme": 200_000, "Bolt": 120_000, "Crane": None}
    assert paste("bills", "Bolt, B-1, 500\nNobody, N-1, 5").status_code == 400
    assert ok(paste("bills", "Bolt\tB-1\t500\nCrane\tC-1\t700"))["state"]["agents"]["bills-bot"]["bill_count"] == 3


def test_the_books_key_adds_bills_and_does_nothing_else(owner):
    key = with_agent(owner)
    books = ok(owner.post("/api/key", json={"pack": "books"}))["key"]
    send = lambda k, bills: owner.post("/v1/bills", headers={"Authorization": f"Bearer {k}"}, json={"agent": "bills-bot", "bills": bills})
    bill = {"payee": "Acme", "reference": "A-2", "amount": 700}
    assert send(key, [bill]).status_code == 403                   # an agent can't expect its own bill
    assert ask(owner, books).status_code == 403
    assert send(books, [bill, {"payee": "Acme"}]).status_code == 400
    assert ok(ask(owner, key, 700, "A-2"))["outcome"] == "HOLD"
    ok(owner.post("/api/refuse-all", json={}))
    assert ok(send(books, [bill])) == {"added": 1}
    assert ok(ask(owner, key, 700, "A-2"))["outcome"] == "ALLOW"


def test_everything_survives_a_restart_and_an_edited_log_is_caught(boot, owner):
    key = with_agent(owner)
    ok(ask(owner, key))
    held = ok(ask(owner, key, 50, "ODD-1"))["seq"]
    ok(owner.post("/api/stop", json={"on": True}))
    boot.stop(owner)
    c = boot()
    assert company_app.C.setup_code == ""
    c.cookies = owner.cookies
    state = ok(c.get("/api/state"))
    assert state["stopped"] and state["waiting"][0]["seq"] == held and state["agents"]["bills-bot"]["payees"]
    ok(c.post("/api/stop", json={"on": False}))
    assert ok(ask(c, key))["stopped_by"] == "duplicate_reference"
    assert ok(c.post("/api/check-log", json={}))["receipts_ok"]
    assert len(c.get("/api/log.csv").text.splitlines()) == company_app.C.desk.audit.next_seq
    boot.stop(c)
    from audit import compute_hash
    from store import Store
    store = Store(company_app.C.folder / "aegis.db", disposable=False)    # an insider with the file
    rows = [r.model_dump(mode="json") for r in store.load_audit()]
    prev = rows[2]["prev_hash"]
    rows[2]["reason"] = "nothing to see"
    for r in rows[2:]:
        r["prev_hash"], r["hash"] = prev, None
        r["hash"] = prev = compute_hash(r)
        store.overwrite_audit_raw(r["seq"], r)
    store.close()
    c = boot()
    c.cookies = owner.cookies
    found = ok(c.post("/api/check-log", json={}))
    assert found["chain_ok"] and not found["receipts_ok"] and found["changed_seq"] == 3


def test_the_secrets_file_is_private_and_a_lost_one_stops_the_start(boot, owner, tmp_path):
    path = tmp_path / "data" / "keys.json"
    assert path.stat().st_mode & 0o077 == 0
    boot.stop(owner)
    path.rename(tmp_path / "elsewhere")
    with pytest.raises(SystemExit, match="keys.json"):
        company_app.Company(tmp_path / "data")


def test_it_never_pretends_to_pay(owner):
    key = with_agent(owner)
    r = ask(owner, key, check_only=False)
    assert r.status_code == 409 and "No payment account" in r.json()["error"]
    assert ok(ask(owner, key))["outcome"] == "ALLOW"              # and it used nothing up


def test_two_agents_can_use_the_same_request_id(owner):
    key = with_agent(owner)
    other = ok(owner.post("/api/agent", json={"name": "Second", "kind": "vendors"}))["key"]
    assert ok(ask(owner, key, request_id="1"))["outcome"] == "ALLOW"
    assert ok(ask(owner, other, request_id="1"))["outcome"] == "DENY"


def test_a_waiting_payment_is_sent_to_the_teams_chat(boot):
    got = []

    class Chat(BaseHTTPRequestHandler):
        def do_POST(self):
            got.append(json.loads(self.rfile.read(int(self.headers["content-length"]))))
            self.send_response(500 if len(got) == 1 else 200)     # it recovers from one failure
            self.end_headers()

        def log_message(self, *a):
            pass
    chat = HTTPServer(("127.0.0.1", 0), Chat)
    threading.Thread(target=chat.serve_forever, daemon=True).start()
    c = boot(AEGIS_APPROVAL_WEBHOOK=f"http://127.0.0.1:{chat.server_port}/x", AEGIS_BASE_URL="https://aegis.example")
    company_app.C.notifier._waits = (0.01, 0.01)
    ok(c.post("/api/setup", json={"code": company_app.C.setup_code, "name": "Asha", "password": PW}))
    key = with_agent(c)
    ok(ask(c, key))
    assert got == []                                              # nothing to say about a yes
    seq = ok(ask(c, key, 9_000, "FAKE-1"))["seq"]
    company_app.C.notifier.flush()
    assert len(got) == 2 and got[1]["link"] == f"https://aegis.example/approve/{seq}"
    assert "₹9,000 to Acme, FAKE-1" in got[1]["text"] and "3333" not in json.dumps(got[1])
    chat.shutdown()


def test_the_chat_address_has_to_be_secure_and_is_never_printed(capsys):
    with pytest.raises(ValueError):
        Notifier("http://example.com/hook", "https://a")

    def broken(url, body):
        raise OSError(url)
    n = Notifier("https://example.com/secret-hook", "https://a", post=broken, waits=())
    n({"seq": 1, "kind": "hold", "agent": "a", "amount_text": "₹1", "amount": 1, "payee": "b", "reference": "", "why": ""})
    n.flush()
    assert n.last_error == "OSError" and "secret-hook" not in capsys.readouterr().err


def test_an_unanswered_payment_is_refused_in_the_end(owner):
    key = with_agent(owner)
    seq = ok(ask(owner, key, 50, "ODD-1"))["seq"]
    company_app.C.desk.gateway.expire_holds(time.time() + 2 * 86_400)
    r = owner.get(f"/api/approve/{seq}")
    assert r.status_code == 409 and "Nobody answered" in r.json()["error"]


def test_its_pages(owner):
    import re
    for path in ("/", "/approve/3"):
        r = owner.get(path)
        assert r.status_code == 200 and "{{" not in r.text and "script-src 'self'" in r.headers["content-security-policy"]
        for ref in set(re.findall(r'(?:src|href)="(/[^"#]+)"', r.text)):
            assert owner.get(ref).status_code == 200, ref
    assert owner.get("/healthz").status_code == 200 and owner.get("/api/demo/state").status_code == 404

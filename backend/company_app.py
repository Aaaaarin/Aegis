"""Aegis for one company: the same gate as the public demo, with sign-in, a database
and the company's own vendors, bills, limits and people.

    AEGIS_DATA=/data uvicorn company_app:app --port 8000

The first start prints a one-time address for making the owner's account. Everything
the company enters lives in AEGIS_DATA: `aegis.db`, and `keys.json` with the two
secrets that protect it. docs/COMPANY-SETUP.md walks through it.

Aegis checks payments here and the company's own code makes them, so no payment key
is ever given to Aegis. With RazorpayX *test* keys it can also create test payouts.
"""
from __future__ import annotations

import base64
import csv
import io
import json
import os
import re
import secrets
import sys
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route

import auth
import config
from agent_api import (Buckets, agent_routes, answer, bearer, caller, error, is_https,
                       json_body)
from desk import Desk, DeskError, Seat, text
from models import GovernanceConfig, Operator, Role
from notify import Notifier
from packs import PACKS
from public_app import (ANSWERS, FRONTEND, RULES, _file, files, font, healthz,
                        html_page)
from rails import RazorpayXTestRail
from receipts import ReceiptSigner
from store import Store

COOKIE = "aegis_session"
BOOKS = "books"                          # the key that may only add expected bills
ROLES = {"owner": Role.ADMIN, "approver": Role.APPROVER, "viewer": Role.AUDITOR}
ROLE_NAMES = {v: k for k, v in ROLES.items()}
NEEDS = {**{name: auth.P_POLICY_WRITE for name in RULES},
         "hold": auth.P_APPROVE, "unconfirmed": auth.P_APPROVE, "refuse-all": auth.P_APPROVE,
         "stop": auth.P_APPROVE, "pause": auth.P_APPROVE}


def load_keys(folder: Path) -> dict:
    """The pepper for passwords and agent keys, and the key that signs receipts.
    From the environment when they're set there, otherwise made once and kept in a
    file only this user can read."""
    path = folder / "keys.json"
    kept = json.loads(path.read_text()) if path.exists() else {}
    keys = {"secret": os.environ.get("AEGIS_SECRET") or kept.get("secret") or secrets.token_urlsafe(48),
            "receipts": os.environ.get("AEGIS_RECEIPT_KEY") or kept.get("receipts")
            or base64.b64encode(secrets.token_bytes(32)).decode()}
    if not kept:
        handle = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(handle, "w") as out:
            json.dump({k: v for k, v in keys.items()
                       if not os.environ.get({"secret": "AEGIS_SECRET",
                                              "receipts": "AEGIS_RECEIPT_KEY"}[k])}, out)
    return keys


class Company:
    """The desk, plus who may sit at it."""

    def __init__(self, folder: Path, *, base_url: str = "", webhook: str = ""):
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.folder = folder
        fresh = not (folder / "aegis.db").exists()
        if not fresh and not (folder / "keys.json").exists() and not (
                os.environ.get("AEGIS_SECRET") and os.environ.get("AEGIS_RECEIPT_KEY")):
            raise SystemExit(f"[aegis] {folder}/aegis.db is there but keys.json is not. Put it back, "
                             "or nobody can sign in and old receipts can't be checked.")
        keys = load_keys(folder)
        os.environ["AEGIS_SECRET"] = keys["secret"]       # where auth.py reads it
        self.store = Store(folder / "aegis.db", disposable=False)
        self.auth = auth.Authenticator(self.store)
        settings = self.store.load_config() or GovernanceConfig(
            fleet_daily_cap=1_000_000_000, hold_ttl_seconds=24 * 3600, hitl_enabled=False,
            deny_burst_threshold=8, max_waiting=100, demo_mode=False)
        self.store.save_config(settings)
        policies = self.store.load_policies()
        kinds = {p.action: p for p in PACKS.values()}
        seats = [Seat(a.agent_id, a.agent_id, a.name, kinds[policies[a.agent_id].allow[0].action])
                 for a in sorted(self.store.agents(), key=lambda a: a.created_at)
                 if a.agent_id in policies]
        rail = RazorpayXTestRail.from_env(scope="co")
        self.desk = Desk(store=self.store, seats=seats, config=settings, rail=rail,
                         signer=ReceiptSigner(keys["receipts"]), policies=policies,
                         keep_receipts=True)
        self.notifier = Notifier(webhook, base_url, config.product_name()) if webhook else None
        if self.notifier:
            self.desk.on_waiting = self.notifier
        # Whoever starts the server gets this once, on its console. It dies with the
        # first account, so an abandoned install can't be claimed by a passer-by.
        self.setup_code = "" if self.store.operators() else secrets.token_urlsafe(18)

    def close(self) -> None:
        self.store.close()

    # -- people ------------------------------------------------------------
    def add_person(self, name, password, role: str, by: str) -> None:
        name = text(name, "a name", 40)
        if role not in ROLES:
            raise DeskError("Choose owner, approver or viewer.")
        if any(o.username.casefold() == name.casefold() for o in self.store.operators()):
            raise DeskError(f"{name} already has an account.", 409)
        self._save_person(name, password, ROLES[role])
        self.desk._note("person.added", "*", f"{by} added {name} as {role}", by=by)

    def _save_person(self, name: str, password, role: Role) -> None:
        if not isinstance(password, str) or not 10 <= len(password) <= 200:
            raise DeskError("Use a password of at least 10 characters.")
        self.store.save_operator(Operator(username=name, display_name=name, role=role,
                                          password_hash=auth.hash_password(password),
                                          created_at=time.time()))

    def change_password(self, person: auth.Principal, old, new) -> None:
        op = self.store.operator(person.id)
        if op is None or not auth.verify_password(str(old or ""), op.password_hash):
            raise DeskError("That isn't your current password.", 403)
        self._save_person(op.username, new, op.role)
        self.store.delete_sessions(op.username)
        self.desk._note("person.password", "*", f"{op.username} changed their password", by=op.username)

    def remove_person(self, name: str, by: str) -> None:
        op = self.store.operator(str(name or ""))
        if op is None:
            raise DeskError("Nobody here has that name.", 404)
        if op.username == by:
            raise DeskError("You can't remove yourself.")
        self.store.delete_operator(op.username)
        self.desk._note("person.removed", "*", f"{by} removed {op.username}", by=by)

    # -- agents ------------------------------------------------------------
    def add_agent(self, name, kind: str, by: str) -> dict:
        name = text(name, "a name for the agent", 40)
        pack = PACKS.get(str(kind or ""))
        if pack is None:
            raise DeskError("Choose what the agent pays: vendor bills, refunds or payroll.")
        if any(s.name.casefold() == name.casefold() for s in self.desk.seats.values()):
            raise DeskError(f"There's already an agent called {name}.", 409)
        slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:30] or "agent"
        agent_id = slug
        while agent_id in self.desk.policies or agent_id == BOOKS:
            agent_id = f"{slug}-{secrets.token_hex(2)}"
        policy = pack.blank_policy(agent_id, name)
        policy.updated_at, policy.updated_by = time.time(), by
        self.store.save_policy(policy)
        self.desk.policies[agent_id] = policy
        key = self.auth.issue_agent_token(agent_id, name=name, owner=by)
        self.desk.seats[agent_id] = Seat(agent_id, agent_id, name, pack)
        self.desk._note("agent.added", agent_id, f"{by} added {name}", by=by)
        return {"agent": agent_id, "key": key}

    def new_key(self, slot: str, by: str) -> dict:
        if slot == BOOKS:
            if self.store.agent(BOOKS) is None:
                key = self.auth.issue_agent_token(BOOKS, name="Books", owner=by)
            else:
                key = self.auth.rotate_agent_token(BOOKS)
            self.desk._note("books.key", "*", f"{by} made a new key for adding bills", by=by)
            return {"agent": BOOKS, "key": key}
        seat = self.desk._seat(slot)
        key = self.auth.rotate_agent_token(seat.agent_id)
        self.desk._note("agent.key", seat.agent_id, f"{by} made a new key for {seat.name}. "
                        "The old one stopped working", by=by)
        return {"agent": slot, "key": key}

    # -- lists pasted from a spreadsheet -----------------------------------
    def paste(self, slot: str, what: str, lines, by: str) -> dict:
        """Name, account, limit. Or name, bill number, amount. All of it or none."""
        if what not in ("payees", "bills") or not isinstance(lines, str):
            raise DeskError("Paste some lines first.")
        rows = [[c.strip() for c in row] for row in csv.reader(
            io.StringIO(lines), delimiter="\t" if "\t" in lines else ",") if any(c.strip() for c in row)]
        if not rows:
            raise DeskError("Paste some lines first.")
        if len(rows) > 500:
            raise DeskError("Paste 500 lines or fewer at a time.")
        rows = [self._amount_with_commas(r) for r in rows]
        (self.desk.add_payees if what == "payees" else self.desk.add_bills)(slot, rows, by)
        return {"added": len(rows)}

    @staticmethod
    def _amount_with_commas(row: list[str]) -> list[str]:
        """1,20,000 typed without quotes arrives as three cells."""
        if len(row) > 3 and all(re.fullmatch(r"\d{2,3}(\.\d+)?", c) for c in row[3:]):
            return [*row[:2], "".join(row[2:])]
        return row

    # -- what a signed-in person sees --------------------------------------
    def state(self, who: auth.Principal) -> dict:
        out = self.desk.state()
        can = {"answer": who.can(auth.P_APPROVE), "edit": who.can(auth.P_POLICY_WRITE)}
        for slot, agent in out["agents"].items():
            pack = self.desk.seats[slot].pack
            agent |= {"noun": pack.noun, "action": pack.action, "doc_number": pack.doc_number}
        for item in out["waiting"]:
            if item["kind"] == "hold":
                item["link"] = f"/approve/{item['seq']}"
        return {**out, "me": who.id, "role": ROLE_NAMES.get(who.role, ""), "can": can,
                "people": [{"name": o.username, "role": ROLE_NAMES.get(o.role, "")}
                           for o in self.store.operators()] if can["edit"] else [],
                "messages": None if self.notifier is None else {"error": self.notifier.last_error}}


C: Optional[Company] = None              # set for the life of the app
logins = Buckets(capacity=10, per_minute=5)
asks = Buckets(capacity=600, per_minute=6_000)
key_failures = Buckets(capacity=30, per_minute=10)


def _tick(stop: threading.Event) -> None:
    """A payment nobody answers is refused on time even when no agent is asking."""
    while not stop.wait(60):
        try:
            with C.desk.lock:
                C.desk.gateway.expire_holds()
                C.desk._sign_new()
                C.store.purge_expired_sessions(time.time())
        except Exception as exc:
            print(f"[aegis] the timer failed: {type(exc).__name__}", file=sys.stderr, flush=True)


@asynccontextmanager
async def lifespan(_app: Starlette):
    global C
    base = os.environ.get("AEGIS_BASE_URL", "http://127.0.0.1:8000").rstrip("/")
    C = Company(Path(os.environ.get("AEGIS_DATA") or "aegis-data"), base_url=base,
                webhook=os.environ.get("AEGIS_APPROVAL_WEBHOOK", "").strip())
    if C.setup_code:
        print(f"\n  Make the owner's account here, once:\n  {base}/#setup={C.setup_code}\n", flush=True)
    stop = threading.Event()
    threading.Thread(target=_tick, args=(stop,), daemon=True, name="aegis-timer").start()
    try:
        yield
    finally:
        stop.set()
        C.close()


# --------------------------------------------------------------------------
# People
# --------------------------------------------------------------------------
def _person(request: Request, permission: str) -> auth.Principal:
    who = C.auth.operator_from_session(request.cookies.get(COOKIE, ""))
    if who is None:
        raise DeskError("Sign in first.", 401)
    if not who.can(permission):
        raise DeskError("Your account can look, but it can't do that. Ask an owner.", 403)
    return who


def person(permission: str, work, limit: int = 16 * 1024) -> object:
    """`work(who, body)` for a signed-in person who may do this."""
    async def handle(request: Request) -> Response:
        try:
            body = await json_body(request, limit) if request.method == "POST" else {}

            def locked():
                with C.desk.lock:
                    return work(_person(request, permission), body)
            return answer(await run_in_threadpool(locked))
        except DeskError as exc:
            return error(str(exc), exc.status)
    return handle


def _signed_in(request: Request, name: str, password: str) -> Response:
    hit = C.auth.login(name, password)
    if hit is None:
        raise DeskError("That name and password don't match.", 401)
    response = answer({"ok": True})
    response.set_cookie(COOKIE, hit[0], httponly=True, samesite="lax", secure=is_https(request),
                        path="/", max_age=auth.SESSION_TTL_SECONDS)
    return response


async def login(request: Request) -> Response:
    try:
        body = await json_body(request)
        name, password = str(body.get("name") or "").strip(), str(body.get("password") or "")
        # Per name as well, so many addresses can't share the guessing.
        if not logins.take(caller(request)) or not logins.take("name:" + name.casefold()):
            raise DeskError("Too many tries. Wait a minute.", 429)
        exact = next((o.username for o in C.store.operators()
                      if o.username.casefold() == name.casefold()), name)
        return await run_in_threadpool(_signed_in, request, exact, password)
    except DeskError as exc:
        return error(str(exc), exc.status)


async def setup(request: Request) -> Response:
    try:
        body = await json_body(request)
        if not logins.take(caller(request)):
            raise DeskError("Too many tries. Wait a minute.", 429)

        def first() -> Response:
            with C.desk.lock:
                if not C.setup_code or not secrets.compare_digest(
                        str(body.get("code") or "").encode(), C.setup_code.encode()):
                    raise DeskError("This setup address has been used, or it isn't right. A new one "
                                    "is printed each time Aegis starts without an owner.", 403)
                name = text(body.get("name"), "your name", 40)
                C._save_person(name, body.get("password"), Role.ADMIN)
                C.setup_code = ""
                C.desk._note("person.added", "*", f"{name} set up Aegis", by=name)
                return _signed_in(request, name, body["password"])
        return await run_in_threadpool(first)
    except DeskError as exc:
        return error(str(exc), exc.status)


async def logout(request: Request) -> Response:
    try:
        await json_body(request)
    except DeskError as exc:
        return error(str(exc), exc.status)
    C.auth.logout(request.cookies.get(COOKIE, ""))
    response = answer({"ok": True})
    response.delete_cookie(COOKIE, path="/")
    return response


async def approve_one(request: Request) -> Response:
    """The page a chat message links to. Opening it changes nothing."""
    seq = int(request.path_params["seq"])
    try:
        body = await json_body(request) if request.method == "POST" else None

        def work() -> dict:
            with C.desk.lock:
                who = _person(request, auth.P_APPROVE)
                hold = C.desk.gateway.pending.get(seq)
                if hold is None:
                    old = C.store.load_hold(seq)
                    if old is None:
                        raise DeskError("There's no payment with that number.", 404)
                    done = {"approved": "approved", "rejected": "refused"}.get(old.status.value)
                    raise DeskError(f"{old.resolved_by} already {done} this one." if done
                                    else "Nobody answered this one in time, so it was refused.", 409)
                if body is None:
                    return C.desk._waiting_item(hold)
                if not isinstance(body.get("approve"), bool):
                    raise DeskError("Approve it or refuse it?")
                return {"message": C.desk.decide_hold(seq, body["approve"], who.id)["decision"]["message"]}
        return answer(await run_in_threadpool(work))
    except DeskError as exc:
        return error(str(exc), exc.status)


async def export_log(request: Request) -> Response:
    """Every line with its hash and signature, for an auditor's own copy."""
    try:
        def work() -> str:
            with C.desk.lock:
                _person(request, auth.P_VIEW)
                signed = {r["seq"]: r["signature"] for r in C.desk.receipts}
                out = io.StringIO()
                sheet = csv.writer(out)
                sheet.writerow(["number", "time_utc", "who", "agent", "action", "outcome", "payee",
                                "amount_inr", "reason", "previous_hash", "hash", "signature"])
                for r in C.store.load_audit():
                    row = [r.seq, time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(r.timestamp)),
                           r.actor_id, r.agent_id, r.action, r.outcome.value, r.counterparty or "",
                           r.amount_usd, r.reason, r.prev_hash, r.hash, signed.get(r.seq, "")]
                    # A spreadsheet runs a cell that starts like a formula.
                    sheet.writerow(["'" + v if isinstance(v, str) and v[:1] in "=+-@\t\r" else v
                                    for v in row])
                return out.getvalue()
        return Response(await run_in_threadpool(work), media_type="text/csv", headers={
            "Content-Disposition": "attachment; filename=aegis-log.csv", "Cache-Control": "no-store"})
    except DeskError as exc:
        return error(str(exc), exc.status)


# --------------------------------------------------------------------------
# Agents, and the books
# --------------------------------------------------------------------------
def _agent(request: Request) -> str:
    agent_id = C.auth.agent_from_token(bearer(request))
    if agent_id is None:
        if not key_failures.take(caller(request)):
            raise DeskError("Too many failed keys. Try again in a minute.", 429)
        raise DeskError("Unknown key.", 401)
    return agent_id


def _by_key(request: Request) -> tuple[Desk, str]:
    agent_id = _agent(request)
    if agent_id == BOOKS:
        raise DeskError("This key can add bills. It can't ask for payments.", 403)
    return C.desk, agent_id


async def add_bills(request: Request) -> Response:
    """Accounting software says what the company owes. No agent's key works here: an
    agent that could add a bill could approve its own."""
    try:
        if _agent(request) != BOOKS:
            raise DeskError("Only the books key can add bills.", 403)
        body = await json_body(request, 256 * 1024)
        bills = body.get("bills")
        if not isinstance(bills, list) or not 0 < len(bills) <= 500 or not all(
                isinstance(b, dict) for b in bills):
            raise DeskError("Send bills: a list of 1 to 500, each with payee, reference and amount.", 422)

        def work() -> dict:
            with C.desk.lock:
                C.desk.add_bills(body.get("agent"), [
                    (b.get("payee"), b.get("reference"), b.get("amount")) for b in bills], by="Books")
                return {"added": len(bills)}
        return answer(await run_in_threadpool(work))
    except DeskError as exc:
        return error(str(exc), exc.status)


# --------------------------------------------------------------------------
# Pages
# --------------------------------------------------------------------------
async def page(request: Request) -> Response:
    return html_page("company.html", request, {
        "name": config.product_name(), "new": bool(C.setup_code),
        "kinds": [{"id": p.id, "label": p.label} for p in PACKS.values()]})


async def approve_page(request: Request) -> Response:
    return html_page("approve.html", request, {
        "api": f"/api/approve/{int(request.path_params['seq'])}", "sign_in": True},
        **{"X-Robots-Tag": "noindex"})


def _rule(name: str, work) -> Route:
    def run(who: auth.Principal, body: dict) -> dict:
        out = work(C.desk, body, who.id)
        fresh = C.state(who)
        return {**out, "state": fresh} if "decision" in out else fresh
    return Route(f"/api/{name}", person(NEEDS[name], run), methods=["POST"])


def _then_state(work):
    def run(who: auth.Principal, body: dict) -> dict:
        extra = work(who, body) or {}
        return {**extra, "state": C.state(who)}
    return run


app = Starlette(lifespan=lifespan, routes=[
    Route("/", page),
    Route("/approve/{seq:int}", approve_page),
    Route("/api/approve/{seq:int}", approve_one, methods=["GET", "POST"]),
    Route("/api/setup", setup, methods=["POST"]),
    Route("/api/login", login, methods=["POST"]),
    Route("/api/logout", logout, methods=["POST"]),
    Route("/api/state", person(auth.P_VIEW, lambda who, _b: C.state(who))),
    *[_rule(name, work) for name, work in (*RULES.items(), *ANSWERS.items())],
    Route("/api/paste", person(auth.P_POLICY_WRITE, _then_state(
        lambda who, b: C.paste(b.get("pack"), b.get("what"), b.get("lines"), who.id)),
        64 * 1024), methods=["POST"]),
    Route("/api/agent", person(auth.P_POLICY_WRITE, _then_state(
        lambda who, b: C.add_agent(b.get("name"), b.get("kind"), who.id))), methods=["POST"]),
    Route("/api/key", person(auth.P_POLICY_WRITE, _then_state(
        lambda who, b: C.new_key(str(b.get("pack") or ""), who.id))), methods=["POST"]),
    Route("/api/person", person(auth.P_POLICY_WRITE, _then_state(
        lambda who, b: C.add_person(b.get("name"), b.get("password"), str(b.get("role")), who.id))),
        methods=["POST"]),
    Route("/api/remove-person", person(auth.P_POLICY_WRITE, _then_state(
        lambda who, b: C.remove_person(b.get("name"), who.id))), methods=["POST"]),
    Route("/api/password", person(auth.P_VIEW, lambda who, b: C.change_password(
        who, b.get("old"), b.get("new")) or {"ok": True}), methods=["POST"]),
    Route("/api/check-log", person(auth.P_VIEW, lambda _w, _b: C.desk.check_log()), methods=["POST"]),
    Route("/api/log.csv", export_log),
    *agent_routes("", _by_key, lambda _desk, agent: asks.take(agent)),
    Route("/v1/bills", add_bills, methods=["POST"]),
    *files,
    Route("/company.js", _file(FRONTEND / "company.js", "application/javascript")),
    Route("/healthz", healthz),
    Route("/vendor/fonts/{name}", font),
])

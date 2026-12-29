"""The public side of Aegis: the attack demo and the developer sandbox.

This is a complete app on its own (`uvicorn public_app:app`) and it is the only
one meant to face strangers. The operator console, its accounts and its database
are not in it, so there is nothing here to log in to and nothing shared to break:
each visitor works in a sandbox of their own (see sandbox.py).

`main.py` mounts the same routes for local use beside the full console.
"""
from __future__ import annotations

import json
import sys
from html import escape
from pathlib import Path

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import (FileResponse, HTMLResponse, JSONResponse,
                                 PlainTextResponse, Response)
from starlette.routing import Route

import config
from agent_api import (Buckets, agent_routes, answer, bearer, caller, error, is_https,
                       json_body)
from desk import DeskError, account_label, limit_label, rupees
from packs import PACKS, Pack
from rails import RazorpayXTestRail
from sandbox import Sandbox, SandboxError, Sandboxes, moves_from

ROOT = Path(__file__).resolve().parent.parent
FRONTEND = ROOT / "frontend"
CLIENT = ROOT / "sdk" / "aegis_guard.py"
MCP_SERVER = ROOT / "sdk" / "aegis_mcp.py"
COOKIE = "aegis_sandbox"


def _provider(sandbox_id: str):
    try:
        return RazorpayXTestRail.from_env(scope=sandbox_id)
    except ValueError as exc:
        # A live key or half a configuration must never quietly start paying.
        print(f"[aegis] RazorpayX test mode is off: {exc}", file=sys.stderr, flush=True)
        return None


provider_calls = Buckets(capacity=30, per_minute=60)
sandboxes = Sandboxes(provider_factory=_provider, spare=lambda: provider_calls.take("all"))
# Phones and offices share addresses, so this is loose. sandbox.PER_CALLER is what
# keeps one address from taking the server.
new_sandboxes = Buckets(capacity=120, per_minute=60)
actions = Buckets(capacity=60, per_minute=90)
key_failures = Buckets(capacity=30, per_minute=10)


def _pack(body: dict) -> Pack:
    pack = PACKS.get(str(body.get("pack") or ""))
    if pack is None:
        raise SandboxError("Unknown agent.", 404)
    return pack


def demo(work, *, create: bool = False):
    """Wrap a sandbox operation: find the visitor's sandbox, run off the event
    loop, and turn anything the visitor should read into a plain message."""

    async def handler(request: Request) -> Response:
        try:
            body = await json_body(request) if request.method == "POST" else {}
            box = sandboxes.get(request.cookies.get(COOKIE, ""))
            token = None
            if box is None:
                if not create:
                    return error("Your sandbox has expired. Run an attack to start a new one.", 410)
                if not new_sandboxes.take(caller(request)):
                    return error("Too many new sandboxes from here. Try again in a minute.", 429)
                token, box = await run_in_threadpool(sandboxes.create, None, caller(request))
            if request.method == "POST" and not actions.take(box.id):
                return error("That's a lot of tries in a minute. Wait a few seconds.", 429)

            def locked():
                with box.lock:
                    return work(box, body)
            result = await run_in_threadpool(locked)
        except DeskError as exc:
            return error(str(exc), exc.status)
        response = answer(result)
        if token:
            response.set_cookie(COOKIE, token, httponly=True, samesite="lax", secure=is_https(request),
                                path="/", max_age=int(sandboxes.ttl))
        return response

    return handler


def _run(box: Sandbox, body: dict) -> dict:
    pack = _pack(body)
    return box.run(pack, moves_from(pack, body, box.conditions(pack.agent_id).payees))


def _seq(body: dict) -> int:
    seq = body.get("seq")
    if not isinstance(seq, int) or isinstance(seq, bool):
        raise SandboxError("Which payment?")
    return seq


def _reset(box: Sandbox, _body: dict) -> dict:
    box.reset()
    return box.state()


# Every way a person can change a rule, with who and what it changes. The company
# app serves the same names.
RULES = {
    "payee": lambda d, b, by: d.set_payee(b.get("pack"), b.get("name"), b.get("account"),
                                          b.get("limit"), b.get("per") or None,
                                          b.get("replace") is True, by),
    "remove-payee": lambda d, b, by: d.remove_payee(b.get("pack"), b.get("name"), by),
    "bill": lambda d, b, by: d.set_bill(b.get("pack"), b.get("payee"), b.get("reference"),
                                        b.get("amount"), by),
    "remove-bill": lambda d, b, by: d.remove_bill(b.get("pack"), b.get("payee"), b.get("reference"), by),
    "limits": lambda d, b, by: d.set_limits(b.get("pack"), review=b.get("review"),
                                            max_amount=b.get("max"), daily=b.get("daily"), by=by),
}
# ...and every way a person can answer or stop something.
ANSWERS = {
    "hold": lambda d, b, by: d.decide_hold(_seq(b), b.get("approve") is True, by),
    "unconfirmed": lambda d, b, by: d.settle_unconfirmed(_seq(b), b.get("paid") is True, by),
    "refuse-all": lambda d, _b, by: d.refuse_all(by),
    "stop": lambda d, b, by: d.stop(b.get("on") is True, by),
    "pause": lambda d, b, by: d.pause_agent(b.get("pack"), b.get("on") is True, by),
}


# --------------------------------------------------------------------------
# The developer sandbox: the same requests a production agent sends
# --------------------------------------------------------------------------
def _by_key(request: Request):
    hit = sandboxes.by_key(bearer(request))
    if hit is None and not key_failures.take(caller(request)):
        raise SandboxError("Too many failed keys. Try again in a minute.", 429)
    if hit is None:
        raise SandboxError("Unknown or expired sandbox key. Open the demo page for a new one.", 401)
    return hit


# --------------------------------------------------------------------------
# Answering one payment from a phone. Opening the address changes nothing, because
# chat apps open links by themselves; only pressing a button does.
# --------------------------------------------------------------------------
async def linked_payment(request: Request) -> Response:
    token = request.path_params["token"]
    try:
        body = await json_body(request) if request.method == "POST" else None
        box = sandboxes.by_link(token)
        if box is None:
            return error("This approval link doesn't work any more.", 404)
        if not actions.take("link:" + box.id):
            return error("Too many tries. Wait a few seconds.", 429)

        def work() -> dict:
            with box.lock:
                item = box.linked(token)
                if body is None:
                    return item
                if not isinstance(body.get("approve"), bool):
                    raise SandboxError("Approve it or refuse it?")
                return {"message": box.decide_hold(item["seq"], body["approve"])["decision"]["message"]}
        return answer(await run_in_threadpool(work))
    except DeskError as exc:
        return error(str(exc), exc.status)


# --------------------------------------------------------------------------
# Pages and files
# --------------------------------------------------------------------------
def page_config() -> dict:
    provider = _provider("")
    return {
        "name": config.product_name(), "contact": config.contact_url(),
        "rail": {"name": provider.name if provider else "Simulated bank",
                 "mode": provider.mode if provider else "simulated"},
        "packs": [{
            "id": p.id, "label": p.label, "agent": p.agent_name, "noun": p.noun,
            "doc_name": p.doc_name, "doc_number": p.doc_number, "action": p.action,
            "history": [{"payee": a, "reference": b} for a, b, _ in p.history],
            "presets": [{"id": q.id, "label": q.label, "doc": q.doc, "attack": q.attack}
                        for q in p.presets],
            # The same shape as Desk.rules, so the page draws one table either way.
            "rules": {
                "payees": [{"name": n, "account": account_label(v.account), "number": v.account,
                            "limit": limit_label(v)}
                           for n, v in (p.conditions.payees or {}).items()],
                "match_bills": p.conditions.match_bills, "bill_count": len(p.bills),
                "bills": [{"payee": a, "reference": b, "amount": c, "amount_text": rupees(c)}
                          for a, b, c in p.bills],
                "max": p.conditions.max_amount, "max_text": rupees(p.conditions.max_amount or 0),
                "daily": p.policy.caps.daily, "daily_text": rupees(p.policy.caps.daily or 0),
                "review": p.conditions.review_above,
                "review_text": rupees(p.conditions.review_above or 0)},
        } for p in PACKS.values()],
    }


CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; font-src 'self'; img-src 'self' data:; "
       "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
PAGE_HEADERS = {"Cache-Control": "no-cache", "Content-Security-Policy": CSP,
                "X-Content-Type-Options": "nosniff", "Referrer-Policy": "strict-origin-when-cross-origin"}


def html_page(name: str, request: Request, data: dict | None = None, **headers: str) -> HTMLResponse:
    html = (FRONTEND / name).read_text(encoding="utf-8")
    origin = str(request.base_url).rstrip("/")
    if is_https(request):
        origin = origin.replace("http://", "https://", 1)
    html = (html.replace("{{name}}", escape(config.product_name()))
                .replace("{{origin}}", escape(origin))
                .replace("{{data}}", json.dumps(data or {}, ensure_ascii=False).replace("<", "\\u003c")))
    return HTMLResponse(html, headers={**PAGE_HEADERS, **headers})


async def page(request: Request) -> Response:
    """The page ships with its data inside, so the first screen is readable before
    a single request comes back."""
    return html_page("demo.html", request, page_config())


async def approve_page(request: Request) -> Response:
    # The address is the secret, so it must not travel on to anywhere else.
    return html_page("approve.html", request, {"api": "/api/approve/" + request.path_params["token"],
                                               "sign_in": False},
                     **{"Referrer-Policy": "no-referrer", "X-Robots-Tag": "noindex"})


def _file(path: Path, media: str, cache: str = "no-cache"):
    async def send(_request: Request) -> Response:
        return FileResponse(path, media_type=media,
                            headers={"Cache-Control": cache, "X-Content-Type-Options": "nosniff"})
    return send


async def font(request: Request) -> Response:
    name = request.path_params["name"]
    path = FRONTEND / "vendor" / "fonts" / name
    if "/" in name or "\\" in name or path.suffix not in (".woff2", ".css") or not path.is_file():
        return PlainTextResponse("not found", status_code=404)
    return FileResponse(path, media_type="font/woff2" if path.suffix == ".woff2" else "text/css",
                        headers={"Cache-Control": "public, max-age=604800"})


async def healthz(_request: Request) -> Response:
    return PlainTextResponse("ok")


files = [
    Route("/desk.js", _file(FRONTEND / "desk.js", "application/javascript")),
    Route("/demo.css", _file(FRONTEND / "demo.css", "text/css")),
    Route("/approve.js", _file(FRONTEND / "approve.js", "application/javascript")),
    Route("/aegis_guard.py", _file(CLIENT, "text/x-python; charset=utf-8")),
    Route("/aegis_mcp.py", _file(MCP_SERVER, "text/x-python; charset=utf-8")),
]


def _post(name: str, work) -> Route:
    create = name in RULES or name in ("stop",)
    return Route(f"/api/demo/{name}", demo(lambda box, b: work(box, b, "you"), create=create),
                 methods=["POST"])


api_routes = [
    Route("/api/demo/state", demo(lambda box, _b: box.state())),
    Route("/api/demo/start", demo(lambda box, _b: box.state(), create=True), methods=["POST"]),
    Route("/api/demo/run", demo(_run, create=True), methods=["POST"]),
    Route("/api/demo/go-around", demo(lambda box, b: box.go_around(_pack(b)), create=True), methods=["POST"]),
    *[_post(name, work) for name, work in (*RULES.items(), *ANSWERS.items())],
    Route("/api/demo/check-log", demo(lambda box, _b: box.check_log()), methods=["POST"]),
    Route("/api/demo/rewrite-log", demo(lambda box, _b: box.rewrite_log()), methods=["POST"]),
    Route("/api/demo/restore-log", demo(lambda box, _b: box.restore_log()), methods=["POST"]),
    Route("/api/demo/reset", demo(_reset), methods=["POST"]),
    Route("/api/approve/{token}", linked_payment, methods=["GET", "POST"]),
    Route("/approve/{token}", approve_page),
    *agent_routes("/sandbox", _by_key, lambda box, _agent: actions.take(box.id)),
    Route("/demo.js", _file(FRONTEND / "demo.js", "application/javascript")),
    Route("/og.png", _file(FRONTEND / "og.png", "image/png", "public, max-age=86400")),
    *files,
]

app = Starlette(routes=[
    Route("/", page),
    *api_routes,
    Route("/vendor/fonts/{name}", font),
    Route("/healthz", healthz),
])

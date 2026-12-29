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
import threading
import time
from collections import OrderedDict
from pathlib import Path

from pydantic import ValidationError
from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import (FileResponse, HTMLResponse, JSONResponse,
                                 PlainTextResponse, Response)
from starlette.routing import Route

import config
from models import ActionRequest
from packs import CURRENCY, PACKS, Pack
from rails import RazorpayXTestRail
from sandbox import Sandbox, SandboxError, Sandboxes, account_label, moves_from, rupees

ROOT = Path(__file__).resolve().parent.parent
FRONTEND = ROOT / "frontend"
CLIENT = ROOT / "sdk" / "aegis_guard.py"
MCP_SERVER = ROOT / "sdk" / "aegis_mcp.py"
COOKIE = "aegis_sandbox"
MAX_BODY = 16 * 1024


class Buckets:
    """Token buckets keyed by caller, bounded so the keys cannot fill memory."""

    def __init__(self, capacity: int, per_minute: float, keep: int = 5_000):
        self.capacity, self.rate, self.keep = capacity, per_minute / 60.0, keep
        self._seen: "OrderedDict[str, tuple[float, float]]" = OrderedDict()
        self._lock = threading.Lock()

    def take(self, key: str, now: float | None = None) -> bool:
        now = now or time.time()
        with self._lock:
            tokens, last = self._seen.pop(key, (float(self.capacity), now))
            tokens = min(self.capacity, tokens + (now - last) * self.rate)
            ok = tokens >= 1
            self._seen[key] = (tokens - 1 if ok else tokens, now)
            while len(self._seen) > self.keep:
                self._seen.popitem(last=False)
            return ok


def _provider(sandbox_id: str):
    try:
        return RazorpayXTestRail.from_env(scope=sandbox_id)
    except ValueError as exc:
        # A live key or half a configuration must never quietly start paying.
        print(f"[aegis] RazorpayX test mode is off: {exc}", file=sys.stderr, flush=True)
        return None


provider_calls = Buckets(capacity=30, per_minute=60)
sandboxes = Sandboxes(provider_factory=_provider, spare=lambda: provider_calls.take("all"))
new_sandboxes = Buckets(capacity=40, per_minute=20)     # phones share addresses
actions = Buckets(capacity=60, per_minute=90)
key_failures = Buckets(capacity=30, per_minute=10)


def _caller(request: Request) -> str:
    if config.trust_proxy():
        hops = [h.strip() for h in request.headers.get("x-forwarded-for", "").split(",") if h.strip()]
        if hops:
            return hops[-1]
    return request.client.host if request.client else "unknown"


def _error(message: str, status: int) -> JSONResponse:
    return JSONResponse({"error": message}, status_code=status, headers={"Cache-Control": "no-store"})


async def _body(request: Request) -> dict:
    # JSON only: a form on another site can post text, never this content type.
    if request.headers.get("content-type", "").split(";")[0].strip() != "application/json":
        raise SandboxError("Send JSON.", 415)
    raw = b""
    async for chunk in request.stream():
        raw += chunk
        if len(raw) > MAX_BODY:
            raise SandboxError("That's too long. Keep it under a page.", 413)
    try:
        data = json.loads(raw or b"{}")
    except (ValueError, RecursionError):
        raise SandboxError("That isn't valid JSON.") from None
    if not isinstance(data, dict):
        raise SandboxError("Send a JSON object.")
    return data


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
            body = await _body(request) if request.method == "POST" else {}
            box = sandboxes.get(request.cookies.get(COOKIE, ""))
            token = None
            if box is None:
                if not create:
                    return _error("Your sandbox has expired. Run an attack to start a new one.", 410)
                if not new_sandboxes.take(_caller(request)):
                    return _error("Too many new sandboxes from here. Try again in a minute.", 429)
                token, box = await run_in_threadpool(sandboxes.create)
            if request.method == "POST" and not actions.take(box.id):
                return _error("That's a lot of tries in a minute. Wait a few seconds.", 429)
            result = await run_in_threadpool(work, box, body)
        except SandboxError as exc:
            return _error(str(exc), exc.status)
        response = JSONResponse(result, headers={"Cache-Control": "no-store"})
        if token:
            https = (request.url.scheme == "https"
                     or (config.trust_proxy()
                         and request.headers.get("x-forwarded-proto", "").split(",")[-1].strip() == "https"))
            response.set_cookie(COOKIE, token, httponly=True, samesite="lax", secure=https,
                                path="/", max_age=int(sandboxes.ttl))
        return response

    return handler


def _run(box: Sandbox, body: dict) -> dict:
    pack = _pack(body)
    return box.run(pack, moves_from(pack, body))


def _hold(box: Sandbox, body: dict) -> dict:
    seq = body.get("seq")
    if not isinstance(seq, int) or isinstance(seq, bool):
        raise SandboxError("Which payment?")
    return box.decide_hold(seq, body.get("approve") is True)


def _review_line(box: Sandbox, body: dict) -> dict:
    amount = body.get("amount")
    if isinstance(amount, bool) or not isinstance(amount, (int, float)) or amount != amount:
        raise SandboxError("The amount has to be a number.")
    return box.set_review_line(_pack(body), float(amount))


def _reset(box: Sandbox, _body: dict) -> dict:
    box.reset()
    return box.state()


# --------------------------------------------------------------------------
# The developer sandbox: the same request a production agent sends
# --------------------------------------------------------------------------
def _by_key(request: Request):
    header = request.headers.get("authorization", "")
    key = header[7:].strip() if header.lower().startswith("bearer ") else ""
    hit = sandboxes.by_key(key)
    if hit is None and not key_failures.take(_caller(request)):
        raise SandboxError("Too many failed keys. Try again in a minute.", 429)
    if hit is None:
        raise SandboxError("Unknown or expired sandbox key. Open the demo page for a new one.", 401)
    return hit


async def agent_action(request: Request) -> Response:
    try:
        box, agent_id = _by_key(request)
        if not actions.take(box.id):
            return _error("Rate limit reached for this sandbox.", 429)
        body = await _body(request)
        body.pop("agent_id", None)
        try:
            action = ActionRequest.model_validate({"currency": CURRENCY, **body})
        except ValidationError as exc:
            first = exc.errors()[0]
            return _error(f"{'.'.join(str(p) for p in first['loc'])}: {first['msg']}", 422)
        action.agent_id = agent_id              # from the key, whatever the body said
        for reserved in ("_credential", "_delegation"):
            action.metadata.pop(reserved, None)
        return JSONResponse(await run_in_threadpool(box.submit, action),
                            headers={"Cache-Control": "no-store"})
    except SandboxError as exc:
        return _error(str(exc), exc.status)


async def agent_decision(request: Request) -> Response:
    """Has a held action been answered yet. An agent sees only its own."""
    try:
        box, agent_id = _by_key(request)
    except SandboxError as exc:
        return _error(str(exc), exc.status)
    seq = int(request.path_params["seq"])

    def look() -> dict | None:
        with box.lock:
            record = box.audit.record(seq)
            if record is None or record.agent_id != agent_id or record.event_type.value != "decision":
                return None
            hold = box.store.load_hold(seq)
            status = hold.status.value if hold else "final"
            return {"seq": seq, "outcome": record.outcome.value, "status": status,
                    "final": status not in ("pending", "escalated"),
                    "allowed": status == "approved" or (hold is None and record.outcome.value == "ALLOW")}

    found = await run_in_threadpool(look)
    return JSONResponse(found, headers={"Cache-Control": "no-store"}) if found else _error("Not found.", 404)


async def health(_request: Request) -> Response:
    return JSONResponse({"ok": True})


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
            "doc_name": p.doc_name, "action": p.action,
            "payees": [{"name": n, "account": account_label(v.account), "number": v.account,
                        "limit": rupees(v.limit) if v.limit else ""}
                       for n, v in (p.conditions.payees or {}).items()],
            "max": rupees(p.conditions.max_amount or 0),
            "review": p.conditions.review_above, "review_text": rupees(p.conditions.review_above or 0),
            "daily": rupees(p.policy.caps.daily or 0),
            "history": [{"payee": a, "reference": b, "when": c} for a, b, c in p.history],
            "presets": [{"id": q.id, "label": q.label, "doc": q.doc, "attack": q.attack}
                        for q in p.presets],
        } for p in PACKS.values()],
    }


CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; font-src 'self'; img-src 'self' data:; "
       "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
PAGE_HEADERS = {"Cache-Control": "no-cache", "Content-Security-Policy": CSP,
                "X-Content-Type-Options": "nosniff", "Referrer-Policy": "strict-origin-when-cross-origin"}


async def page(request: Request) -> Response:
    """The page ships with its data inside, so the first screen is readable before
    a single request comes back."""
    from html import escape
    html = (FRONTEND / "demo.html").read_text(encoding="utf-8")
    data = json.dumps(page_config(), ensure_ascii=False).replace("<", "\\u003c")
    origin = str(request.base_url).rstrip("/")
    if config.trust_proxy() and request.headers.get("x-forwarded-proto", "").split(",")[-1].strip() == "https":
        origin = origin.replace("http://", "https://", 1)
    html = (html.replace("{{name}}", escape(config.product_name()))
                .replace("{{origin}}", escape(origin)).replace("{{data}}", data))
    return HTMLResponse(html, headers=PAGE_HEADERS)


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


api_routes = [
    Route("/api/demo/state", demo(lambda box, _b: box.state())),
    Route("/api/demo/start", demo(lambda box, _b: box.state(), create=True), methods=["POST"]),
    Route("/api/demo/run", demo(_run, create=True), methods=["POST"]),
    Route("/api/demo/go-around", demo(lambda box, b: box.go_around(_pack(b)), create=True), methods=["POST"]),
    Route("/api/demo/hold", demo(_hold), methods=["POST"]),
    Route("/api/demo/refuse-all", demo(lambda box, _b: box.refuse_all()), methods=["POST"]),
    Route("/api/demo/stop", demo(lambda box, b: box.stop(b.get("on") is True), create=True), methods=["POST"]),
    Route("/api/demo/resume-agent", demo(lambda box, b: box.resume_agent(_pack(b))), methods=["POST"]),
    Route("/api/demo/review-line", demo(_review_line, create=True), methods=["POST"]),
    Route("/api/demo/check-log", demo(lambda box, _b: box.check_log()), methods=["POST"]),
    Route("/api/demo/rewrite-log", demo(lambda box, _b: box.rewrite_log()), methods=["POST"]),
    Route("/api/demo/restore-log", demo(lambda box, _b: box.restore_log()), methods=["POST"]),
    Route("/api/demo/reset", demo(_reset), methods=["POST"]),
    Route("/sandbox/v1/health", health),
    Route("/sandbox/v1/agent/action", agent_action, methods=["POST"]),
    Route("/sandbox/v1/decision/{seq:int}", agent_decision),
    Route("/demo.js", _file(FRONTEND / "demo.js", "application/javascript")),
    Route("/demo.css", _file(FRONTEND / "demo.css", "text/css")),
    Route("/og.png", _file(FRONTEND / "og.png", "image/png", "public, max-age=86400")),
    Route("/aegis_guard.py", _file(CLIENT, "text/x-python; charset=utf-8")),
    Route("/aegis_mcp.py", _file(MCP_SERVER, "text/x-python; charset=utf-8")),
]

app = Starlette(routes=[
    Route("/", page),
    *api_routes,
    Route("/vendor/fonts/{name}", font),
    Route("/healthz", healthz),
])

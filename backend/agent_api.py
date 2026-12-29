"""What an agent, or the code around it, can call. The public sandbox and a
company's own Aegis serve exactly these addresses, so a client that worked in one
works in the other.

    POST {prefix}/v1/agent/action            ask for one payment
    GET  {prefix}/v1/payees                  the names this agent may pay
    GET  {prefix}/v1/decision/{seq}          has a person answered yet
    POST {prefix}/v1/decision/{seq}/claim    start a payment a person approved, once
    POST {prefix}/v1/decision/{seq}/result   say whether your code paid it
"""
from __future__ import annotations

import json
import threading
import time
from collections import OrderedDict
from typing import Callable

from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

import config
from desk import Desk, DeskError
from models import ActionRequest
from packs import CURRENCY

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


def caller(request: Request) -> str:
    if config.trust_proxy():
        hops = [h.strip() for h in request.headers.get("x-forwarded-for", "").split(",") if h.strip()]
        if hops:
            return hops[-1]
    return request.client.host if request.client else "unknown"


def is_https(request: Request) -> bool:
    return request.url.scheme == "https" or (
        config.trust_proxy()
        and request.headers.get("x-forwarded-proto", "").split(",")[-1].strip() == "https")


def error(message: str, status: int) -> JSONResponse:
    return JSONResponse({"error": message}, status_code=status, headers={"Cache-Control": "no-store"})


def answer(data) -> JSONResponse:
    return JSONResponse(data, headers={"Cache-Control": "no-store"})


async def json_body(request: Request, limit: int = MAX_BODY) -> dict:
    # JSON only: a form on another site can post text, never this content type.
    if request.headers.get("content-type", "").split(";")[0].strip() != "application/json":
        raise DeskError("Send JSON.", 415)
    raw = b""
    async for chunk in request.stream():
        raw += chunk
        if len(raw) > limit:
            raise DeskError("That's too long. Keep it under a page.", 413)
    try:
        data = json.loads(raw or b"{}")
    except (ValueError, RecursionError):
        raise DeskError("That isn't valid JSON.") from None
    if not isinstance(data, dict):
        raise DeskError("Send a JSON object.")
    return data


def agent_routes(prefix: str, by_key: Callable[[Request], tuple[Desk, str]],
                 allow: Callable[[Desk, str], bool]) -> list[Route]:
    """`by_key` turns a request's key into a desk and an agent, or raises. Whatever
    the body says about who is asking is thrown away."""

    def handler(work: Callable[[Desk, str, Request, dict], dict], *, asks: bool = False):
        async def handle(request: Request) -> Response:
            try:
                desk, agent_id = by_key(request)
                if asks and not allow(desk, agent_id):
                    return error("Too many requests. Wait a few seconds.", 429)
                body = await json_body(request) if request.method == "POST" else {}

                def locked() -> dict:
                    with desk.lock:
                        return work(desk, agent_id, request, body)
                return answer(await run_in_threadpool(locked))
            except DeskError as exc:
                return error(str(exc), exc.status)
        return handle

    def act(desk: Desk, agent_id: str, _request: Request, body: dict) -> dict:
        body.pop("agent_id", None)
        try:
            action = ActionRequest.model_validate({"currency": CURRENCY, **body})
        except ValidationError as exc:
            first = exc.errors()[0]
            raise DeskError(f"{'.'.join(str(p) for p in first['loc'])}: {first['msg']}", 422) from None
        action.agent_id = agent_id
        if action.request_id:                # two agents may pick the same one
            action.request_id = f"{agent_id}:{action.request_id}"[:200]
        for reserved in ("_credential", "_delegation"):
            action.metadata.pop(reserved, None)
        return desk.submit(action)

    def decision(desk: Desk, agent_id: str, request: Request, _body: dict) -> dict:
        """An agent sees only its own."""
        seq = int(request.path_params["seq"])
        record = desk.audit.record(seq)
        if record is None or record.agent_id != agent_id or record.event_type.value != "decision":
            raise DeskError("Not found.", 404)
        desk.gateway.expire_holds()
        hold = desk.store.load_hold(seq)
        status = hold.status.value if hold else "final"
        return {"seq": seq, "outcome": record.outcome.value, "status": status,
                "final": status not in ("pending", "escalated"),
                "allowed": status == "approved" or (hold is None and record.outcome.value == "ALLOW")}

    def result(desk: Desk, agent_id: str, request: Request, body: dict) -> dict:
        if not isinstance(body.get("ok"), bool):
            raise DeskError("Say ok: true or ok: false.", 422)
        return desk.report(int(request.path_params["seq"]), agent_id, body["ok"],
                           str(body.get("note") or ""))

    def payees(desk: Desk, agent_id: str, _request: Request, _body: dict) -> dict:
        cond = desk.conditions(agent_id)
        return {"payees": sorted((cond.payees or {}) if cond else [])}

    async def health(_request: Request) -> Response:
        return JSONResponse({"ok": True})

    return [
        Route(prefix + "/v1/health", health),
        Route(prefix + "/v1/agent/action", handler(act, asks=True), methods=["POST"]),
        Route(prefix + "/v1/payees", handler(payees)),
        Route(prefix + "/v1/decision/{seq:int}", handler(decision)),
        Route(prefix + "/v1/decision/{seq:int}/claim", handler(
            lambda d, a, r, _b: d.claim(int(r.path_params["seq"]), a)), methods=["POST"]),
        Route(prefix + "/v1/decision/{seq:int}/result", handler(result), methods=["POST"]),
    ]


def bearer(request: Request) -> str:
    header = request.headers.get("authorization", "")
    return header[7:].strip() if header.lower().startswith("bearer ") else ""

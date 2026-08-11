"""Aegis — FastAPI app.

One process serves the enforcement gateway, the admin/control API, the audit
API, the live WebSocket feed, and the operator dashboard. No external services.

Every surface here is authenticated. Agents present a bearer token and their
identity is derived from it, never from the request body. Operators log in and
carry a role, and the role matrix decides what they can reach — a risk officer
authors policy but cannot release a payment, an approver releases payments but
cannot touch policy, an auditor can export everything and mutate nothing.

Run from the backend/ folder:
    python -m uvicorn main:app --host 127.0.0.1 --port 8000
"""
from __future__ import annotations

import asyncio
import csv
import io
import json
import time
from collections import deque
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional

from fastapi import (Depends, FastAPI, HTTPException, Query, Request, Response,
                     WebSocket, WebSocketDisconnect)
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from pydantic import BaseModel

import auth as auth_mod
import demo as demo_mod
from audit import AuditLog
from auth import (Authenticator, Principal, permissions_for)
from control import ControlPlane
from fx import FXTable
from gateway import Gateway
from incidents import IncidentEngine
from ledger import Ledger
from models import (ActionRequest, ActorType, EventType, GovernanceConfig,
                    OfflineGrant, Outcome, Policy, Role)
from policy_engine import validate_policy
from seed import (seed_accounts, seed_agent_tokens, seed_config, seed_operators,
                  seed_policies)
from simulate import simulate_policy
from spend import SpendTracker
from store import Store

FRONTEND = Path(__file__).resolve().parent.parent / "frontend"
MAX_BODY_BYTES = 64 * 1024          # nothing legitimate here is larger
ALLOWED_ORIGINS = ["http://127.0.0.1:8000", "http://localhost:8000"]

@asynccontextmanager
async def lifespan(_app: FastAPI):
    _build_state()
    # The incident engine runs inside the decision, on a worker thread. Give it a
    # way back onto the event loop so an opened incident reaches the console the
    # moment it happens, without polling the incident table per request.
    loop = asyncio.get_running_loop()

    def announce(incident) -> None:
        asyncio.run_coroutine_threadsafe(ws_manager.broadcast(
            {"type": "incidents", "data": [i.model_dump(mode="json")
                                           for i in S.incidents.open_incidents()]}), loop)

    S.incidents.on_incident = announce
    if auth_mod.using_dev_secret():
        print("[aegis] WARNING: AEGIS_SECRET is unset, using the development pepper. "
              "Set it before any deployment.", flush=True)
    yield


app = FastAPI(title="Aegis — Governance Control Plane for Financial Agents",
              lifespan=lifespan)
# Same-origin only, with credentials. The previous allow_origins=["*"] plus no
# auth meant any page the operator visited could drive the kill switch.
app.add_middleware(CORSMiddleware, allow_origins=ALLOWED_ORIGINS,
                   allow_credentials=True, allow_methods=["GET", "POST", "PUT", "DELETE"],
                   allow_headers=["Authorization", "Content-Type"])


# --------------------------------------------------------------------------
# App state (built at startup)
# --------------------------------------------------------------------------
class Metrics:
    """Aegis is a governance product; it should be able to observe itself."""

    def __init__(self) -> None:
        self.latencies: deque[float] = deque(maxlen=5000)
        self.auth_failures = 0
        self.rate_limited = 0
        self.started_at = time.time()

    def record(self, latency_ms: float) -> None:
        self.latencies.append(latency_ms)

    def percentiles(self) -> dict:
        if not self.latencies:
            return {"p50": 0.0, "p95": 0.0, "p99": 0.0, "n": 0}
        s = sorted(self.latencies)
        at = lambda q: s[min(len(s) - 1, int(q * (len(s) - 1)))]
        return {"p50": round(at(0.50), 4), "p95": round(at(0.95), 4),
                "p99": round(at(0.99), 4), "n": len(s)}


class RateLimiter:
    """Per-principal token bucket. One noisy client could previously stall every
    agent in the fleet; now it stalls only itself."""

    def __init__(self, capacity: int = 120, refill_per_second: float = 60.0):
        self.capacity = capacity
        self.refill = refill_per_second
        self._buckets: dict[str, tuple[float, float]] = {}

    def allow(self, key: str, now: Optional[float] = None) -> bool:
        now = now or time.time()
        tokens, last = self._buckets.get(key, (float(self.capacity), now))
        tokens = min(self.capacity, tokens + (now - last) * self.refill)
        if tokens < 1.0:
            self._buckets[key] = (tokens, now)
            return False
        self._buckets[key] = (tokens - 1.0, now)
        return True


class AppState:
    store: Store
    gateway: Gateway
    control: ControlPlane
    spend: SpendTracker
    audit: AuditLog
    config: GovernanceConfig
    policies: dict[str, Policy]
    authn: Authenticator
    fx: FXTable
    ledger: Ledger
    incidents: IncidentEngine
    metrics: Metrics
    limiter: RateLimiter
    agent_limiter: RateLimiter


S = AppState()


class WSManager:
    def __init__(self) -> None:
        self.active: list[WebSocket] = []
        self._lock = asyncio.Lock()

    async def connect(self, ws: WebSocket) -> None:
        await ws.accept()
        async with self._lock:
            self.active.append(ws)

    def disconnect(self, ws: WebSocket) -> None:
        if ws in self.active:
            self.active.remove(ws)

    async def broadcast(self, message: dict) -> None:
        dead = []
        for ws in list(self.active):
            try:
                await ws.send_json(message)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.disconnect(ws)


ws_manager = WSManager()


def _build_state() -> None:
    store = Store()
    S.store = store
    S.authn = Authenticator(store)
    S.metrics = Metrics()
    S.limiter = RateLimiter(capacity=240, refill_per_second=120)
    S.agent_limiter = RateLimiter(capacity=600, refill_per_second=300)

    if store.is_empty():
        policies = seed_policies()
        for p in policies:
            store.save_policy(p)
        store.save_config(seed_config())
        for acct in seed_accounts():
            store.save_account(acct)
        for op in seed_operators(auth_mod.hash_password):
            store.save_operator(op)
        seed_agent_tokens(S.authn, policies)
        for currency, rate in FXTable().as_dict().items():
            store.save_rate(currency, rate)

    S.policies = store.load_policies()
    S.config = store.load_config() or seed_config()
    S.fx = FXTable(store.load_rates() or None)
    S.control = ControlPlane(store)
    S.spend = SpendTracker(S.config.fleet_daily_cap, store)
    S.audit = AuditLog(store)
    S.ledger = Ledger(store)
    S.incidents = IncidentEngine(store, S.control, S.audit, S.config)
    S.gateway = Gateway(policies=S.policies, spend=S.spend, control=S.control,
                        audit=S.audit, config=S.config, store=store, fx=S.fx,
                        ledger=S.ledger, incidents=S.incidents)
    # A restart is not a free rate-limit reset either.
    S.spend.rehydrate_velocity(S.audit.recent_velocity_events(), time.time())
    store.purge_expired_sessions(time.time())


# --------------------------------------------------------------------------
# Middleware: body size cap
# --------------------------------------------------------------------------
class BodySizeLimit:
    """Raw ASGI, deliberately. Starlette's BaseHTTPMiddleware wraps every request
    in an anyio task group and a streaming bridge, which cost more per request
    than the entire enforcement pipeline. On the hot path that overhead is the
    product's headline number, so this stays a plain ASGI callable."""

    def __init__(self, app, max_bytes: int):
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            for name, value in scope.get("headers", ()):
                if name == b"content-length" and value.isdigit() and int(value) > self.max_bytes:
                    await JSONResponse({"detail": "request body too large"},
                                       status_code=413)(scope, receive, send)
                    return
        await self.app(scope, receive, send)


app.add_middleware(BodySizeLimit, max_bytes=MAX_BODY_BYTES)


# --------------------------------------------------------------------------
# Authentication dependencies
# --------------------------------------------------------------------------
def _bearer(request: Request) -> str:
    header = request.headers.get("authorization", "")
    return header[7:].strip() if header.lower().startswith("bearer ") else ""


async def current_agent(request: Request) -> str:
    """The ONLY source of agent identity. `agent_id` in the body is ignored.

    Async on purpose: a sync dependency is dispatched to the threadpool by
    FastAPI, and the lookup is an in-memory cache hit, so the handoff cost more
    than the work."""
    token = _bearer(request)
    agent_id = S.authn.agent_from_token(token)
    if not agent_id:
        S.metrics.auth_failures += 1
        S.incidents.record_auth_failure(time.time())
        raise HTTPException(status_code=401, detail="invalid or missing agent token")
    return agent_id


def current_operator(request: Request) -> Principal:
    token = _bearer(request) or request.cookies.get("aegis_session", "")
    principal = S.authn.operator_from_session(token)
    if principal is None:
        S.metrics.auth_failures += 1
        raise HTTPException(status_code=401, detail="operator session required")
    return principal


def requires(permission: str):
    def dep(request: Request) -> Principal:
        principal = current_operator(request)
        if not principal.can(permission):
            raise HTTPException(
                status_code=403,
                detail=(f"role '{principal.role.value}' lacks '{permission}'. "
                        f"This role can: {', '.join(permissions_for(principal.role))}"))
        if not S.limiter.allow(f"op:{principal.id}"):
            S.metrics.rate_limited += 1
            raise HTTPException(status_code=429, detail="rate limit exceeded")
        return principal
    return dep


def _audit_operator(principal: Principal, *, event_type: EventType, agent_id: str,
                    action: str, reason: str, outcome: Outcome = Outcome.ALLOW) -> None:
    """Operator actions belong in the same hash chain as agent actions. A
    regulator cares more about who raised the cap than which invoice paid."""
    try:
        S.audit.append_event(actor_type=ActorType.OPERATOR, actor_id=principal.id,
                             event_type=event_type, agent_id=agent_id, action=action,
                             reason=reason, outcome=outcome)
    except Exception as exc:                     # never lose the action itself
        print(f"[aegis][AUDIT-WRITE-FAILURE] operator event lost: {exc}", flush=True)


# --------------------------------------------------------------------------
# Auth endpoints
# --------------------------------------------------------------------------
class LoginBody(BaseModel):
    username: str
    password: str


@app.post("/auth/login")
async def login(body: LoginBody, request: Request, response: Response):
    client = request.client.host if request.client else "unknown"
    if not S.limiter.allow(f"login:{client}"):
        raise HTTPException(status_code=429, detail="too many login attempts")
    result = S.authn.login(body.username, body.password)
    if result is None:
        S.metrics.auth_failures += 1
        S.incidents.record_auth_failure(time.time())
        S.audit.append_event(actor_type=ActorType.SYSTEM, actor_id=body.username,
                             event_type=EventType.AUTH, agent_id="",
                             action="auth.login_failed", outcome=Outcome.DENY,
                             reason=f"failed login for '{body.username}' from {client}")
        raise HTTPException(status_code=401, detail="invalid credentials")
    token, op = result
    response.set_cookie("aegis_session", token, httponly=True, samesite="strict",
                        max_age=auth_mod.SESSION_TTL_SECONDS, path="/")
    S.audit.append_event(actor_type=ActorType.OPERATOR, actor_id=op.username,
                         event_type=EventType.AUTH, agent_id="", action="auth.login",
                         reason=f"{op.display_name} signed in as {op.role.value}")
    return {"token": token, "username": op.username, "display_name": op.display_name,
            "role": op.role.value, "permissions": permissions_for(op.role)}


@app.post("/auth/logout")
async def logout(request: Request, response: Response):
    token = _bearer(request) or request.cookies.get("aegis_session", "")
    principal = S.authn.operator_from_session(token)
    if principal:
        S.audit.append_event(actor_type=ActorType.OPERATOR, actor_id=principal.id,
                             event_type=EventType.AUTH, agent_id="",
                             action="auth.logout", reason="signed out")
    S.authn.logout(token)
    response.delete_cookie("aegis_session", path="/")
    return {"ok": True}


@app.get("/auth/me")
async def me(principal: Principal = Depends(current_operator)):
    return {"username": principal.id, "display_name": principal.display_name,
            "role": principal.role.value, "permissions": permissions_for(principal.role)}


@app.get("/auth/personas")
async def personas():
    """The role matrix, so the console can show what each persona may do. No
    credentials, no secrets — just the shape of the control."""
    return {r.value: permissions_for(r) for r in Role}


# --------------------------------------------------------------------------
# Enforcement gateway (the PEP)
# --------------------------------------------------------------------------
@app.get("/v1/health")
async def health():
    """Agents poll this to decide fail-closed behavior. If it does not answer,
    the SDK denies locally and falls back to a signed offline grant if it holds
    one."""
    return {"ok": True, "service": "aegis", "halted": S.control.is_halted(),
            "uptime_s": round(time.time() - S.metrics.started_at, 1)}


@app.post("/v1/agent/action")
async def agent_action(req: ActionRequest, agent_id: str = Depends(current_agent)):
    if not S.agent_limiter.allow(f"agent:{agent_id}"):
        S.metrics.rate_limited += 1
        raise HTTPException(status_code=429, detail="rate limit exceeded")
    # Identity comes from the token. Whatever the body claimed is discarded.
    req.agent_id = agent_id
    # decide() is synchronous and includes a SQLite write; running it on the
    # event loop blocked the WebSocket feed and every admin request behind each
    # decision, so the operator lost visibility exactly when volume spiked.
    decision = await run_in_threadpool(S.gateway.decide, req)
    S.metrics.record(decision.latency_ms)
    await ws_manager.broadcast({"type": "decision", "data": decision.model_dump(mode="json")})
    # Incidents are pushed by the engine's callback when one actually opens.
    # Querying the incident table on every action put a database round trip on
    # the hot path to answer a question whose answer almost never changes.
    return decision


@app.get("/v1/decision/{seq}")
async def decision_detail(seq: int, request: Request):
    """The per-control trace. This array was computed on every decision from day
    one and rendered nowhere; it is the most persuasive artifact in the product."""
    try:
        principal = current_operator(request)
        if not principal.can(auth_mod.P_VIEW):
            raise HTTPException(status_code=403, detail="not permitted")
    except HTTPException:
        # An agent may fetch the trace for its own decision, and nothing else.
        agent_id = await current_agent(request)
        rec = S.audit.record(seq)
        if rec is None or rec.agent_id != agent_id:
            raise HTTPException(status_code=404, detail="decision not found")
        return rec.model_dump(mode="json")
    rec = S.audit.record(seq)
    if rec is None:
        raise HTTPException(status_code=404, detail="decision not found")
    out = rec.model_dump(mode="json")
    hold = S.store.load_hold(seq)
    if hold:
        out["hold"] = hold.model_dump(mode="json")
    out["ledger"] = [e.model_dump(mode="json") for e in S.store.ledger_entries(limit=500)
                     if e.audit_seq == seq]
    return out


# --------------------------------------------------------------------------
# Offline grants — the "what if Aegis is down" answer
# --------------------------------------------------------------------------
class GrantBody(BaseModel):
    max_total_usd: float = 25_000.0
    max_count: int = 5
    actions: list[str] = ["payment.send"]
    ttl_seconds: int = 900


@app.post("/admin/agent/{agent_id}/offline-grant")
async def issue_offline_grant(agent_id: str, body: GrantBody,
                              principal: Principal = Depends(requires(auth_mod.P_GRANT_ISSUE))):
    if agent_id not in S.policies:
        raise HTTPException(status_code=404, detail="unknown agent")
    grant = auth_mod.issue_grant(S.store, agent_id, max_total_usd=body.max_total_usd,
                                 max_count=body.max_count, actions=body.actions,
                                 ttl_seconds=body.ttl_seconds)
    _audit_operator(principal, event_type=EventType.POLICY, agent_id=agent_id,
                    action="grant.issue",
                    reason=(f"Offline grant {grant.grant_id}: up to "
                            f"{body.max_total_usd:,.0f} USD across {body.max_count} "
                            f"actions for {body.ttl_seconds}s"))
    await ws_manager.broadcast({"type": "control", "data": {"event": "grant_issued",
                                                            "agent_id": agent_id}})
    return grant.model_dump(mode="json")


@app.get("/v1/agent/offline-grant")
async def my_offline_grant(agent_id: str = Depends(current_agent)):
    now = time.time()
    grants = [g for g in S.store.offline_grants(agent_id) if g["expires_at"] > now]
    return {"agent_id": agent_id,
            "grants": [json.loads(g["grant_json"]) for g in grants],
            "posture": "fail-closed",
            "note": ("If the PEP is unreachable the SDK denies. A grant is the only "
                     "authority to act during an outage, and every action taken under "
                     "it must be reconciled when the PEP returns.")}


class ReconcileBody(BaseModel):
    grant: OfflineGrant
    actions: list[ActionRequest]


@app.post("/v1/agent/reconcile")
async def reconcile_offline(body: ReconcileBody, agent_id: str = Depends(current_agent)):
    """Actions an agent took under a signed grant while the PEP was unreachable.
    They are validated against the envelope and written into the chain, so an
    outage leaves an auditable record rather than a hole."""
    if body.grant.agent_id != agent_id:
        raise HTTPException(status_code=403, detail="grant belongs to another agent")
    ok, why = auth_mod.verify_grant(body.grant)
    if not ok:
        raise HTTPException(status_code=400, detail=why)
    stored = next((g for g in S.store.offline_grants(agent_id)
                   if g["grant_id"] == body.grant.grant_id), None)
    if stored is None:
        raise HTTPException(status_code=404, detail="unknown grant")

    consumed_usd = stored["consumed_usd"]
    consumed_n = stored["consumed_count"]
    results = []
    for action in body.actions:
        action.agent_id = agent_id
        amount_usd = S.fx.to_usd(action.amount, action.currency)
        within = (action.action in body.grant.actions
                  and consumed_n + 1 <= body.grant.max_count
                  and consumed_usd + amount_usd <= body.grant.max_total_usd)
        outcome = Outcome.ALLOW if within else Outcome.DENY
        reason = ("Reconciled: taken under offline grant "
                  f"{body.grant.grant_id} during a PEP outage" if within else
                  "Reconciled: OUTSIDE the offline grant envelope, flagged as a breach")
        rec = S.audit.append(
            agent_id=agent_id, action=action.action, amount=action.amount,
            currency=action.currency, counterparty=action.counterparty, mcc=action.mcc,
            outcome=outcome, reason=reason, policy_id=agent_id, risk_score=0,
            amount_usd=amount_usd, actor_type=ActorType.AGENT, actor_id=agent_id,
            event_type=EventType.DECISION, request_id=action.request_id)
        if within:
            consumed_usd += amount_usd
            consumed_n += 1
            S.store.consume_offline_grant(body.grant.grant_id, amount_usd)
            S.spend.reserve(agent_id, amount_usd, action.mcc, time.time())
        else:
            S.incidents.record_decision(agent_id, Outcome.DENY, time.time())
        results.append({"seq": rec.seq, "outcome": outcome.value, "reason": reason})
    return {"reconciled": len(results), "results": results}


# --------------------------------------------------------------------------
# Admin / control plane
# --------------------------------------------------------------------------
def _agents_summary() -> list[dict]:
    out = []
    for aid, p in S.policies.items():
        out.append({
            "agent_id": aid, "name": p.name, "description": p.description,
            "actions": sorted(p.allowed_actions()),
            "caps": p.caps.model_dump(),
            "sod_conflicts": p.sod_conflicts,
            "revoked": S.control.is_revoked(aid),
            "revoke_reason": S.control.revocation_reason(aid),
            "daily_spent": S.spend.agent_spent(aid),
            "mcc_spent": S.spend.agent_mcc_spent(aid),
            "policy_version": p.version,
        })
    return out


def admin_state() -> dict:
    return {
        "agents": _agents_summary(),
        "control": S.control.status(),
        "config": S.config.model_dump(),
        "spend": S.spend.fleet_snapshot(),
        "counts": S.audit.counts(),
        "pending": S.gateway.pending_list(),
        "incidents": [i.model_dump(mode="json") for i in S.incidents.open_incidents()],
        "accounts": [a.model_dump(mode="json") for a in S.ledger.accounts()],
        "server_time": time.time(),
    }


@app.get("/admin/state")
async def get_admin_state(principal: Principal = Depends(requires(auth_mod.P_VIEW))):
    S.gateway.expire_holds()
    return admin_state()


@app.get("/admin/metrics")
async def metrics(principal: Principal = Depends(requires(auth_mod.P_VIEW))):
    now = time.time()
    holds = S.gateway.pending_list()
    return {
        "decisions": S.audit.counts(),
        "decision_latency_ms": S.metrics.percentiles(),
        "hold_queue": {"depth": len(holds),
                       "oldest_age_s": round(now - min([h["created_at"] for h in holds],
                                                       default=now), 1)},
        "auth_failures": S.metrics.auth_failures,
        "rate_limited": S.metrics.rate_limited,
        "audit_write_failures": S.audit.write_failures,
        "open_incidents": len(S.incidents.open_incidents()),
        "cap_utilization": {
            a["agent_id"]: (round(a["daily_spent"] / a["caps"]["daily"], 4)
                            if a["caps"].get("daily") else None)
            for a in _agents_summary()},
        "fleet_utilization": (round(S.spend.fleet_snapshot()["fleet_daily"]
                                    / S.config.fleet_daily_cap, 4)
                              if S.config.fleet_daily_cap else None),
        "uptime_s": round(now - S.metrics.started_at, 1),
    }


# ---- policy --------------------------------------------------------------
@app.get("/admin/policy/{agent_id}")
async def get_policy(agent_id: str, principal: Principal = Depends(requires(auth_mod.P_VIEW))):
    p = S.policies.get(agent_id)
    if not p:
        raise HTTPException(status_code=404, detail="unknown agent")
    return p.model_dump()


def _store_policy(agent_id: str, policy: Policy, principal: Principal,
                  activate: bool) -> Policy:
    policy.agent_id = agent_id
    errors = validate_policy(policy)
    if errors:
        raise HTTPException(status_code=422, detail={"errors": errors})
    policy.version = S.store.next_policy_version(agent_id)
    policy.updated_at = time.time()
    policy.updated_by = principal.id
    if activate:
        S.policies[agent_id] = policy
        S.store.save_policy(policy)
    else:
        S.store.save_policy_version(policy, principal.id)
    return policy


@app.put("/admin/policy/{agent_id}")
async def put_policy(agent_id: str, policy: Policy,
                     principal: Principal = Depends(requires(auth_mod.P_POLICY_WRITE))):
    """Author and activate a policy. Structural problems — a policy holding both
    sides of a separation-of-duties pair, a duplicate rule, a malformed time
    window, a rule ceiling above the agent cap — are rejected on write, not
    discovered at request time."""
    saved = _store_policy(agent_id, policy, principal, activate=True)
    _audit_operator(principal, event_type=EventType.POLICY, agent_id=agent_id,
                    action="policy.update",
                    reason=(f"Policy for {agent_id} activated as v{saved.version} "
                            f"by {principal.id} ({principal.role.value})"))
    await ws_manager.broadcast({"type": "policy_updated", "data": {"agent_id": agent_id,
                                                                   "version": saved.version}})
    return {"ok": True, "policy": saved.model_dump()}


@app.post("/admin/policy/{agent_id}/propose")
async def propose_policy(agent_id: str, policy: Policy,
                         principal: Principal = Depends(requires(auth_mod.P_POLICY_PROPOSE))):
    """An agent owner proposes a permission change; it is stored inactive. Only a
    risk officer can activate it, and never their own proposal."""
    saved = _store_policy(agent_id, policy, principal, activate=False)
    _audit_operator(principal, event_type=EventType.POLICY, agent_id=agent_id,
                    action="policy.propose", outcome=Outcome.HOLD,
                    reason=(f"{principal.id} proposed v{saved.version} for {agent_id}; "
                            "awaiting risk-officer activation"))
    await ws_manager.broadcast({"type": "policy_proposed",
                                "data": {"agent_id": agent_id, "version": saved.version}})
    return {"ok": True, "proposed_version": saved.version,
            "note": "Inactive until a risk officer activates it. The proposer cannot."}


@app.get("/admin/policy/{agent_id}/versions")
async def policy_versions(agent_id: str,
                          principal: Principal = Depends(requires(auth_mod.P_VIEW))):
    active = S.policies.get(agent_id)
    return {"agent_id": agent_id, "active_version": active.version if active else None,
            "versions": S.store.policy_versions(agent_id)}


@app.post("/admin/policy/{agent_id}/activate/{version}")
async def activate_policy(agent_id: str, version: int,
                          principal: Principal = Depends(requires(auth_mod.P_POLICY_WRITE))):
    candidate = S.store.policy_at_version(agent_id, version)
    if candidate is None:
        raise HTTPException(status_code=404, detail="unknown policy version")
    if candidate.updated_by == principal.id and principal.role != Role.ADMIN:
        # Human separation of duties: you cannot be both author and activator.
        raise HTTPException(
            status_code=403,
            detail=(f"separation of duties: v{version} was authored by {principal.id}; "
                    "a different risk officer must activate it"))
    S.policies[agent_id] = candidate
    S.store.save_policy(candidate)
    _audit_operator(principal, event_type=EventType.POLICY, agent_id=agent_id,
                    action="policy.activate",
                    reason=(f"v{version} (authored by {candidate.updated_by}) activated "
                            f"by {principal.id}"))
    await ws_manager.broadcast({"type": "policy_updated", "data": {"agent_id": agent_id,
                                                                   "version": version}})
    return {"ok": True, "active_version": version}


@app.post("/admin/policy/{agent_id}/rollback/{version}")
async def rollback_policy(agent_id: str, version: int,
                          principal: Principal = Depends(requires(auth_mod.P_POLICY_WRITE))):
    candidate = S.store.policy_at_version(agent_id, version)
    if candidate is None:
        raise HTTPException(status_code=404, detail="unknown policy version")
    S.policies[agent_id] = candidate
    S.store.save_policy(candidate)
    _audit_operator(principal, event_type=EventType.POLICY, agent_id=agent_id,
                    action="policy.rollback",
                    reason=f"{agent_id} rolled back to v{version} by {principal.id}")
    await ws_manager.broadcast({"type": "policy_updated", "data": {"agent_id": agent_id,
                                                                   "version": version}})
    return {"ok": True, "active_version": version}


@app.post("/admin/policy/{agent_id}/simulate")
async def simulate(agent_id: str, policy: Policy, days: int = 7,
                   principal: Principal = Depends(requires(auth_mod.P_POLICY_SIMULATE))):
    """Replay recorded traffic against a candidate policy and report the delta
    BEFORE it is activated."""
    policy.agent_id = agent_id
    errors = validate_policy(policy)
    if errors:
        raise HTTPException(status_code=422, detail={"errors": errors})
    result = await run_in_threadpool(
        simulate_policy, audit=S.audit, candidate=policy, config=S.config,
        fleet_daily_cap=S.config.fleet_daily_cap,
        since=time.time() - days * 86_400, fx=S.fx)
    return result


@app.put("/admin/config")
async def put_config(config: GovernanceConfig,
                     principal: Principal = Depends(requires(auth_mod.P_CONFIG_WRITE))):
    before = S.config.model_dump()
    for field, value in config.model_dump().items():
        setattr(S.config, field, value)
    S.spend.set_fleet_cap(S.config.fleet_daily_cap)
    S.store.save_config(S.config)
    changed = {k: [before[k], v] for k, v in S.config.model_dump().items()
               if before.get(k) != v}
    _audit_operator(principal, event_type=EventType.POLICY, agent_id="",
                    action="config.update",
                    reason=(f"Governance config changed by {principal.id}: "
                            + (", ".join(f"{k} {a} -> {b}" for k, (a, b) in changed.items())
                               or "no effective change")))
    await ws_manager.broadcast({"type": "config_updated", "data": S.config.model_dump()})
    return {"ok": True, "config": S.config.model_dump(), "changed": changed}


# ---- control -------------------------------------------------------------
class StopBody(BaseModel):
    reason: str = ""


@app.post("/admin/emergency-stop")
async def emergency_stop(body: StopBody,
                         principal: Principal = Depends(requires(auth_mod.P_CONTROL_STOP))):
    if not body.reason.strip():
        raise HTTPException(status_code=422,
                            detail="a reason is required and is written to the audit chain")
    t0 = time.perf_counter()
    at = S.control.emergency_stop(body.reason.strip(), by=principal.id)
    latency_ms = round((time.perf_counter() - t0) * 1000, 4)
    _audit_operator(principal, event_type=EventType.CONTROL, agent_id="",
                    action="control.emergency_stop", outcome=Outcome.DENY,
                    reason=f"Fleet halted by {principal.id}: {body.reason.strip()}")
    await ws_manager.broadcast({"type": "control", "data": {"event": "emergency_stop",
                               "at": at, "latency_ms": latency_ms,
                               "by": principal.id, "reason": body.reason.strip()}})
    return {"ok": True, "halted": True, "at": at, "flip_latency_ms": latency_ms}


@app.post("/admin/resume")
async def resume(body: StopBody,
                 principal: Principal = Depends(requires(auth_mod.P_CONTROL_STOP))):
    S.control.resume(by=principal.id)
    _audit_operator(principal, event_type=EventType.CONTROL, agent_id="",
                    action="control.resume",
                    reason=f"Fleet resumed by {principal.id}: {body.reason.strip() or 'no reason given'}")
    await ws_manager.broadcast({"type": "control", "data": {"event": "resume",
                                                            "by": principal.id}})
    return {"ok": True, "halted": False}


@app.post("/admin/agent/{agent_id}/revoke")
async def revoke(agent_id: str, body: StopBody,
                 principal: Principal = Depends(requires(auth_mod.P_CONTROL_REVOKE))):
    S.control.revoke(agent_id, by=principal.id, reason=body.reason.strip())
    _audit_operator(principal, event_type=EventType.CONTROL, agent_id=agent_id,
                    action="control.revoke", outcome=Outcome.DENY,
                    reason=f"{agent_id} revoked by {principal.id}: {body.reason.strip() or 'no reason given'}")
    await ws_manager.broadcast({"type": "control", "data": {"event": "revoke",
                                                            "agent_id": agent_id}})
    return {"ok": True, "revoked": agent_id}


@app.post("/admin/agent/{agent_id}/restore")
async def restore(agent_id: str, body: StopBody,
                  principal: Principal = Depends(requires(auth_mod.P_CONTROL_REVOKE))):
    S.control.restore(agent_id, by=principal.id)
    _audit_operator(principal, event_type=EventType.CONTROL, agent_id=agent_id,
                    action="control.restore",
                    reason=f"{agent_id} restored by {principal.id}")
    await ws_manager.broadcast({"type": "control", "data": {"event": "restore",
                                                            "agent_id": agent_id}})
    return {"ok": True, "restored": agent_id}


# ---- incidents -----------------------------------------------------------
@app.get("/admin/incidents")
async def list_incidents(status: Optional[str] = None,
                         principal: Principal = Depends(requires(auth_mod.P_VIEW))):
    return [i.model_dump(mode="json") for i in S.store.incidents(status=status)]


@app.post("/admin/incidents/{incident_id}/acknowledge")
async def ack_incident(incident_id: int,
                       principal: Principal = Depends(requires(auth_mod.P_INCIDENT_MANAGE))):
    inc = S.incidents.acknowledge(incident_id, principal.id)
    if inc is None:
        raise HTTPException(status_code=404, detail="unknown incident")
    await ws_manager.broadcast({"type": "incidents", "data": [
        i.model_dump(mode="json") for i in S.incidents.open_incidents()]})
    return inc.model_dump(mode="json")


@app.post("/admin/incidents/{incident_id}/close")
async def close_incident(incident_id: int,
                         principal: Principal = Depends(requires(auth_mod.P_INCIDENT_MANAGE))):
    inc = S.incidents.close(incident_id, principal.id)
    if inc is None:
        raise HTTPException(status_code=404, detail="unknown incident")
    await ws_manager.broadcast({"type": "incidents", "data": [
        i.model_dump(mode="json") for i in S.incidents.open_incidents()]})
    return inc.model_dump(mode="json")


# ---- money ---------------------------------------------------------------
@app.get("/admin/accounts")
async def accounts(principal: Principal = Depends(requires(auth_mod.P_VIEW))):
    return [a.model_dump(mode="json") for a in S.ledger.accounts()]


@app.get("/admin/ledger")
async def ledger_entries(limit: int = 50,
                         principal: Principal = Depends(requires(auth_mod.P_VIEW))):
    return [e.model_dump(mode="json") for e in S.ledger.entries(limit=min(limit, 500))]


# --------------------------------------------------------------------------
# Human-in-the-loop approval queue
# --------------------------------------------------------------------------
@app.get("/admin/pending")
async def pending(principal: Principal = Depends(requires(auth_mod.P_VIEW))):
    S.gateway.expire_holds()
    return S.gateway.pending_list()


def _sod_block_for_hold(agent_id: str, principal: Principal) -> Optional[str]:
    """Dual control between humans: whoever last authored the policy governing an
    agent must not be the one releasing that agent's payments."""
    policy = S.policies.get(agent_id)
    if policy and policy.updated_by == principal.id and principal.role != Role.ADMIN:
        return (f"separation of duties: you authored the active policy for {agent_id} "
                f"(v{policy.version}); a different approver must release this payment")
    return None


@app.post("/admin/pending/{seq}/approve")
async def approve(seq: int, principal: Principal = Depends(requires(auth_mod.P_APPROVE))):
    hold = S.gateway.pending.get(seq)
    if hold is None:
        raise HTTPException(status_code=404, detail="not found")
    block = _sod_block_for_hold(hold.agent_id, principal)
    if block:
        raise HTTPException(status_code=403, detail=block)
    d = await run_in_threadpool(S.gateway.approve_pending, seq, principal.id)
    if d is None:
        raise HTTPException(status_code=404, detail="not found")
    await ws_manager.broadcast({"type": "decision", "data": d.model_dump(mode="json")})
    return d


@app.post("/admin/pending/{seq}/reject")
async def reject(seq: int, principal: Principal = Depends(requires(auth_mod.P_APPROVE))):
    d = await run_in_threadpool(S.gateway.reject_pending, seq, principal.id)
    if d is None:
        raise HTTPException(status_code=404, detail="not found")
    await ws_manager.broadcast({"type": "decision", "data": d.model_dump(mode="json")})
    return d


# --------------------------------------------------------------------------
# Audit
# --------------------------------------------------------------------------
@app.get("/audit")
async def audit(limit: int = 200, outcome: Optional[str] = None,
                event_type: Optional[str] = None,
                principal: Principal = Depends(requires(auth_mod.P_VIEW))):
    return [r.model_dump(mode="json")
            for r in S.audit.records(limit=min(limit, 500), outcome=outcome,
                                     event_type=event_type)]


@app.get("/audit/verify")
async def audit_verify(principal: Principal = Depends(requires(auth_mod.P_AUDIT_VERIFY))):
    return await run_in_threadpool(S.audit.verify_chain)


@app.post("/audit/checkpoint")
async def audit_checkpoint(principal: Principal = Depends(requires(auth_mod.P_AUDIT_VERIFY))):
    cp = S.audit.checkpoint(note=f"checkpoint by {principal.id}")
    _audit_operator(principal, event_type=EventType.CONTROL, agent_id="",
                    action="audit.checkpoint",
                    reason=f"Chain checkpointed at seq {cp['seq']} ({cp['root_hash'][:12]}…)")
    return cp


@app.get("/audit/checkpoints")
async def audit_checkpoints(principal: Principal = Depends(requires(auth_mod.P_VIEW))):
    return S.audit.checkpoints()


@app.get("/audit/export")
async def audit_export(format: str = "json", frm: Optional[float] = Query(None, alias="from"),
                       to: Optional[float] = None, agent: Optional[str] = None,
                       outcome: Optional[str] = None, event_type: Optional[str] = None,
                       principal: Principal = Depends(requires(auth_mod.P_AUDIT_EXPORT))):
    """The artifact the auditor persona takes away: a filtered extract plus the
    verification result and chain head that make it checkable later."""
    records = await run_in_threadpool(
        S.store.query_audit, since=frm, until=to, agent_id=agent, outcome=outcome,
        event_type=event_type, limit=100_000)
    verification = await run_in_threadpool(S.audit.verify_chain)
    _audit_operator(principal, event_type=EventType.CONTROL, agent_id=agent or "",
                    action="audit.export",
                    reason=(f"{len(records)} records exported as {format} by "
                            f"{principal.id}"))
    stamp = time.strftime("%Y%m%d-%H%M%S")
    if format == "csv":
        buf = io.StringIO()
        cols = ["seq", "timestamp", "actor_type", "actor_id", "event_type", "agent_id",
                "action", "amount", "currency", "amount_usd", "counterparty", "mcc",
                "outcome", "reason", "policy_id", "policy_version", "risk_score",
                "prev_hash", "hash"]
        w = csv.DictWriter(buf, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        for r in records:
            w.writerow(r.model_dump(mode="json"))
        return Response(
            buf.getvalue(), media_type="text/csv",
            headers={"Content-Disposition": f'attachment; filename="aegis-audit-{stamp}.csv"'})
    body = {
        "generated_at": time.time(),
        "generated_by": {"operator": principal.id, "role": principal.role.value},
        "filters": {"from": frm, "to": to, "agent": agent, "outcome": outcome,
                    "event_type": event_type},
        "record_count": len(records),
        "chain_verification": verification,
        "chain_head": S.audit.last_hash,
        "checkpoints": S.audit.checkpoints(),
        "records": [r.model_dump(mode="json") for r in records],
    }
    return Response(
        json.dumps(body, indent=2), media_type="application/json",
        headers={"Content-Disposition": f'attachment; filename="aegis-audit-{stamp}.json"'})


@app.post("/admin/audit/tamper")
async def audit_tamper(principal: Principal = Depends(requires(auth_mod.P_DEMO))):
    """Demo: corrupt the last ALLOW record so integrity verification catches it.
    Exists only when demo_mode is on — an unauthenticated corrupt-the-audit-log
    endpoint has no business shipping in the running product."""
    if not S.config.demo_mode:
        raise HTTPException(status_code=404, detail="demo mode is off")
    seq = S.audit.tamper_last_allow()
    _audit_operator(principal, event_type=EventType.DEMO, agent_id="",
                    action="demo.tamper", outcome=Outcome.DENY,
                    reason=f"Simulated tamper of audit record {seq} by {principal.id}")
    await ws_manager.broadcast({"type": "control", "data": {"event": "tamper", "seq": seq}})
    return {"ok": True, "tampered_seq": seq}


# --------------------------------------------------------------------------
# Demo control: scenarios and reset, so the stage needs no terminal
# --------------------------------------------------------------------------
class ScenarioBody(BaseModel):
    scenario: str


@app.get("/admin/demo/scenarios")
async def demo_scenarios(principal: Principal = Depends(requires(auth_mod.P_VIEW))):
    return {"demo_mode": S.config.demo_mode, "scenarios": demo_mod.SCENARIOS}


@app.post("/admin/demo/run")
async def demo_run(body: ScenarioBody,
                   principal: Principal = Depends(requires(auth_mod.P_DEMO))):
    if not S.config.demo_mode:
        raise HTTPException(status_code=404, detail="demo mode is off")
    if body.scenario not in demo_mod.SCENARIOS:
        raise HTTPException(status_code=404, detail="unknown scenario")
    _audit_operator(principal, event_type=EventType.DEMO, agent_id="",
                    action="demo.run",
                    reason=f"Scenario '{body.scenario}' started by {principal.id}")
    asyncio.create_task(demo_mod.run_scenario(body.scenario, S.gateway,
                                              ws_manager.broadcast))
    return {"ok": True, "scenario": body.scenario, "streaming": True}


@app.post("/admin/demo/reset")
async def demo_reset(principal: Principal = Depends(requires(auth_mod.P_DEMO))):
    """Truncate and reseed. Without this, aegis.db accumulated across rehearsals,
    so the KPIs on stage were stale and caps were partly consumed before the
    demo began."""
    if not S.config.demo_mode:
        raise HTTPException(status_code=404, detail="demo mode is off")
    S.store.reset_runtime()
    S.audit.reset()
    S.gateway.reset()
    S.control.reload()
    S.spend = SpendTracker(S.config.fleet_daily_cap, S.store)
    S.gateway.spend = S.spend
    for acct in seed_accounts():
        S.store.save_account(acct)
    _audit_operator(principal, event_type=EventType.DEMO, agent_id="",
                    action="demo.reset",
                    reason=f"Runtime state reset by {principal.id} (identity and policy kept)")
    await ws_manager.broadcast({"type": "reset", "data": {"by": principal.id}})
    return {"ok": True, "state": admin_state()}


# --------------------------------------------------------------------------
# Live feed + dashboard
# --------------------------------------------------------------------------
@app.websocket("/ws")
async def websocket_endpoint(ws: WebSocket, token: str = ""):
    """Authenticated. The socket used to push full admin state — every policy,
    cap and balance — to anyone who connected."""
    session = token or ws.cookies.get("aegis_session", "")
    principal = S.authn.operator_from_session(session)
    if principal is None or not principal.can(auth_mod.P_VIEW):
        await ws.close(code=4401)
        return
    await ws_manager.connect(ws)
    try:
        await ws.send_json({"type": "hello", "data": admin_state()})
        while True:
            await ws.receive_text()  # keepalive; clients don't need to send
    except WebSocketDisconnect:
        ws_manager.disconnect(ws)
    except Exception:
        ws_manager.disconnect(ws)


# FastAPI's FileResponse sets Last-Modified/ETag but no Cache-Control, so
# browsers fall back to heuristic caching and can silently keep serving a
# pre-edit copy of the console across reloads within the same session — which
# is exactly the wrong failure mode for a file that changes between rehearsals.
# The console shell is small; no-cache costs nothing and buys "reload always
# shows what's on disk." Vendored libraries (Tailwind, Chart.js, fonts) are
# static and cacheable, so they keep normal caching.
_NO_CACHE = {"Cache-Control": "no-cache, must-revalidate"}


@app.get("/")
def index():
    return FileResponse(FRONTEND / "index.html", headers=_NO_CACHE)


@app.get("/app.js")
def app_js():
    return FileResponse(FRONTEND / "app.js", media_type="application/javascript",
                        headers=_NO_CACHE)


@app.get("/vendor/{name:path}")
def vendor(name: str):
    """Locally vendored Tailwind, Chart.js and fonts. Venue wifi always fails;
    the console must not depend on a CDN."""
    candidate = (FRONTEND / "vendor" / name).resolve()
    root = (FRONTEND / "vendor").resolve()
    if not str(candidate).startswith(str(root)) or not candidate.is_file():
        raise HTTPException(status_code=404, detail="not found")
    types = {".js": "application/javascript", ".css": "text/css",
             ".woff2": "font/woff2", ".woff": "font/woff"}
    return FileResponse(candidate, media_type=types.get(candidate.suffix,
                                                        "application/octet-stream"))


@app.get("/healthz", response_class=PlainTextResponse)
def healthz():
    return "ok"

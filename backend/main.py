"""Aegis — FastAPI app.

One process serves the enforcement gateway, the admin/control API, the audit
API, the live WebSocket feed, and the operator dashboard. No external services.

Run from the backend/ folder:
    python -m uvicorn main:app --host 127.0.0.1 --port 8000
"""
from __future__ import annotations

import asyncio
import time
from pathlib import Path

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse

from audit import AuditLog
from control import ControlPlane
from gateway import Gateway
from models import ActionRequest, GovernanceConfig, Policy
from seed import seed_config, seed_policies
from spend import SpendTracker
from store import Store

FRONTEND = Path(__file__).resolve().parent.parent / "frontend"

app = FastAPI(title="Aegis — Governance Control Plane for Financial Agents")
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"],
                   allow_headers=["*"])

# --------------------------------------------------------------------------
# App state (built at startup)
# --------------------------------------------------------------------------
class AppState:
    store: Store
    gateway: Gateway
    control: ControlPlane
    spend: SpendTracker
    audit: AuditLog
    config: GovernanceConfig
    policies: dict[str, Policy]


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


@app.on_event("startup")
def startup() -> None:
    store = Store()
    if store.is_empty():
        for p in seed_policies():
            store.save_policy(p)
        store.save_config(seed_config())
    S.store = store
    S.policies = store.load_policies()
    S.config = store.load_config() or seed_config()
    S.control = ControlPlane()
    S.spend = SpendTracker(S.config.fleet_daily_cap)
    S.audit = AuditLog(store)
    S.gateway = Gateway(policies=S.policies, spend=S.spend, control=S.control,
                        audit=S.audit, config=S.config)


# --------------------------------------------------------------------------
# Enforcement gateway (the PEP)
# --------------------------------------------------------------------------
@app.post("/v1/agent/action")
async def agent_action(req: ActionRequest):
    decision = S.gateway.decide(req)
    await ws_manager.broadcast({"type": "decision", "data": decision.model_dump()})
    return decision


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
            "daily_spent": S.spend.agent_spent(aid),
        })
    return out


@app.get("/admin/state")
def admin_state():
    return {
        "agents": _agents_summary(),
        "control": S.control.status(),
        "config": S.config.model_dump(),
        "spend": S.spend.fleet_snapshot(),
        "counts": S.audit.counts(),
        "pending": [{"seq": k, **v} for k, v in S.gateway.pending.items()],
    }


@app.get("/admin/policy/{agent_id}")
def get_policy(agent_id: str):
    p = S.policies.get(agent_id)
    if not p:
        return JSONResponse({"error": "unknown agent"}, status_code=404)
    return p.model_dump()


@app.put("/admin/policy/{agent_id}")
async def put_policy(agent_id: str, policy: Policy):
    policy.agent_id = agent_id
    S.policies[agent_id] = policy
    S.store.save_policy(policy)
    await ws_manager.broadcast({"type": "policy_updated", "data": {"agent_id": agent_id}})
    return {"ok": True, "policy": policy.model_dump()}


@app.put("/admin/config")
async def put_config(config: GovernanceConfig):
    S.config.fleet_daily_cap = config.fleet_daily_cap
    S.config.risk_threshold = config.risk_threshold
    S.config.hitl_enabled = config.hitl_enabled
    S.spend.set_fleet_cap(config.fleet_daily_cap)
    S.store.save_config(S.config)
    await ws_manager.broadcast({"type": "config_updated", "data": S.config.model_dump()})
    return {"ok": True, "config": S.config.model_dump()}


@app.post("/admin/emergency-stop")
async def emergency_stop():
    t0 = time.perf_counter()
    at = S.control.emergency_stop()
    latency_ms = round((time.perf_counter() - t0) * 1000, 4)
    await ws_manager.broadcast({"type": "control", "data": {"event": "emergency_stop",
                               "at": at, "latency_ms": latency_ms}})
    return {"ok": True, "halted": True, "at": at, "flip_latency_ms": latency_ms}


@app.post("/admin/resume")
async def resume():
    S.control.resume()
    await ws_manager.broadcast({"type": "control", "data": {"event": "resume"}})
    return {"ok": True, "halted": False}


@app.post("/admin/agent/{agent_id}/revoke")
async def revoke(agent_id: str):
    S.control.revoke(agent_id)
    await ws_manager.broadcast({"type": "control", "data": {"event": "revoke", "agent_id": agent_id}})
    return {"ok": True, "revoked": agent_id}


@app.post("/admin/agent/{agent_id}/restore")
async def restore(agent_id: str):
    S.control.restore(agent_id)
    await ws_manager.broadcast({"type": "control", "data": {"event": "restore", "agent_id": agent_id}})
    return {"ok": True, "restored": agent_id}


# --------------------------------------------------------------------------
# Human-in-the-loop approval queue
# --------------------------------------------------------------------------
@app.get("/admin/pending")
def pending():
    return [{"seq": k, **v} for k, v in S.gateway.pending.items()]


@app.post("/admin/pending/{seq}/approve")
async def approve(seq: int):
    d = S.gateway.approve_pending(seq)
    if d is None:
        return JSONResponse({"error": "not found"}, status_code=404)
    await ws_manager.broadcast({"type": "decision", "data": d.model_dump()})
    return d


@app.post("/admin/pending/{seq}/reject")
async def reject(seq: int):
    d = S.gateway.reject_pending(seq)
    if d is None:
        return JSONResponse({"error": "not found"}, status_code=404)
    await ws_manager.broadcast({"type": "decision", "data": d.model_dump()})
    return d


# --------------------------------------------------------------------------
# Audit
# --------------------------------------------------------------------------
@app.get("/audit")
def audit(limit: int = 200, outcome: str | None = None):
    return [r.model_dump() for r in S.audit.records(limit=limit, outcome=outcome)]


@app.get("/audit/verify")
def audit_verify():
    return S.audit.verify_chain()


@app.post("/admin/audit/tamper")
async def audit_tamper():
    """Demo: corrupt the last ALLOW record so integrity verification catches it."""
    seq = S.audit.tamper_last_allow()
    await ws_manager.broadcast({"type": "control", "data": {"event": "tamper", "seq": seq}})
    return {"ok": True, "tampered_seq": seq}


# --------------------------------------------------------------------------
# Live feed + dashboard
# --------------------------------------------------------------------------
@app.websocket("/ws")
async def websocket_endpoint(ws: WebSocket):
    await ws_manager.connect(ws)
    try:
        await ws.send_json({"type": "hello", "data": admin_state()})
        while True:
            await ws.receive_text()  # keepalive; clients don't need to send
    except WebSocketDisconnect:
        ws_manager.disconnect(ws)
    except Exception:
        ws_manager.disconnect(ws)


@app.get("/")
def index():
    return FileResponse(FRONTEND / "index.html")


@app.get("/app.js")
def app_js():
    return FileResponse(FRONTEND / "app.js", media_type="application/javascript")

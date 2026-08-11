"""Tamper-evident audit log.

Append-only and hash-chained: each record embeds the hash of the previous
record, and its own hash covers its content plus that previous hash. Changing
any past record breaks every hash after it, so `verify_chain` pinpoints the
first tampered entry. This is the bank-grade auditability signal and maps to
NIST AI RMF (Measure / Manage — traceable, verifiable records).

Records are held in memory (fast serving to the dashboard) and persisted to
SQLite (durability).
"""
from __future__ import annotations

import hashlib
import json
import threading
import time
from typing import Optional

from models import AuditRecord, Outcome
from store import Store

GENESIS_HASH = "0" * 64

# Fields covered by the hash (order-independent: we sort keys).
_HASHED_FIELDS = (
    "seq", "timestamp", "agent_id", "action", "amount", "currency",
    "counterparty", "mcc", "outcome", "reason", "policy_id", "risk_score",
    "prev_hash",
)


def compute_hash(record: dict) -> str:
    payload = {k: record.get(k) for k in _HASHED_FIELDS}
    # Outcome may be an enum; normalize to its value.
    if isinstance(payload.get("outcome"), Outcome):
        payload["outcome"] = payload["outcome"].value
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class AuditLog:
    def __init__(self, store: Store):
        self._store = store
        self._lock = threading.Lock()
        self._records: list[AuditRecord] = store.load_audit()

    @property
    def last_hash(self) -> str:
        return self._records[-1].hash if self._records else GENESIS_HASH

    @property
    def next_seq(self) -> int:
        return self._records[-1].seq + 1 if self._records else 1

    def append(self, *, agent_id: str, action: str, amount: float, currency: str,
               counterparty: Optional[str], mcc: Optional[str], outcome: Outcome,
               reason: str, policy_id: Optional[str], risk_score: int,
               timestamp: Optional[float] = None) -> AuditRecord:
        with self._lock:
            seq = self.next_seq
            prev_hash = self.last_hash
            base = {
                "seq": seq,
                "timestamp": timestamp or time.time(),
                "agent_id": agent_id,
                "action": action,
                "amount": amount,
                "currency": currency,
                "counterparty": counterparty,
                "mcc": mcc,
                "outcome": outcome.value if isinstance(outcome, Outcome) else outcome,
                "reason": reason,
                "policy_id": policy_id,
                "risk_score": risk_score,
                "prev_hash": prev_hash,
            }
            base["hash"] = compute_hash(base)
            record = AuditRecord(**base)
            self._records.append(record)
            self._store.append_audit(record)
            return record

    def verify_chain(self) -> dict:
        """Recompute the whole chain. Returns ok + the first broken seq, if any."""
        records = self._store.load_audit()  # re-read from disk to catch tampering
        prev = GENESIS_HASH
        for r in records:
            d = r.model_dump()
            if d["prev_hash"] != prev:
                return {"ok": False, "broken_seq": r.seq,
                        "detail": f"prev_hash mismatch at seq {r.seq}"}
            expected = compute_hash(d)
            if expected != r.hash:
                return {"ok": False, "broken_seq": r.seq,
                        "detail": f"content hash mismatch at seq {r.seq} (record was altered)"}
            prev = r.hash
        return {"ok": True, "broken_seq": None,
                "detail": f"all {len(records)} records verified", "count": len(records)}

    def records(self, limit: int = 200, outcome: Optional[str] = None) -> list[AuditRecord]:
        recs = self._records
        if outcome:
            recs = [r for r in recs if r.outcome == outcome]
        return recs[-limit:][::-1]  # newest first

    def counts(self) -> dict:
        out = {"ALLOW": 0, "DENY": 0, "HOLD": 0}
        for r in self._records:
            out[r.outcome.value if isinstance(r.outcome, Outcome) else r.outcome] += 1
        out["total"] = len(self._records)
        return out

    def tamper_last_allow(self) -> Optional[int]:
        """Demo only: silently corrupt the amount of the most recent ALLOW record
        in the DB WITHOUT recomputing its hash, so verify_chain flags it."""
        for r in reversed(self._records):
            if (r.outcome.value if isinstance(r.outcome, Outcome) else r.outcome) == "ALLOW":
                d = r.model_dump()
                d["amount"] = round(d["amount"] + 999_999.0, 2)  # attacker inflates a payment
                self._store.overwrite_audit_raw(r.seq, d)
                return r.seq
        return None

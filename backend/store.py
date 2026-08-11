"""SQLite persistence for Aegis.

Durable store for policies, agent metadata, runtime config, and the
hash-chained audit log. SQLite is stdlib (zero setup) and a single file, which
keeps the whole demo to one command and nothing external to crash. In production
this interface is the swap point for Postgres.
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any, Optional

from models import AuditRecord, GovernanceConfig, Outcome, Policy

DEFAULT_DB = Path(__file__).with_name("aegis.db")


class Store:
    def __init__(self, path: str | Path = DEFAULT_DB):
        self.path = str(path)
        self._conn = sqlite3.connect(self.path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        # WAL + NORMAL sync: durable audit writes without a full fsync per commit,
        # which keeps per-action enforcement overhead low (sub-ms decision path).
        if self.path != ":memory:":
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
        self._init_schema()

    # -- schema ------------------------------------------------------------
    def _init_schema(self) -> None:
        c = self._conn
        c.executescript(
            """
            CREATE TABLE IF NOT EXISTS policies (
                agent_id TEXT PRIMARY KEY,
                policy_json TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS config (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                config_json TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS audit (
                seq INTEGER PRIMARY KEY,
                record_json TEXT NOT NULL
            );
            """
        )
        c.commit()

    def is_empty(self) -> bool:
        cur = self._conn.execute("SELECT COUNT(*) AS n FROM policies")
        return cur.fetchone()["n"] == 0

    # -- policies ----------------------------------------------------------
    def save_policy(self, policy: Policy) -> None:
        self._conn.execute(
            "INSERT OR REPLACE INTO policies (agent_id, policy_json) VALUES (?, ?)",
            (policy.agent_id, policy.model_dump_json()),
        )
        self._conn.commit()

    def load_policies(self) -> dict[str, Policy]:
        cur = self._conn.execute("SELECT policy_json FROM policies")
        out: dict[str, Policy] = {}
        for row in cur.fetchall():
            p = Policy.model_validate_json(row["policy_json"])
            out[p.agent_id] = p
        return out

    # -- config ------------------------------------------------------------
    def save_config(self, config: GovernanceConfig) -> None:
        self._conn.execute(
            "INSERT OR REPLACE INTO config (id, config_json) VALUES (1, ?)",
            (config.model_dump_json(),),
        )
        self._conn.commit()

    def load_config(self) -> Optional[GovernanceConfig]:
        cur = self._conn.execute("SELECT config_json FROM config WHERE id = 1")
        row = cur.fetchone()
        return GovernanceConfig.model_validate_json(row["config_json"]) if row else None

    # -- audit -------------------------------------------------------------
    def append_audit(self, record: AuditRecord) -> None:
        self._conn.execute(
            "INSERT INTO audit (seq, record_json) VALUES (?, ?)",
            (record.seq, record.model_dump_json()),
        )
        self._conn.commit()

    def load_audit(self) -> list[AuditRecord]:
        cur = self._conn.execute("SELECT record_json FROM audit ORDER BY seq ASC")
        return [AuditRecord.model_validate_json(r["record_json"]) for r in cur.fetchall()]

    def overwrite_audit_raw(self, seq: int, record: dict[str, Any]) -> None:
        """Demo only: write a record WITHOUT recomputing its hash, so the
        integrity verifier can catch the tamper."""
        self._conn.execute(
            "UPDATE audit SET record_json = ? WHERE seq = ?",
            (json.dumps(record), seq),
        )
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()

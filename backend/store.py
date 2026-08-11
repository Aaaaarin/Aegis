"""SQLite persistence for Aegis.

Durable store for identity, policy, runtime config, control state, spend,
holds, counterparty history, incidents, accounts, the ledger, FX rates and the
hash-chained audit log. SQLite is stdlib (zero setup) and a single file, which
keeps the whole demo to one command and nothing external to crash. In
production this interface is the swap point for Postgres.

This file is the single highest-leverage module in the system: everything that
used to be process-local — spend counters, the HOLD queue, seen counterparties,
the emergency-stop flag and the revocation set — now lives here. That is what
stops a crash loop from silently resuming a halted fleet.
"""
from __future__ import annotations

import itertools
import json
import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Iterable, Optional

from models import (Account, AgentIdentity, AuditRecord, GovernanceConfig,
                    Hold, HoldStatus, Incident, LedgerEntry, Operator, Policy)

# AEGIS_DB lets tests and alternate deployments point at another file without
# touching the code that constructs the Store.
DEFAULT_DB = Path(os.environ.get("AEGIS_DB") or Path(__file__).with_name("aegis.db"))

# Bump when the on-disk shape changes in a way older files cannot satisfy.
SCHEMA_VERSION = 2

# Names for shared-cache in-memory databases. itertools.count is atomic under
# the GIL and, unlike id(), never repeats within a process.
_MEMORY_DB_SEQ = itertools.count(1)


class Store:
    def __init__(self, path: str | Path = DEFAULT_DB):
        self.path = str(path)
        self._write_lock = threading.RLock()
        self._local = threading.local()
        # A single sqlite3.Connection is NOT safe to share across threads, and the
        # decision path now runs on a threadpool. Sharing one connection returned
        # partially-populated rows under concurrent load, which surfaced as an
        # agent identity lookup resolving to nothing. Every thread gets its own
        # connection.
        self._memory = self.path == ":memory:"
        # An in-memory database is private to its connection unless it is opened
        # in shared-cache mode, so name it and keep one connection alive to own it.
        # The name must be unique for the life of the process: id(self) is not,
        # because CPython recycles addresses, and a recycled name silently
        # reattaches a fresh Store to a previous one's data.
        self._dsn = (f"file:aegis-mem-{next(_MEMORY_DB_SEQ)}?mode=memory&cache=shared"
                     if self._memory else self.path)
        self._keeper = self._connect() if self._memory else None
        self._migrate()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._dsn, check_same_thread=False, timeout=10.0,
                               uri=self._memory)
        conn.row_factory = sqlite3.Row
        # WAL + NORMAL sync: durable audit writes without a full fsync per commit,
        # which keeps per-action enforcement overhead low (sub-ms decision path).
        if self.path != ":memory:":
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA busy_timeout=10000")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    @property
    def _conn(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = self._connect()
            self._local.conn = conn
        return conn

    # -- schema ------------------------------------------------------------
    def _migrate(self) -> None:
        c = self._conn
        c.execute("CREATE TABLE IF NOT EXISTS schema_version (version INTEGER PRIMARY KEY)")
        row = c.execute("SELECT version FROM schema_version").fetchone()
        current = row["version"] if row else 0

        existing = {r["name"] for r in c.execute(
            "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        if current < SCHEMA_VERSION and ("audit" in existing or "policies" in existing):
            # The audit record shape (and therefore its hash coverage) changed.
            # Carrying old records forward would make verify_chain fail for a
            # reason that is not tampering, which is worse than starting clean.
            # Aegis ships a documented reset rather than a silent half-migration.
            c.executescript(
                "DROP TABLE IF EXISTS audit;"
                "DROP TABLE IF EXISTS policies;"
                "DROP TABLE IF EXISTS config;"
            )

        c.executescript(
            """
            CREATE TABLE IF NOT EXISTS policies (
                agent_id TEXT PRIMARY KEY,
                policy_json TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS policy_versions (
                agent_id TEXT NOT NULL,
                version INTEGER NOT NULL,
                policy_json TEXT NOT NULL,
                created_at REAL NOT NULL,
                created_by TEXT NOT NULL DEFAULT 'seed',
                PRIMARY KEY (agent_id, version)
            );
            CREATE TABLE IF NOT EXISTS config (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                config_json TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS audit (
                seq INTEGER PRIMARY KEY,
                timestamp REAL NOT NULL,
                agent_id TEXT NOT NULL,
                actor_type TEXT NOT NULL DEFAULT 'agent',
                actor_id TEXT NOT NULL DEFAULT '',
                event_type TEXT NOT NULL DEFAULT 'decision',
                outcome TEXT NOT NULL,
                record_json TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_audit_agent_ts ON audit (agent_id, timestamp);
            CREATE INDEX IF NOT EXISTS idx_audit_outcome ON audit (outcome);
            CREATE INDEX IF NOT EXISTS idx_audit_event ON audit (event_type);

            CREATE TABLE IF NOT EXISTS agents (
                agent_id TEXT PRIMARY KEY,
                name TEXT NOT NULL DEFAULT '',
                owner TEXT NOT NULL DEFAULT '',
                token_hash TEXT NOT NULL,
                token_version INTEGER NOT NULL DEFAULT 1,
                created_at REAL NOT NULL,
                active INTEGER NOT NULL DEFAULT 1
            );
            CREATE INDEX IF NOT EXISTS idx_agents_token ON agents (token_hash);

            CREATE TABLE IF NOT EXISTS operators (
                username TEXT PRIMARY KEY,
                display_name TEXT NOT NULL DEFAULT '',
                role TEXT NOT NULL,
                password_hash TEXT NOT NULL,
                created_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS sessions (
                token_hash TEXT PRIMARY KEY,
                username TEXT NOT NULL,
                role TEXT NOT NULL,
                created_at REAL NOT NULL,
                expires_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS control_state (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                halted INTEGER NOT NULL DEFAULT 0,
                halted_at REAL,
                halt_reason TEXT NOT NULL DEFAULT '',
                halted_by TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS revocations (
                agent_id TEXT PRIMARY KEY,
                revoked_at REAL NOT NULL,
                revoked_by TEXT NOT NULL DEFAULT '',
                reason TEXT NOT NULL DEFAULT ''
            );

            CREATE TABLE IF NOT EXISTS spend_ledger (
                day TEXT NOT NULL,
                scope_type TEXT NOT NULL,      -- agent | fleet | agent_mcc | mcc
                scope_key TEXT NOT NULL,
                amount_usd REAL NOT NULL DEFAULT 0,
                PRIMARY KEY (day, scope_type, scope_key)
            );
            CREATE INDEX IF NOT EXISTS idx_spend_day ON spend_ledger (day, scope_type, scope_key);

            CREATE TABLE IF NOT EXISTS counterparties (
                agent_id TEXT NOT NULL,
                counterparty TEXT NOT NULL,
                first_seen REAL NOT NULL,
                last_seen REAL NOT NULL,
                payment_count INTEGER NOT NULL DEFAULT 0,
                total_usd REAL NOT NULL DEFAULT 0,
                PRIMARY KEY (agent_id, counterparty)
            );

            CREATE TABLE IF NOT EXISTS holds (
                seq INTEGER PRIMARY KEY,
                agent_id TEXT NOT NULL,
                status TEXT NOT NULL,
                created_at REAL NOT NULL,
                escalates_at REAL NOT NULL,
                expires_at REAL NOT NULL,
                hold_json TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_holds_status ON holds (status);

            CREATE TABLE IF NOT EXISTS incidents (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                opened_at REAL NOT NULL,
                agent_id TEXT NOT NULL,
                kind TEXT NOT NULL,
                status TEXT NOT NULL,
                incident_json TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_incidents_status ON incidents (status);

            CREATE TABLE IF NOT EXISTS accounts (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                kind TEXT NOT NULL DEFAULT 'internal',
                currency TEXT NOT NULL DEFAULT 'USD',
                balance REAL NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS ledger_entries (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                at REAL NOT NULL,
                audit_seq INTEGER NOT NULL,
                debit_account TEXT NOT NULL,
                credit_account TEXT NOT NULL,
                amount_usd REAL NOT NULL,
                memo TEXT NOT NULL DEFAULT '',
                reversed_by INTEGER
            );
            CREATE INDEX IF NOT EXISTS idx_ledger_seq ON ledger_entries (audit_seq);

            CREATE TABLE IF NOT EXISTS fx_rates (
                currency TEXT PRIMARY KEY,
                usd_per_unit REAL NOT NULL,
                updated_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS chain_checkpoints (
                seq INTEGER PRIMARY KEY,
                root_hash TEXT NOT NULL,
                created_at REAL NOT NULL,
                note TEXT NOT NULL DEFAULT ''
            );

            CREATE TABLE IF NOT EXISTS idempotency (
                request_id TEXT PRIMARY KEY,
                agent_id TEXT NOT NULL,
                audit_seq INTEGER NOT NULL,
                created_at REAL NOT NULL,
                response_json TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS offline_grants (
                grant_id TEXT PRIMARY KEY,
                agent_id TEXT NOT NULL,
                grant_json TEXT NOT NULL,
                issued_at REAL NOT NULL,
                expires_at REAL NOT NULL,
                consumed_usd REAL NOT NULL DEFAULT 0,
                consumed_count INTEGER NOT NULL DEFAULT 0
            );
            """
        )
        c.execute("DELETE FROM schema_version")
        c.execute("INSERT INTO schema_version (version) VALUES (?)", (SCHEMA_VERSION,))
        c.commit()

    def _commit(self) -> None:
        self._conn.commit()

    def is_empty(self) -> bool:
        return self._conn.execute("SELECT COUNT(*) AS n FROM policies").fetchone()["n"] == 0

    # -- policies ----------------------------------------------------------
    def save_policy(self, policy: Policy) -> None:
        with self._write_lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO policies (agent_id, policy_json) VALUES (?, ?)",
                (policy.agent_id, policy.model_dump_json()))
            self._conn.execute(
                "INSERT OR REPLACE INTO policy_versions "
                "(agent_id, version, policy_json, created_at, created_by) VALUES (?,?,?,?,?)",
                (policy.agent_id, policy.version, policy.model_dump_json(),
                 policy.updated_at or time.time(), policy.updated_by))
            self._commit()

    def load_policies(self) -> dict[str, Policy]:
        cur = self._conn.execute("SELECT policy_json FROM policies")
        out: dict[str, Policy] = {}
        for row in cur.fetchall():
            p = Policy.model_validate_json(row["policy_json"])
            out[p.agent_id] = p
        return out

    def save_policy_version(self, policy: Policy, created_by: str) -> None:
        """Store a version WITHOUT activating it. This is how a proposal from an
        agent owner waits for a risk officer to activate it."""
        with self._write_lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO policy_versions "
                "(agent_id, version, policy_json, created_at, created_by) VALUES (?,?,?,?,?)",
                (policy.agent_id, policy.version, policy.model_dump_json(),
                 policy.updated_at or time.time(), created_by))
            self._commit()

    def policy_versions(self, agent_id: str) -> list[dict]:
        cur = self._conn.execute(
            "SELECT version, created_at, created_by, policy_json FROM policy_versions "
            "WHERE agent_id = ? ORDER BY version DESC", (agent_id,))
        return [{"version": r["version"], "created_at": r["created_at"],
                 "created_by": r["created_by"],
                 "policy": json.loads(r["policy_json"])} for r in cur.fetchall()]

    def policy_at_version(self, agent_id: str, version: int) -> Optional[Policy]:
        row = self._conn.execute(
            "SELECT policy_json FROM policy_versions WHERE agent_id = ? AND version = ?",
            (agent_id, version)).fetchone()
        return Policy.model_validate_json(row["policy_json"]) if row else None

    def next_policy_version(self, agent_id: str) -> int:
        row = self._conn.execute(
            "SELECT MAX(version) AS v FROM policy_versions WHERE agent_id = ?",
            (agent_id,)).fetchone()
        return (row["v"] or 0) + 1

    # -- config ------------------------------------------------------------
    def save_config(self, config: GovernanceConfig) -> None:
        with self._write_lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO config (id, config_json) VALUES (1, ?)",
                (config.model_dump_json(),))
            self._commit()

    def load_config(self) -> Optional[GovernanceConfig]:
        row = self._conn.execute("SELECT config_json FROM config WHERE id = 1").fetchone()
        return GovernanceConfig.model_validate_json(row["config_json"]) if row else None

    # -- audit -------------------------------------------------------------
    def append_audit(self, record: AuditRecord) -> None:
        with self._write_lock:
            self._conn.execute(
                "INSERT INTO audit (seq, timestamp, agent_id, actor_type, actor_id, "
                "event_type, outcome, record_json) VALUES (?,?,?,?,?,?,?,?)",
                (record.seq, record.timestamp, record.agent_id,
                 record.actor_type.value, record.actor_id, record.event_type.value,
                 record.outcome.value, record.model_dump_json()))
            self._commit()

    def load_audit(self) -> list[AuditRecord]:
        cur = self._conn.execute("SELECT record_json FROM audit ORDER BY seq ASC")
        return [AuditRecord.model_validate_json(r["record_json"]) for r in cur.fetchall()]

    def load_audit_since(self, since: float) -> list[AuditRecord]:
        cur = self._conn.execute(
            "SELECT record_json FROM audit WHERE timestamp >= ? ORDER BY seq ASC", (since,))
        return [AuditRecord.model_validate_json(r["record_json"]) for r in cur.fetchall()]

    def query_audit(self, *, since: Optional[float] = None, until: Optional[float] = None,
                    agent_id: Optional[str] = None, outcome: Optional[str] = None,
                    event_type: Optional[str] = None, limit: int = 10_000
                    ) -> list[AuditRecord]:
        sql = "SELECT record_json FROM audit WHERE 1=1"
        args: list[Any] = []
        if since is not None:
            sql += " AND timestamp >= ?"; args.append(since)
        if until is not None:
            sql += " AND timestamp <= ?"; args.append(until)
        if agent_id:
            sql += " AND agent_id = ?"; args.append(agent_id)
        if outcome:
            sql += " AND outcome = ?"; args.append(outcome)
        if event_type:
            sql += " AND event_type = ?"; args.append(event_type)
        sql += " ORDER BY seq ASC LIMIT ?"
        args.append(limit)
        return [AuditRecord.model_validate_json(r["record_json"])
                for r in self._conn.execute(sql, args).fetchall()]

    def audit_counts(self) -> dict[str, int]:
        """Aggregate in SQL. The previous in-memory O(n) recount ran once a second
        forever and grew without bound during a benchmark."""
        out = {"ALLOW": 0, "DENY": 0, "HOLD": 0}
        for r in self._conn.execute(
                "SELECT outcome, COUNT(*) AS n FROM audit GROUP BY outcome").fetchall():
            out[r["outcome"]] = out.get(r["outcome"], 0) + r["n"]
        out["total"] = sum(v for k, v in out.items() if k != "total")
        return out

    def overwrite_audit_raw(self, seq: int, record: dict[str, Any]) -> None:
        """Demo only: write a record WITHOUT recomputing its hash, so the
        integrity verifier can catch the tamper."""
        with self._write_lock:
            self._conn.execute("UPDATE audit SET record_json = ? WHERE seq = ?",
                               (json.dumps(record), seq))
            self._commit()

    def save_checkpoint(self, seq: int, root_hash: str, note: str = "") -> None:
        with self._write_lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO chain_checkpoints (seq, root_hash, created_at, note) "
                "VALUES (?,?,?,?)", (seq, root_hash, time.time(), note))
            self._commit()

    def checkpoints(self) -> list[dict]:
        return [dict(r) for r in self._conn.execute(
            "SELECT * FROM chain_checkpoints ORDER BY seq DESC").fetchall()]

    # -- agents / identity -------------------------------------------------
    def save_agent(self, agent: AgentIdentity) -> None:
        with self._write_lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO agents (agent_id, name, owner, token_hash, "
                "token_version, created_at, active) VALUES (?,?,?,?,?,?,?)",
                (agent.agent_id, agent.name, agent.owner, agent.token_hash,
                 agent.token_version, agent.created_at or time.time(), int(agent.active)))
            self._commit()

    def agent_by_token_hash(self, token_hash: str) -> Optional[AgentIdentity]:
        row = self._conn.execute(
            "SELECT * FROM agents WHERE token_hash = ? AND active = 1", (token_hash,)).fetchone()
        return self._row_to_agent(row) if row else None

    def agents(self) -> list[AgentIdentity]:
        return [self._row_to_agent(r) for r in
                self._conn.execute("SELECT * FROM agents ORDER BY agent_id").fetchall()]

    @staticmethod
    def _row_to_agent(row: sqlite3.Row) -> AgentIdentity:
        return AgentIdentity(agent_id=row["agent_id"], name=row["name"], owner=row["owner"],
                             token_hash=row["token_hash"], token_version=row["token_version"],
                             created_at=row["created_at"], active=bool(row["active"]))

    # -- operators / sessions ---------------------------------------------
    def save_operator(self, op: Operator) -> None:
        with self._write_lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO operators (username, display_name, role, "
                "password_hash, created_at) VALUES (?,?,?,?,?)",
                (op.username, op.display_name, op.role.value, op.password_hash,
                 op.created_at or time.time()))
            self._commit()

    def operator(self, username: str) -> Optional[Operator]:
        row = self._conn.execute("SELECT * FROM operators WHERE username = ?",
                                 (username,)).fetchone()
        return Operator(**dict(row)) if row else None

    def operators(self) -> list[Operator]:
        return [Operator(**dict(r)) for r in
                self._conn.execute("SELECT * FROM operators ORDER BY username").fetchall()]

    def save_session(self, token_hash: str, username: str, role: str,
                     created_at: float, expires_at: float) -> None:
        with self._write_lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO sessions (token_hash, username, role, created_at, "
                "expires_at) VALUES (?,?,?,?,?)",
                (token_hash, username, role, created_at, expires_at))
            self._commit()

    def session(self, token_hash: str) -> Optional[dict]:
        row = self._conn.execute("SELECT * FROM sessions WHERE token_hash = ?",
                                 (token_hash,)).fetchone()
        return dict(row) if row else None

    def delete_session(self, token_hash: str) -> None:
        with self._write_lock:
            self._conn.execute("DELETE FROM sessions WHERE token_hash = ?", (token_hash,))
            self._commit()

    def purge_expired_sessions(self, now: float) -> None:
        with self._write_lock:
            self._conn.execute("DELETE FROM sessions WHERE expires_at < ?", (now,))
            self._commit()

    # -- control state -----------------------------------------------------
    def load_control_state(self) -> dict:
        row = self._conn.execute("SELECT * FROM control_state WHERE id = 1").fetchone()
        revoked = {r["agent_id"]: {"at": r["revoked_at"], "by": r["revoked_by"],
                                   "reason": r["reason"]}
                   for r in self._conn.execute("SELECT * FROM revocations").fetchall()}
        if row is None:
            return {"halted": False, "halted_at": None, "halt_reason": "",
                    "halted_by": "", "revoked": revoked}
        return {"halted": bool(row["halted"]), "halted_at": row["halted_at"],
                "halt_reason": row["halt_reason"], "halted_by": row["halted_by"],
                "revoked": revoked}

    def save_control_state(self, *, halted: bool, halted_at: Optional[float],
                           halt_reason: str, halted_by: str) -> None:
        with self._write_lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO control_state (id, halted, halted_at, halt_reason, "
                "halted_by) VALUES (1,?,?,?,?)",
                (int(halted), halted_at, halt_reason, halted_by))
            self._commit()

    def add_revocation(self, agent_id: str, at: float, by: str, reason: str) -> None:
        with self._write_lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO revocations (agent_id, revoked_at, revoked_by, reason) "
                "VALUES (?,?,?,?)", (agent_id, at, by, reason))
            self._commit()

    def remove_revocation(self, agent_id: str) -> None:
        with self._write_lock:
            self._conn.execute("DELETE FROM revocations WHERE agent_id = ?", (agent_id,))
            self._commit()

    # -- spend -------------------------------------------------------------
    def load_spend(self, day: str) -> list[tuple[str, str, float]]:
        return [(r["scope_type"], r["scope_key"], r["amount_usd"]) for r in
                self._conn.execute(
                    "SELECT scope_type, scope_key, amount_usd FROM spend_ledger WHERE day = ?",
                    (day,)).fetchall()]

    def add_spend(self, day: str, entries: Iterable[tuple[str, str, float]]) -> None:
        with self._write_lock:
            for scope_type, scope_key, amount in entries:
                self._conn.execute(
                    "INSERT INTO spend_ledger (day, scope_type, scope_key, amount_usd) "
                    "VALUES (?,?,?,?) ON CONFLICT(day, scope_type, scope_key) "
                    "DO UPDATE SET amount_usd = amount_usd + excluded.amount_usd",
                    (day, scope_type, scope_key, amount))
            self._commit()

    # -- counterparties ----------------------------------------------------
    def load_counterparties(self) -> dict[tuple[str, str], dict]:
        out: dict[tuple[str, str], dict] = {}
        for r in self._conn.execute("SELECT * FROM counterparties").fetchall():
            out[(r["agent_id"], r["counterparty"])] = {
                "first_seen": r["first_seen"], "last_seen": r["last_seen"],
                "payment_count": r["payment_count"], "total_usd": r["total_usd"]}
        return out

    def counterparty(self, agent_id: str, counterparty: str) -> Optional[dict]:
        """One row, on the hot path. Loading the whole table per decision was the
        kind of thing that only shows up under a benchmark."""
        row = self._conn.execute(
            "SELECT first_seen, last_seen, payment_count, total_usd FROM counterparties "
            "WHERE agent_id = ? AND counterparty = ?", (agent_id, counterparty)).fetchone()
        return dict(row) if row else None

    def record_counterparty(self, agent_id: str, counterparty: str,
                            amount_usd: float, now: float) -> None:
        with self._write_lock:
            self._conn.execute(
                "INSERT INTO counterparties (agent_id, counterparty, first_seen, last_seen, "
                "payment_count, total_usd) VALUES (?,?,?,?,1,?) "
                "ON CONFLICT(agent_id, counterparty) DO UPDATE SET "
                "last_seen = excluded.last_seen, payment_count = payment_count + 1, "
                "total_usd = total_usd + excluded.total_usd",
                (agent_id, counterparty, now, now, amount_usd))
            self._commit()

    # -- holds -------------------------------------------------------------
    def save_hold(self, hold: Hold) -> None:
        with self._write_lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO holds (seq, agent_id, status, created_at, "
                "escalates_at, expires_at, hold_json) VALUES (?,?,?,?,?,?,?)",
                (hold.seq, hold.agent_id, hold.status.value, hold.created_at,
                 hold.escalates_at, hold.expires_at, hold.model_dump_json()))
            self._commit()

    def load_open_holds(self) -> list[Hold]:
        return [Hold.model_validate_json(r["hold_json"]) for r in self._conn.execute(
            "SELECT hold_json FROM holds WHERE status IN ('pending','escalated') "
            "ORDER BY seq ASC").fetchall()]

    def load_hold(self, seq: int) -> Optional[Hold]:
        row = self._conn.execute("SELECT hold_json FROM holds WHERE seq = ?", (seq,)).fetchone()
        return Hold.model_validate_json(row["hold_json"]) if row else None

    def holds_history(self, limit: int = 100) -> list[Hold]:
        return [Hold.model_validate_json(r["hold_json"]) for r in self._conn.execute(
            "SELECT hold_json FROM holds ORDER BY seq DESC LIMIT ?", (limit,)).fetchall()]

    # -- incidents ---------------------------------------------------------
    def save_incident(self, inc: Incident) -> Incident:
        with self._write_lock:
            if inc.id:
                self._conn.execute(
                    "UPDATE incidents SET status = ?, incident_json = ? WHERE id = ?",
                    (inc.status.value, inc.model_dump_json(), inc.id))
            else:
                cur = self._conn.execute(
                    "INSERT INTO incidents (opened_at, agent_id, kind, status, incident_json) "
                    "VALUES (?,?,?,?,?)",
                    (inc.opened_at, inc.agent_id, inc.kind, inc.status.value, "{}"))
                inc.id = int(cur.lastrowid)
                self._conn.execute("UPDATE incidents SET incident_json = ? WHERE id = ?",
                                   (inc.model_dump_json(), inc.id))
            self._commit()
        return inc

    def incidents(self, status: Optional[str] = None, limit: int = 100) -> list[Incident]:
        sql = "SELECT incident_json FROM incidents"
        args: list[Any] = []
        if status:
            sql += " WHERE status = ?"; args.append(status)
        sql += " ORDER BY id DESC LIMIT ?"; args.append(limit)
        return [Incident.model_validate_json(r["incident_json"])
                for r in self._conn.execute(sql, args).fetchall()]

    def open_incident_for(self, agent_id: str, kind: str) -> Optional[Incident]:
        row = self._conn.execute(
            "SELECT incident_json FROM incidents WHERE agent_id = ? AND kind = ? "
            "AND status != 'closed' ORDER BY id DESC LIMIT 1", (agent_id, kind)).fetchone()
        return Incident.model_validate_json(row["incident_json"]) if row else None

    # -- accounts / ledger -------------------------------------------------
    def save_account(self, acct: Account) -> None:
        with self._write_lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO accounts (id, name, kind, currency, balance) "
                "VALUES (?,?,?,?,?)",
                (acct.id, acct.name, acct.kind, acct.currency, acct.balance))
            self._commit()

    def accounts(self) -> list[Account]:
        return [Account(**dict(r)) for r in
                self._conn.execute("SELECT * FROM accounts ORDER BY kind, id").fetchall()]

    def account(self, account_id: str) -> Optional[Account]:
        row = self._conn.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone()
        return Account(**dict(row)) if row else None

    def post_ledger_entry(self, entry: LedgerEntry) -> LedgerEntry:
        """Double-entry: one debit, one credit, same amount, one transaction."""
        with self._write_lock:
            cur = self._conn.execute(
                "INSERT INTO ledger_entries (at, audit_seq, debit_account, credit_account, "
                "amount_usd, memo) VALUES (?,?,?,?,?,?)",
                (entry.at, entry.audit_seq, entry.debit_account, entry.credit_account,
                 entry.amount_usd, entry.memo))
            entry.id = int(cur.lastrowid)
            self._conn.execute("UPDATE accounts SET balance = balance - ? WHERE id = ?",
                               (entry.amount_usd, entry.debit_account))
            self._conn.execute("UPDATE accounts SET balance = balance + ? WHERE id = ?",
                               (entry.amount_usd, entry.credit_account))
            self._commit()
        return entry

    def ledger_entries(self, limit: int = 100) -> list[LedgerEntry]:
        return [LedgerEntry(**dict(r)) for r in self._conn.execute(
            "SELECT * FROM ledger_entries ORDER BY id DESC LIMIT ?", (limit,)).fetchall()]

    # -- fx ----------------------------------------------------------------
    def save_rate(self, currency: str, usd_per_unit: float) -> None:
        with self._write_lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO fx_rates (currency, usd_per_unit, updated_at) "
                "VALUES (?,?,?)", (currency.upper(), usd_per_unit, time.time()))
            self._commit()

    def load_rates(self) -> dict[str, float]:
        return {r["currency"]: r["usd_per_unit"] for r in
                self._conn.execute("SELECT currency, usd_per_unit FROM fx_rates").fetchall()}

    # -- idempotency -------------------------------------------------------
    def find_idempotent(self, request_id: str, agent_id: str) -> Optional[dict]:
        row = self._conn.execute(
            "SELECT response_json FROM idempotency WHERE request_id = ? AND agent_id = ?",
            (request_id, agent_id)).fetchone()
        return json.loads(row["response_json"]) if row else None

    def save_idempotent(self, request_id: str, agent_id: str, audit_seq: int,
                        response: dict) -> None:
        with self._write_lock:
            self._conn.execute(
                "INSERT OR IGNORE INTO idempotency (request_id, agent_id, audit_seq, "
                "created_at, response_json) VALUES (?,?,?,?,?)",
                (request_id, agent_id, audit_seq, time.time(), json.dumps(response)))
            self._commit()

    # -- offline grants ----------------------------------------------------
    def save_offline_grant(self, grant_id: str, agent_id: str, grant_json: str,
                           issued_at: float, expires_at: float) -> None:
        with self._write_lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO offline_grants (grant_id, agent_id, grant_json, "
                "issued_at, expires_at) VALUES (?,?,?,?,?)",
                (grant_id, agent_id, grant_json, issued_at, expires_at))
            self._commit()

    def offline_grants(self, agent_id: Optional[str] = None) -> list[dict]:
        sql = "SELECT * FROM offline_grants"
        args: list[Any] = []
        if agent_id:
            sql += " WHERE agent_id = ?"; args.append(agent_id)
        sql += " ORDER BY issued_at DESC"
        return [dict(r) for r in self._conn.execute(sql, args).fetchall()]

    def consume_offline_grant(self, grant_id: str, amount_usd: float) -> None:
        with self._write_lock:
            self._conn.execute(
                "UPDATE offline_grants SET consumed_usd = consumed_usd + ?, "
                "consumed_count = consumed_count + 1 WHERE grant_id = ?",
                (amount_usd, grant_id))
            self._commit()

    # -- demo reset --------------------------------------------------------
    def reset_runtime(self) -> None:
        """Truncate everything that accumulates across rehearsals. Identity,
        policy and config survive; decisions, money and state do not."""
        with self._write_lock:
            self._conn.executescript(
                "DELETE FROM audit;"
                "DELETE FROM spend_ledger;"
                "DELETE FROM counterparties;"
                "DELETE FROM holds;"
                "DELETE FROM incidents;"
                "DELETE FROM ledger_entries;"
                "DELETE FROM revocations;"
                "DELETE FROM idempotency;"
                "DELETE FROM chain_checkpoints;"
                "DELETE FROM offline_grants;"
                "DELETE FROM control_state;"
            )
            self._commit()

    def close(self) -> None:
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            conn.close()
            self._local.conn = None
        if self._keeper is not None:
            self._keeper.close()
            self._keeper = None

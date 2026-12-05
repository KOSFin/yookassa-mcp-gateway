"""Lightweight SQLite (WAL) persistence for agents, roles, HITL approvals, policy, metrics, and webhooks."""

from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path
from typing import Any


class GatewayStorage:
    """Thread-safe SQLite storage with WAL journaling for production gateway state."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False, timeout=5.0)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _ensure_column(self, table: str, column: str, ddl: str) -> None:
        cols = {row["name"] for row in self._conn.execute(f"PRAGMA table_info({table})").fetchall()}
        if column not in cols:
            self._conn.execute(f"ALTER TABLE {table} ADD COLUMN {ddl}")

    def _init_schema(self) -> None:
        with self._lock, self._conn:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._conn.execute("PRAGMA busy_timeout=5000;")
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS agents (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    role TEXT NOT NULL,
                    token_hash TEXT NOT NULL UNIQUE,
                    token_preview TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    account_id TEXT NOT NULL DEFAULT 'shop_1551443',
                    allowed_tools_json TEXT NOT NULL DEFAULT '[]',
                    denied_tools_json TEXT NOT NULL DEFAULT '[]',
                    max_amount_minor INTEGER
                )
                """
            )
            self._ensure_column("agents", "account_id", "account_id TEXT NOT NULL DEFAULT 'shop_1551443'")
            self._ensure_column("agents", "allowed_tools_json", "allowed_tools_json TEXT NOT NULL DEFAULT '[]'")
            self._ensure_column("agents", "denied_tools_json", "denied_tools_json TEXT NOT NULL DEFAULT '[]'")
            self._ensure_column("agents", "max_amount_minor", "max_amount_minor INTEGER")

            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS custom_roles (
                    name TEXT PRIMARY KEY,
                    label TEXT NOT NULL,
                    description TEXT NOT NULL,
                    allowed_methods_json TEXT NOT NULL,
                    allowed_tools_json TEXT NOT NULL,
                    denied_tools_json TEXT NOT NULL,
                    can_save_actions INTEGER NOT NULL,
                    max_amount_minor INTEGER
                )
                """
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS approvals (
                    id TEXT PRIMARY KEY,
                    plan_hash TEXT NOT NULL,
                    plan_json TEXT NOT NULL,
                    risky_steps_json TEXT NOT NULL,
                    status TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    resolved_at TEXT,
                    result_json TEXT,
                    error TEXT
                )
                """
            )
            self._ensure_column("approvals", "account_id", "account_id TEXT NOT NULL DEFAULT 'shop_1551443'")
            self._ensure_column("approvals", "max_amount_minor", "max_amount_minor INTEGER")
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS policy_state (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    enabled INTEGER NOT NULL,
                    amount_threshold INTEGER NOT NULL
                )
                """
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS accounts (
                    id TEXT PRIMARY KEY,
                    nickname TEXT NOT NULL,
                    label TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )
                """
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS account_metrics_counters (
                    account_id TEXT NOT NULL,
                    key TEXT NOT NULL,
                    value INTEGER NOT NULL,
                    PRIMARY KEY (account_id, key)
                )
                """
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS audit_events (
                    id TEXT PRIMARY KEY,
                    timestamp TEXT NOT NULL,
                    account_id TEXT NOT NULL DEFAULT 'shop_1551443',
                    kind TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    status TEXT NOT NULL,
                    agent_name TEXT NOT NULL,
                    agent_role TEXT NOT NULL,
                    rest_calls INTEGER NOT NULL,
                    roundtrips_saved INTEGER NOT NULL,
                    duration_ms REAL NOT NULL,
                    returned_bytes INTEGER NOT NULL,
                    returned_tokens INTEGER NOT NULL,
                    saved_tokens INTEGER NOT NULL,
                    error TEXT,
                    response_preview TEXT NOT NULL
                )
                """
            )
            self._ensure_column("audit_events", "account_id", "account_id TEXT NOT NULL DEFAULT 'shop_1551443'")
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS metrics_counters (
                    key TEXT PRIMARY KEY,
                    value INTEGER NOT NULL
                )
                """
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS webhook_deliveries (
                    id TEXT PRIMARY KEY,
                    timestamp TEXT NOT NULL,
                    event TEXT NOT NULL,
                    rule_id TEXT NOT NULL,
                    action_name TEXT NOT NULL,
                    account_id TEXT NOT NULL DEFAULT 'shop_1551443',
                    dry_run INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    result_json TEXT,
                    error TEXT
                )
                """
            )
            self._ensure_column(
                "webhook_deliveries",
                "account_id",
                "account_id TEXT NOT NULL DEFAULT 'shop_1551443'",
            )

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def reset_all(self) -> None:
        """Erase all persisted runtime state (agents, custom roles, approvals, policy, metrics, webhooks)."""
        with self._lock, self._conn:
            for table in (
                "accounts",
                "account_metrics_counters",
                "agents",
                "custom_roles",
                "approvals",
                "policy_state",
                "audit_events",
                "metrics_counters",
                "webhook_deliveries",
            ):
                self._conn.execute(f"DELETE FROM {table}")

    # --- Accounts ---

    def save_account(self, *, account_id: str, nickname: str, label: str, created_at: str) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO accounts (id, nickname, label, created_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    nickname = excluded.nickname,
                    label = excluded.label
                """,
                (account_id, nickname, label, created_at),
            )

    def delete_account(self, account_id: str) -> bool:
        with self._lock, self._conn:
            cur = self._conn.execute("DELETE FROM accounts WHERE id = ?", (account_id,))
            return cur.rowcount > 0

    def load_accounts(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, nickname, label, created_at FROM accounts ORDER BY rowid ASC"
            ).fetchall()
        return [dict(row) for row in rows]

    def delete_agents_for_account(self, account_id: str) -> int:
        with self._lock, self._conn:
            cur = self._conn.execute("DELETE FROM agents WHERE account_id = ?", (account_id,))
            return cur.rowcount

    # --- Custom Roles ---

    def save_custom_role(
        self,
        *,
        name: str,
        label: str,
        description: str,
        allowed_methods: list[str],
        allowed_tools: list[str],
        denied_tools: list[str],
        can_save_actions: bool,
        max_amount_minor: int | None,
    ) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO custom_roles (
                    name, label, description, allowed_methods_json,
                    allowed_tools_json, denied_tools_json, can_save_actions, max_amount_minor
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(name) DO UPDATE SET
                    label = excluded.label,
                    description = excluded.description,
                    allowed_methods_json = excluded.allowed_methods_json,
                    allowed_tools_json = excluded.allowed_tools_json,
                    denied_tools_json = excluded.denied_tools_json,
                    can_save_actions = excluded.can_save_actions,
                    max_amount_minor = excluded.max_amount_minor
                """,
                (
                    name,
                    label,
                    description,
                    json.dumps(allowed_methods, ensure_ascii=False),
                    json.dumps(allowed_tools, ensure_ascii=False),
                    json.dumps(denied_tools, ensure_ascii=False),
                    1 if can_save_actions else 0,
                    max_amount_minor,
                ),
            )

    def delete_custom_role(self, name: str) -> bool:
        with self._lock, self._conn:
            cur = self._conn.execute("DELETE FROM custom_roles WHERE name = ?", (name,))
            return cur.rowcount > 0

    def load_custom_roles(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT name, label, description, allowed_methods_json,
                       allowed_tools_json, denied_tools_json, can_save_actions, max_amount_minor
                FROM custom_roles
                ORDER BY rowid ASC
                """
            ).fetchall()
        out: list[dict[str, Any]] = []
        for row in rows:
            out.append(
                {
                    "name": row["name"],
                    "label": row["label"],
                    "description": row["description"],
                    "allowed_methods": json.loads(row["allowed_methods_json"]),
                    "allowed_tools": json.loads(row["allowed_tools_json"]),
                    "denied_tools": json.loads(row["denied_tools_json"]),
                    "can_save_actions": bool(row["can_save_actions"]),
                    "max_amount_minor": row["max_amount_minor"],
                }
            )
        return out

    # --- Agents (hashed tokens only) ---

    def save_agent(
        self,
        *,
        agent_id: str,
        name: str,
        role: str,
        token_hash: str,
        token_preview: str,
        created_at: str,
        account_id: str = "shop_1551443",
        allowed_tools: list[str] | None = None,
        denied_tools: list[str] | None = None,
        max_amount_minor: int | None = None,
    ) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO agents (
                    id, name, role, token_hash, token_preview, created_at,
                    account_id, allowed_tools_json, denied_tools_json, max_amount_minor
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    agent_id,
                    name,
                    role,
                    token_hash,
                    token_preview,
                    created_at,
                    account_id,
                    json.dumps(allowed_tools or [], ensure_ascii=False),
                    json.dumps(denied_tools or [], ensure_ascii=False),
                    max_amount_minor,
                ),
            )

    def delete_agent(self, agent_id: str) -> bool:
        with self._lock, self._conn:
            cur = self._conn.execute("DELETE FROM agents WHERE id = ?", (agent_id,))
            return cur.rowcount > 0

    def load_agents(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT id, name, role, token_hash, token_preview, created_at,
                       account_id, allowed_tools_json, denied_tools_json, max_amount_minor
                FROM agents ORDER BY rowid ASC
                """
            ).fetchall()
        out: list[dict[str, Any]] = []
        for row in rows:
            out.append(
                {
                    "id": row["id"],
                    "name": row["name"],
                    "role": row["role"],
                    "token_hash": row["token_hash"],
                    "token_preview": row["token_preview"],
                    "created_at": row["created_at"],
                    "account_id": row["account_id"] or "shop_1551443",
                    "allowed_tools": json.loads(row["allowed_tools_json"] or "[]"),
                    "denied_tools": json.loads(row["denied_tools_json"] or "[]"),
                    "max_amount_minor": row["max_amount_minor"],
                }
            )
        return out

    # --- HITL policy & approvals ---

    def load_policy(self) -> tuple[bool, int] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT enabled, amount_threshold FROM policy_state WHERE id = 1"
            ).fetchone()
        if row is None:
            return None
        return bool(row["enabled"]), int(row["amount_threshold"])

    def save_policy(self, enabled: bool, amount_threshold: int) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO policy_state (id, enabled, amount_threshold)
                VALUES (1, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    enabled = excluded.enabled,
                    amount_threshold = excluded.amount_threshold
                """,
                (1 if enabled else 0, int(amount_threshold)),
            )

    def transition_approval(self, approval_id: str, expected: str, status: str, resolved_at: str) -> bool:
        with self._lock, self._conn:
            cursor = self._conn.execute(
                "UPDATE approvals SET status = ?, resolved_at = ? WHERE id = ? AND status = ?",
                (status, resolved_at, approval_id, expected),
            )
            return cursor.rowcount == 1

    def upsert_approval(self, item: dict[str, Any]) -> None:
        plan_json = json.dumps(item["plan"], ensure_ascii=False)
        risky_json = json.dumps(item["risky_steps"], ensure_ascii=False)
        result_json = json.dumps(item["result"], ensure_ascii=False) if item.get("result") is not None else None
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO approvals (
                    id, plan_hash, plan_json, risky_steps_json, status, created_at, resolved_at, result_json, error, account_id, max_amount_minor
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    status = excluded.status,
                    resolved_at = excluded.resolved_at,
                    result_json = excluded.result_json,
                    error = excluded.error
                """,
                (
                    item["id"],
                    item["plan_hash"],
                    plan_json,
                    risky_json,
                    item["status"],
                    item["created_at"],
                    item.get("resolved_at"),
                    result_json,
                    item.get("error"),
                    item["account_id"],
                    item.get("max_amount_minor"),
                ),
            )

    def load_approvals(self, limit: int = 100) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT id, plan_hash, plan_json, risky_steps_json, status, created_at, resolved_at, result_json, error, account_id, max_amount_minor
                FROM approvals
                ORDER BY rowid DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for row in rows:
            out.append(
                {
                    "id": row["id"],
                    "plan_hash": row["plan_hash"],
                    "max_amount_minor": row["max_amount_minor"],
                    "account_id": row["account_id"],
                    "plan": json.loads(row["plan_json"]),
                    "risky_steps": json.loads(row["risky_steps_json"]),
                    "status": row["status"],
                    "created_at": row["created_at"],
                    "resolved_at": row["resolved_at"],
                    "result": json.loads(row["result_json"]) if row["result_json"] is not None else None,
                    "error": row["error"],
                }
            )
        return out

    # --- Metrics counters & audit events ---

    def load_counters(self) -> dict[str, int]:
        with self._lock:
            rows = self._conn.execute("SELECT key, value FROM metrics_counters").fetchall()
        return {row["key"]: int(row["value"]) for row in rows}

    def load_account_counters(self) -> dict[str, dict[str, int]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT account_id, key, value FROM account_metrics_counters"
            ).fetchall()
            if not rows:
                legacy_rows = self._conn.execute("SELECT key, value FROM metrics_counters").fetchall()
                if legacy_rows:
                    return {
                        "shop_1551443": {row["key"]: int(row["value"]) for row in legacy_rows}
                    }
                return {}
        out: dict[str, dict[str, int]] = {}
        for row in rows:
            out.setdefault(row["account_id"], {})[row["key"]] = int(row["value"])
        return out

    def save_counters(self, counters: dict[str, int]) -> None:
        with self._lock, self._conn:
            self._conn.executemany(
                """
                INSERT INTO metrics_counters (key, value)
                VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                [(k, int(v)) for k, v in counters.items()],
            )

    def save_account_counters(self, account_id: str, counters: dict[str, int]) -> None:
        with self._lock, self._conn:
            self._conn.executemany(
                """
                INSERT INTO account_metrics_counters (account_id, key, value)
                VALUES (?, ?, ?)
                ON CONFLICT(account_id, key) DO UPDATE SET value = excluded.value
                """,
                [(account_id, k, int(v)) for k, v in counters.items()],
            )

    def delete_account_metrics(self, account_id: str) -> None:
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM account_metrics_counters WHERE account_id = ?", (account_id,))
            self._conn.execute("DELETE FROM audit_events WHERE account_id = ?", (account_id,))

    def append_audit_event(self, event: dict[str, Any]) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO audit_events (
                    id, timestamp, account_id, kind, summary, status, agent_name, agent_role,
                    rest_calls, roundtrips_saved, duration_ms, returned_bytes,
                    returned_tokens, saved_tokens, error, response_preview
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    event["id"],
                    event["timestamp"],
                    event.get("account_id", "shop_1551443"),
                    event["kind"],
                    event["summary"],
                    event["status"],
                    event.get("agent_name", "default"),
                    event.get("agent_role", "admin"),
                    int(event.get("rest_calls", 0)),
                    int(event.get("roundtrips_saved", 0)),
                    float(event.get("duration_ms", 0.0)),
                    int(event.get("returned_bytes", 0)),
                    int(event.get("returned_tokens", 0)),
                    int(event.get("saved_tokens", 0)),
                    event.get("error"),
                    event.get("response_preview", ""),
                ),
            )

    def load_audit_events(self, limit: int = 100, account_id: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            if account_id:
                rows = self._conn.execute(
                    """
                    SELECT id, timestamp, account_id, kind, summary, status, agent_name, agent_role,
                           rest_calls, roundtrips_saved, duration_ms, returned_bytes,
                           returned_tokens, saved_tokens, error, response_preview
                    FROM audit_events
                    WHERE account_id = ?
                    ORDER BY rowid DESC
                    LIMIT ?
                    """,
                    (account_id, limit),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT id, timestamp, account_id, kind, summary, status, agent_name, agent_role,
                           rest_calls, roundtrips_saved, duration_ms, returned_bytes,
                           returned_tokens, saved_tokens, error, response_preview
                    FROM audit_events
                    ORDER BY rowid DESC
                    LIMIT ?
                    """,
                    (limit,),
                ).fetchall()
        return [dict(row) for row in rows]

    # --- Webhook deliveries ---

    def append_webhook_delivery(self, entry: dict[str, Any]) -> None:
        result_json = json.dumps(entry["result"], ensure_ascii=False) if entry.get("result") is not None else None
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO webhook_deliveries (
                    id, timestamp, event, rule_id, action_name, account_id, dry_run, status, result_json, error
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    entry["id"],
                    entry["timestamp"],
                    entry["event"],
                    entry["rule_id"],
                    entry["action_name"],
                    str(entry.get("account_id") or "shop_1551443"),
                    1 if entry.get("dry_run") else 0,
                    entry["status"],
                    result_json,
                    entry.get("error"),
                ),
            )

    def load_webhook_deliveries(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT id, timestamp, event, rule_id, action_name, account_id, dry_run, status, result_json, error
                FROM webhook_deliveries
                ORDER BY rowid DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for row in rows:
            out.append(
                {
                    "id": row["id"],
                    "timestamp": row["timestamp"],
                    "event": row["event"],
                    "rule_id": row["rule_id"],
                    "action_name": row["action_name"],
                    "account_id": row["account_id"] or "shop_1551443",
                    "dry_run": bool(row["dry_run"]),
                    "status": row["status"],
                    "result": json.loads(row["result_json"]) if row["result_json"] is not None else None,
                    "error": row["error"],
                }
            )
        return out

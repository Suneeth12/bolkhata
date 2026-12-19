from __future__ import annotations

import os
import sqlite3
from typing import Any

import httpx


def _turso_value(val: Any) -> dict[str, Any]:
    if val is None:
        return {"type": "null"}
    if isinstance(val, bool):
        return {"type": "integer", "value": "1" if val else "0"}
    if isinstance(val, int):
        return {"type": "integer", "value": str(val)}
    if isinstance(val, float):
        return {"type": "float", "value": val}
    return {"type": "text", "value": str(val)}


def _turso_decode(cell: dict[str, Any]) -> Any:
    t = cell.get("type")
    if t == "null":
        return None
    if t == "integer":
        return int(cell["value"])
    if t == "float":
        return float(cell["value"])
    return cell.get("value")


SCHEMA_STATEMENTS = [
    """
    CREATE TABLE IF NOT EXISTS customers (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL UNIQUE,
        phone TEXT DEFAULT '',
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS entries (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        customer_id INTEGER NOT NULL,
        kind TEXT NOT NULL CHECK(kind IN ('udhaar','jama')),
        amount_paise INTEGER NOT NULL CHECK(amount_paise > 0),
        note TEXT DEFAULT '',
        status TEXT NOT NULL DEFAULT 'COMMITTED' CHECK(status IN ('COMMITTED','REVERSED')),
        created_at TEXT NOT NULL,
        FOREIGN KEY(customer_id) REFERENCES customers(id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS pending_drafts (
        session_id TEXT PRIMARY KEY,
        customer_id INTEGER,
        customer_name TEXT,
        candidate_ids_json TEXT DEFAULT '[]',
        kind TEXT NOT NULL,
        amount_paise INTEGER NOT NULL,
        note TEXT DEFAULT '',
        reason TEXT NOT NULL,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS traces (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        session_id TEXT NOT NULL,
        mode TEXT NOT NULL,
        raw_transcript TEXT NOT NULL,
        redacted_transcript TEXT NOT NULL,
        language TEXT DEFAULT 'auto',
        keyterms_count INTEGER DEFAULT 0,
        intent_json TEXT NOT NULL,
        guardrail_state TEXT NOT NULL,
        stt_ms INTEGER DEFAULT 0,
        llm_ms INTEGER DEFAULT 0,
        tts_ms INTEGER DEFAULT 0,
        error TEXT DEFAULT '',
        created_at TEXT NOT NULL
    )
    """,
]


class Database:
    """SQLite locally (or when BOLKHATA_DB_PATH is forced); pooled Turso HTTP /v2/pipeline in cloud."""

    def __init__(self, db_path: str | None = None) -> None:
        forced_local = bool(db_path or os.getenv("BOLKHATA_DB_PATH", "").strip())
        turso_url = os.getenv("TURSO_DATABASE_URL", "").strip()
        turso_token = os.getenv("TURSO_AUTH_TOKEN", "").strip()
        self.turso_enabled = bool(turso_url and turso_token and not forced_local)
        self.turso_url = turso_url.replace("libsql://", "https://").rstrip("/")
        self.turso_token = turso_token
        self._http = httpx.Client(timeout=15.0) if self.turso_enabled else None

        if db_path:
            self.db_path = db_path
        elif os.getenv("BOLKHATA_DB_PATH", "").strip():
            self.db_path = os.environ["BOLKHATA_DB_PATH"].strip()
        elif os.getenv("VERCEL") == "1":
            self.db_path = "/tmp/bolkhata.db"
        else:
            self.db_path = os.path.join(os.getcwd(), "bolkhata.db")

    @property
    def backend_name(self) -> str:
        return "turso" if self.turso_enabled else "sqlite"

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    def _turso_exec(self, sql: str, params: tuple[Any, ...] = ()) -> tuple[list[str], list[list[Any]], int | None]:
        url = f"{self.turso_url}/v2/pipeline"
        headers = {"Authorization": f"Bearer {self.turso_token}", "Content-Type": "application/json"}
        body = {
            "requests": [
                {"type": "execute", "stmt": {"sql": sql, "args": [_turso_value(p) for p in params]}},
                {"type": "close"},
            ]
        }
        client = self._http or httpx.Client(timeout=15.0)
        resp = client.post(url, headers=headers, json=body)
        resp.raise_for_status()
        data = resp.json()
        first = data["results"][0]
        if first.get("type") == "error":
            raise RuntimeError(first.get("error", {}).get("message", "Turso query failed"))
        result = first["response"]["result"]
        cols = [c["name"] for c in result.get("cols", [])]
        rows = [[_turso_decode(cell) for cell in r] for r in result.get("rows", [])]
        last_id = result.get("last_insert_rowid")
        return cols, rows, int(last_id) if last_id is not None else None

    def query(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        if self.turso_enabled:
            cols, rows, _ = self._turso_exec(sql, params)
            return [dict(zip(cols, r)) for r in rows]
        with self._connect() as conn:
            cur = conn.execute(sql, params)
            return [dict(r) for r in cur.fetchall()]

    def query_batch(self, statements: list[tuple[str, tuple[Any, ...]]]) -> list[list[dict[str, Any]]]:
        if not statements:
            return []
        if self.turso_enabled:
            url = f"{self.turso_url}/v2/pipeline"
            headers = {"Authorization": f"Bearer {self.turso_token}", "Content-Type": "application/json"}
            reqs: list[dict[str, Any]] = [
                {"type": "execute", "stmt": {"sql": sql, "args": [_turso_value(p) for p in params]}}
                for sql, params in statements
            ]
            reqs.append({"type": "close"})
            client = self._http or httpx.Client(timeout=15.0)
            resp = client.post(url, headers=headers, json={"requests": reqs})
            resp.raise_for_status()
            out: list[list[dict[str, Any]]] = []
            for res in resp.json().get("results", [])[: len(statements)]:
                if res.get("type") == "error":
                    raise RuntimeError(res.get("error", {}).get("message", "Turso query batch failed"))
                result = res["response"]["result"]
                cols = [c["name"] for c in result.get("cols", [])]
                rows = [[_turso_decode(cell) for cell in r] for r in result.get("rows", [])]
                out.append([dict(zip(cols, r)) for r in rows])
            return out
        with self._connect() as conn:
            return [[dict(r) for r in conn.execute(sql, params).fetchall()] for sql, params in statements]

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> int | None:
        if self.turso_enabled:
            _, _, last_id = self._turso_exec(sql, params)
            return last_id
        with self._connect() as conn:
            cur = conn.execute(sql, params)
            conn.commit()
            return int(cur.lastrowid) if cur.lastrowid else None

    def execute_batch(self, statements: list[tuple[str, tuple[Any, ...]]]) -> None:
        if not statements:
            return
        if self.turso_enabled:
            url = f"{self.turso_url}/v2/pipeline"
            headers = {"Authorization": f"Bearer {self.turso_token}", "Content-Type": "application/json"}
            reqs: list[dict[str, Any]] = [
                {"type": "execute", "stmt": {"sql": sql, "args": [_turso_value(p) for p in params]}}
                for sql, params in statements
            ]
            reqs.append({"type": "close"})
            client = self._http or httpx.Client(timeout=15.0)
            resp = client.post(url, headers=headers, json={"requests": reqs})
            resp.raise_for_status()
            for res in resp.json().get("results", []):
                if res.get("type") == "error":
                    raise RuntimeError(res.get("error", {}).get("message", "Turso batch failed"))
            return
        with self._connect() as conn:
            for sql, params in statements:
                conn.execute(sql, params)
            conn.commit()

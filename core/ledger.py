from __future__ import annotations

import difflib
import json
import os
import re
import sqlite3
from datetime import datetime, timezone
from typing import Any
from urllib.parse import quote

import httpx

PHONE_RE = re.compile(r"(?<!\d)(?:\+91[\s-]?)?[6-9]\d{9}(?!\d)")
AADHAAR_RE = re.compile(r"(?<!\d)\d{4}[\s-]?\d{4}[\s-]?\d{4}(?!\d)")
PAN_RE = re.compile(r"\b[A-Z]{5}\d{4}[A-Z]\b")
EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")

MAX_AMOUNT_RUPEES = 100_000.0

SEED_CUSTOMERS = [
    ("Ramesh", "9876501111", 450, "2kg rice, dal"),
    ("Ramesh Babu", "9876502222", 1200, "cooking oil tin, atta"),
    ("Sunita Devi", "9876503333", 750, "milk & groceries"),
    ("Lakshmi Narayana", "9876504444", 320, "sugar, tea powder"),
    ("Venkatesh", "9876505555", 0, ""),
]


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def redact_pii(text: str) -> str:
    if not text:
        return ""
    masked = EMAIL_RE.sub("[EMAIL_REDACTED]", text)
    masked = PAN_RE.sub("[PAN_REDACTED]", masked)
    masked = AADHAAR_RE.sub("[AADHAAR_REDACTED]", masked)
    masked = PHONE_RE.sub("[PHONE_REDACTED]", masked)
    return masked


def format_rupees(paise: int) -> str:
    rupees = paise / 100.0
    if rupees.is_integer():
        return f"₹{int(rupees):,}"
    return f"₹{rupees:,.2f}"


def build_whatsapp_link(
    customer_name: str,
    phone: str,
    balance_paise: int,
    shop_name: str | None = None,
    upi_id: str | None = None,
    last_action: str = "",
) -> str:
    shop = shop_name or os.getenv("SHOP_NAME", "BolKhata Counter")
    raw_upi = upi_id if upi_id is not None else os.getenv("SHOP_UPI_ID", "")
    upi = "" if raw_upi.strip().lower() in ("", "shop@upi", "your@upi") else raw_upi.strip()
    bal_str = format_rupees(balance_paise)
    lines = [f"Namaste {customer_name},"]
    if last_action:
        lines.append(last_action)
    if balance_paise > 0:
        lines.append(f"Your pending balance at {shop} is {bal_str}.")
        if upi:
            lines.append(f"UPI: {upi}")
    elif balance_paise == 0:
        lines.append(f"Your balance at {shop} is settled (₹0). Thank you!")
    else:
        lines.append(f"Advance credit at {shop}: {format_rupees(abs(balance_paise))}.")
    msg = quote("\n".join(lines), safe="")
    digits = re.sub(r"\D", "", phone or "")
    if len(digits) == 10:
        return f"https://wa.me/91{digits}?text={msg}"
    if len(digits) == 12 and digits.startswith("91"):
        return f"https://wa.me/{digits}?text={msg}"
    return f"https://wa.me/?text={msg}"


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


class _DB:
    """Thin DB adapter: local SQLite by default, Turso HTTP /v2/pipeline when configured."""

    def __init__(self, db_path: str | None = None) -> None:
        turso_url = os.getenv("TURSO_DATABASE_URL", "").strip()
        turso_token = os.getenv("TURSO_AUTH_TOKEN", "").strip()
        self.turso_enabled = bool(turso_url and turso_token and not db_path)
        self.turso_url = turso_url.replace("libsql://", "https://").rstrip("/")
        self.turso_token = turso_token

        if db_path:
            self.db_path = db_path
        elif os.getenv("BOLKHATA_DB_PATH"):
            self.db_path = os.environ["BOLKHATA_DB_PATH"]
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
                {
                    "type": "execute",
                    "stmt": {"sql": sql, "args": [_turso_value(p) for p in params]},
                },
                {"type": "close"},
            ]
        }
        with httpx.Client(timeout=15.0) as client:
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

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> int | None:
        if self.turso_enabled:
            _, _, last_id = self._turso_exec(sql, params)
            return last_id
        with self._connect() as conn:
            cur = conn.execute(sql, params)
            conn.commit()
            return int(cur.lastrowid) if cur.lastrowid else None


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


class Ledger:
    def __init__(self, db_path: str | None = None) -> None:
        self.db = _DB(db_path=db_path)
        self.init_schema()
        self.seed_if_empty()

    @property
    def backend_name(self) -> str:
        return self.db.backend_name

    def init_schema(self) -> None:
        for stmt in SCHEMA_STATEMENTS:
            self.db.execute(stmt)

    def seed_if_empty(self) -> None:
        rows = self.db.query("SELECT COUNT(*) AS cnt FROM customers")
        if rows and rows[0]["cnt"] > 0:
            return
        now = utc_now_iso()
        for name, phone, opening_rupees, note in SEED_CUSTOMERS:
            cid = self.db.execute(
                "INSERT INTO customers (name, phone, created_at) VALUES (?, ?, ?)",
                (name, phone, now),
            )
            if cid and opening_rupees > 0:
                self.db.execute(
                    "INSERT INTO entries (customer_id, kind, amount_paise, note, status, created_at) VALUES (?, 'udhaar', ?, ?, 'COMMITTED', ?)",
                    (cid, int(opening_rupees * 100), note, now),
                )

    def reset_demo(self) -> None:
        self.db.execute("DELETE FROM pending_drafts")
        self.db.execute("DELETE FROM entries")
        self.db.execute("DELETE FROM customers")
        self.db.execute("DELETE FROM traces")
        self.seed_if_empty()

    def list_customer_names(self) -> list[str]:
        rows = self.db.query("SELECT name FROM customers ORDER BY name ASC")
        return [r["name"] for r in rows]

    def add_customer(self, name: str, phone: str = "") -> dict[str, Any]:
        clean = re.sub(r"\s+", " ", name.strip())
        if not clean:
            raise ValueError("Customer name is required.")
        clean_phone = re.sub(r"\D", "", phone or "")[-10:]
        existing = self.db.query(
            "SELECT id, name, phone FROM customers WHERE LOWER(name) = LOWER(?)",
            (clean,),
        )
        if existing:
            return existing[0]
        cid = self.db.execute(
            "INSERT INTO customers (name, phone, created_at) VALUES (?, ?, ?)",
            (clean, clean_phone, utc_now_iso()),
        )
        return {"id": cid, "name": clean, "phone": clean_phone}

    def get_customer_balance_paise(self, customer_id: int) -> int:
        rows = self.db.query(
            """
            SELECT COALESCE(SUM(CASE WHEN kind='udhaar' THEN amount_paise ELSE -amount_paise END), 0) AS bal
            FROM entries
            WHERE customer_id = ? AND status = 'COMMITTED'
            """,
            (customer_id,),
        )
        return int(rows[0]["bal"]) if rows else 0

    def get_customer_by_id(self, customer_id: int) -> dict[str, Any] | None:
        rows = self.db.query("SELECT id, name, phone FROM customers WHERE id = ?", (customer_id,))
        return rows[0] if rows else None

    def find_customer_matches(self, query: str) -> list[dict[str, Any]]:
        q = re.sub(r"\s+", " ", (query or "").strip().lower())
        if not q:
            return []
        customers = self.db.query("SELECT id, name, phone FROM customers ORDER BY name ASC")
        enriched = []
        for c in customers:
            bal = self.get_customer_balance_paise(c["id"])
            enriched.append({**c, "balance_paise": bal, "balance_display": format_rupees(bal)})

        # Token/prefix containment runs first so "ramesh" intentionally collides with
        # both "Ramesh" and "Ramesh Babu" and triggers the disambiguation guardrail.
        token_hits = []
        for c in enriched:
            nl = c["name"].lower()
            tokens = nl.split()
            if nl == q or nl.startswith(q + " ") or q in tokens or all(t in tokens for t in q.split()):
                token_hits.append(c)
        if token_hits:
            return token_hits

        # Fallback: fuzzy edit similarity >= 0.72 for noisy STT spelling variance.
        scored = []
        for c in enriched:
            nl = c["name"].lower()
            ratio = max(
                difflib.SequenceMatcher(None, q, nl).ratio(),
                max((difflib.SequenceMatcher(None, q, t).ratio() for t in nl.split()), default=0.0),
            )
            if ratio >= 0.72:
                scored.append((ratio, c))
        scored.sort(key=lambda item: item[0], reverse=True)
        return [c for _, c in scored]

    def get_pending_draft(self, session_id: str) -> dict[str, Any] | None:
        rows = self.db.query("SELECT * FROM pending_drafts WHERE session_id = ?", (session_id,))
        if not rows:
            return None
        row = rows[0]
        candidate_ids = json.loads(row.get("candidate_ids_json") or "[]")
        candidates = []
        for cid in candidate_ids:
            cust = self.get_customer_by_id(int(cid))
            if cust:
                bal = self.get_customer_balance_paise(cust["id"])
                candidates.append({**cust, "balance_paise": bal, "balance_display": format_rupees(bal)})
        return {
            "session_id": row["session_id"],
            "customer_id": row["customer_id"],
            "customer_name": row["customer_name"],
            "candidates": candidates,
            "kind": row["kind"],
            "amount_paise": int(row["amount_paise"]),
            "amount_rupees": round(int(row["amount_paise"]) / 100.0, 2),
            "amount_display": format_rupees(int(row["amount_paise"])),
            "note": row["note"] or "",
            "reason": row["reason"],
            "created_at": row["created_at"],
        }

    def propose_entry(
        self,
        session_id: str,
        customer_query: str,
        kind: str,
        amount_rupees: float | None,
        note: str = "",
    ) -> dict[str, Any]:
        if kind not in ("udhaar", "jama"):
            raise ValueError("kind must be 'udhaar' or 'jama'")
        if amount_rupees is None or amount_rupees <= 0 or amount_rupees > MAX_AMOUNT_RUPEES:
            return {
                "guardrail_state": "BLOCKED_INVALID_AMOUNT",
                "message": f"Blocked: please say a valid amount between ₹1 and ₹{int(MAX_AMOUNT_RUPEES):,}.",
                "draft": None,
            }

        amount_paise = int(round(amount_rupees * 100))
        clean_note = redact_pii((note or "").strip())[:160]
        matches = self.find_customer_matches(customer_query)
        now = utc_now_iso()
        label = "udhaar (credit)" if kind == "udhaar" else "jama (payment)"
        amt_str = format_rupees(amount_paise)

        if len(matches) >= 2:
            cand_ids = [m["id"] for m in matches]
            self.db.execute(
                """
                INSERT INTO pending_drafts (session_id, customer_id, customer_name, candidate_ids_json, kind, amount_paise, note, reason, created_at)
                VALUES (?, NULL, ?, ?, ?, ?, ?, 'AMBIGUOUS_CUSTOMER', ?)
                ON CONFLICT(session_id) DO UPDATE SET
                    customer_id=NULL,
                    customer_name=excluded.customer_name,
                    candidate_ids_json=excluded.candidate_ids_json,
                    kind=excluded.kind,
                    amount_paise=excluded.amount_paise,
                    note=excluded.note,
                    reason=excluded.reason,
                    created_at=excluded.created_at
                """,
                (session_id, customer_query.strip(), json.dumps(cand_ids), kind, amount_paise, clean_note, now),
            )
            options = " or ".join(f"{m['name']} ({m['balance_display']})" for m in matches[:4])
            return {
                "guardrail_state": "BLOCKED_AMBIGUOUS_CUSTOMER",
                "message": f"Found multiple matches for '{customer_query.strip()}'. Did you mean {options}? Nothing saved yet.",
                "draft": self.get_pending_draft(session_id),
            }

        if len(matches) == 0:
            clean_name = re.sub(r"\s+", " ", (customer_query or "").strip())
            if not clean_name:
                return {
                    "guardrail_state": "BLOCKED_MISSING_CUSTOMER",
                    "message": "I did not catch the customer name. Please say the name and amount again.",
                    "draft": None,
                }
            self.db.execute(
                """
                INSERT INTO pending_drafts (session_id, customer_id, customer_name, candidate_ids_json, kind, amount_paise, note, reason, created_at)
                VALUES (?, NULL, ?, '[]', ?, ?, ?, 'NEW_CUSTOMER_CONFIRM', ?)
                ON CONFLICT(session_id) DO UPDATE SET
                    customer_id=NULL,
                    customer_name=excluded.customer_name,
                    candidate_ids_json='[]',
                    kind=excluded.kind,
                    amount_paise=excluded.amount_paise,
                    note=excluded.note,
                    reason=excluded.reason,
                    created_at=excluded.created_at
                """,
                (session_id, clean_name, kind, amount_paise, clean_note, now),
            )
            return {
                "guardrail_state": "PENDING_NEW_CUSTOMER",
                "message": f"'{clean_name}' is not in the khata yet. Confirm to create customer and save {amt_str} {label}?",
                "draft": self.get_pending_draft(session_id),
            }

        match = matches[0]
        self.db.execute(
            """
            INSERT INTO pending_drafts (session_id, customer_id, customer_name, candidate_ids_json, kind, amount_paise, note, reason, created_at)
            VALUES (?, ?, ?, '[]', ?, ?, ?, 'READBACK_CONFIRM', ?)
            ON CONFLICT(session_id) DO UPDATE SET
                customer_id=excluded.customer_id,
                customer_name=excluded.customer_name,
                candidate_ids_json='[]',
                kind=excluded.kind,
                amount_paise=excluded.amount_paise,
                note=excluded.note,
                reason=excluded.reason,
                created_at=excluded.created_at
            """,
            (session_id, match["id"], match["name"], kind, amount_paise, clean_note, now),
        )
        note_part = f" for {clean_note}" if clean_note else ""
        return {
            "guardrail_state": "PENDING_CONFIRM",
            "message": f"Please confirm: {amt_str} {label} for {match['name']}{note_part}. Current balance is {match['balance_display']}. Say confirm or cancel.",
            "draft": self.get_pending_draft(session_id),
        }

    def resolve_draft(
        self,
        session_id: str,
        decision: str,
        chosen_customer_id: int | None = None,
        corrected_amount: float | None = None,
    ) -> dict[str, Any]:
        draft = self.get_pending_draft(session_id)
        if not draft:
            return {
                "guardrail_state": "NO_PENDING_DRAFT",
                "message": "There is no pending entry to confirm or cancel.",
                "draft": None,
            }

        if decision == "cancel":
            self.db.execute("DELETE FROM pending_drafts WHERE session_id = ?", (session_id,))
            return {
                "guardrail_state": "CANCELLED",
                "message": f"Cancelled {draft['amount_display']} entry for {draft['customer_name']}. Ledger unchanged.",
                "draft": None,
            }

        if decision == "disambiguate":
            if chosen_customer_id is None:
                return {
                    "guardrail_state": "BLOCKED_AMBIGUOUS_CUSTOMER",
                    "message": "Please choose which customer to update.",
                    "draft": draft,
                }
            cust = self.get_customer_by_id(int(chosen_customer_id))
            if not cust:
                return {
                    "guardrail_state": "BLOCKED_AMBIGUOUS_CUSTOMER",
                    "message": "Selected customer was not found.",
                    "draft": draft,
                }
            bal = self.get_customer_balance_paise(cust["id"])
            self.db.execute(
                """
                UPDATE pending_drafts
                SET customer_id = ?, customer_name = ?, candidate_ids_json = '[]', reason = 'READBACK_CONFIRM'
                WHERE session_id = ?
                """,
                (cust["id"], cust["name"], session_id),
            )
            label = "udhaar (credit)" if draft["kind"] == "udhaar" else "jama (payment)"
            note_part = f" for {draft['note']}" if draft["note"] else ""
            return {
                "guardrail_state": "PENDING_CONFIRM",
                "message": f"Selected {cust['name']} ({format_rupees(bal)}). Confirm {draft['amount_display']} {label}{note_part}?",
                "draft": self.get_pending_draft(session_id),
            }

        if decision == "confirm":
            if draft["reason"] == "AMBIGUOUS_CUSTOMER" and not draft["customer_id"]:
                return {
                    "guardrail_state": "BLOCKED_AMBIGUOUS_CUSTOMER",
                    "message": "Blocked: pick the exact customer before confirming.",
                    "draft": draft,
                }
            amount_paise = draft["amount_paise"]
            if corrected_amount is not None:
                if corrected_amount <= 0 or corrected_amount > MAX_AMOUNT_RUPEES:
                    return {
                        "guardrail_state": "BLOCKED_INVALID_AMOUNT",
                        "message": f"Blocked: please enter a valid amount between ₹1 and ₹{int(MAX_AMOUNT_RUPEES):,}.",
                        "draft": draft,
                    }
                amount_paise = int(round(corrected_amount * 100))

            cid = draft["customer_id"]
            if not cid:
                cust = self.add_customer(draft["customer_name"] or "Customer")
                cid = int(cust["id"])
            else:
                cust = self.get_customer_by_id(int(cid)) or {"id": cid, "name": draft["customer_name"], "phone": ""}

            now = utc_now_iso()
            self.db.execute(
                "INSERT INTO entries (customer_id, kind, amount_paise, note, status, created_at) VALUES (?, ?, ?, ?, 'COMMITTED', ?)",
                (cid, draft["kind"], amount_paise, draft["note"], now),
            )
            self.db.execute("DELETE FROM pending_drafts WHERE session_id = ?", (session_id,))
            new_bal = self.get_customer_balance_paise(int(cid))
            label = "udhaar" if draft["kind"] == "udhaar" else "payment"
            action_line = (
                f"Recorded {format_rupees(amount_paise)} {label}"
                + (f" ({draft['note']})" if draft["note"] else "")
                + "."
            )
            wa_url = build_whatsapp_link(
                cust["name"],
                cust.get("phone", ""),
                new_bal,
                last_action=action_line,
            )
            return {
                "guardrail_state": "COMMITTED",
                "message": f"Saved {format_rupees(amount_paise)} {label} for {cust['name']}. New balance: {format_rupees(new_bal)}.",
                "draft": None,
                "whatsapp_url": wa_url,
                "customer": cust["name"],
                "new_balance_display": format_rupees(new_bal),
            }

        raise ValueError(f"Unknown draft decision: {decision}")

    def undo_last_entry(self) -> dict[str, Any]:
        rows = self.db.query(
            """
            SELECT e.id, e.customer_id, c.name AS customer_name, e.kind, e.amount_paise
            FROM entries e
            JOIN customers c ON c.id = e.customer_id
            WHERE e.status = 'COMMITTED'
            ORDER BY e.id DESC
            LIMIT 1
            """
        )
        if not rows:
            return {"reversed": False, "message": "No committed entries left to undo."}
        last = rows[0]
        self.db.execute("UPDATE entries SET status = 'REVERSED' WHERE id = ?", (last["id"],))
        new_bal = self.get_customer_balance_paise(last["customer_id"])
        return {
            "reversed": True,
            "entry_id": last["id"],
            "message": f"Reversed last entry ({format_rupees(last['amount_paise'])} {last['kind']} for {last['customer_name']}). Balance is now {format_rupees(new_bal)}.",
        }

    def log_trace(
        self,
        session_id: str,
        mode: str,
        raw_transcript: str,
        language: str,
        keyterms_count: int,
        intent: dict[str, Any],
        guardrail_state: str,
        stt_ms: int = 0,
        llm_ms: int = 0,
        tts_ms: int = 0,
        error: str = "",
    ) -> dict[str, Any]:
        redacted = redact_pii(raw_transcript)
        now = utc_now_iso()
        # Only store the redacted transcript in persistent trace storage (DPDP PII-safe).
        self.db.execute(
            """
            INSERT INTO traces (
                session_id, mode, raw_transcript, redacted_transcript, language,
                keyterms_count, intent_json, guardrail_state, stt_ms, llm_ms, tts_ms, error, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                session_id,
                mode,
                redacted,
                redacted,
                language,
                int(keyterms_count),
                json.dumps(intent, ensure_ascii=False),
                guardrail_state,
                int(stt_ms),
                int(llm_ms),
                int(tts_ms),
                redact_pii(error)[:300],
                now,
            ),
        )
        return {
            "session_id": session_id,
            "mode": mode,
            "redacted_transcript": redacted,
            "language": language,
            "keyterms_count": keyterms_count,
            "intent": intent,
            "guardrail_state": guardrail_state,
            "stt_ms": stt_ms,
            "llm_ms": llm_ms,
            "tts_ms": tts_ms,
            "error": redact_pii(error),
            "created_at": now,
        }

    def count_live_turns_today(self) -> int:
        today_prefix = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        rows = self.db.query(
            "SELECT COUNT(*) AS cnt FROM traces WHERE mode = 'audio' AND created_at LIKE ?",
            (f"{today_prefix}%",),
        )
        return int(rows[0]["cnt"]) if rows else 0

    def get_snapshot(self, session_id: str = "default") -> dict[str, Any]:
        customers_raw = self.db.query("SELECT id, name, phone FROM customers ORDER BY name ASC")
        customers = []
        total_receivable_paise = 0
        for c in customers_raw:
            bal = self.get_customer_balance_paise(c["id"])
            if bal > 0:
                total_receivable_paise += bal
            last_rows = self.db.query(
                "SELECT kind, amount_paise, note, status, created_at FROM entries WHERE customer_id = ? ORDER BY id DESC LIMIT 1",
                (c["id"],),
            )
            last_entry = None
            if last_rows:
                lr = last_rows[0]
                last_entry = {
                    "kind": lr["kind"],
                    "amount_display": format_rupees(lr["amount_paise"]),
                    "note": lr["note"] or "",
                    "status": lr["status"],
                    "created_at": lr["created_at"],
                }
            customers.append(
                {
                    "id": c["id"],
                    "name": c["name"],
                    "phone_masked": (c["phone"][-4:].rjust(len(c["phone"]), "*") if c["phone"] else ""),
                    "balance_paise": bal,
                    "balance_display": format_rupees(bal),
                    "last_entry": last_entry,
                    "whatsapp_url": build_whatsapp_link(c["name"], c["phone"] or "", bal),
                }
            )

        today_prefix = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        col_rows = self.db.query(
            "SELECT COALESCE(SUM(amount_paise), 0) AS total FROM entries WHERE kind='jama' AND status='COMMITTED' AND created_at LIKE ?",
            (f"{today_prefix}%",),
        )
        collected_today_paise = int(col_rows[0]["total"]) if col_rows else 0

        blocked_rows = self.db.query(
            "SELECT COUNT(*) AS cnt FROM traces WHERE guardrail_state LIKE 'BLOCKED_%'"
        )
        blocked_count = int(blocked_rows[0]["cnt"]) if blocked_rows else 0

        trace_rows = self.db.query(
            "SELECT id, session_id, mode, redacted_transcript, language, keyterms_count, intent_json, guardrail_state, stt_ms, llm_ms, tts_ms, error, created_at FROM traces ORDER BY id DESC LIMIT 20"
        )
        traces = []
        for tr in trace_rows:
            traces.append(
                {
                    **{k: tr[k] for k in tr if k != "intent_json"},
                    "intent": json.loads(tr["intent_json"] or "{}"),
                }
            )

        return {
            "db_backend": self.backend_name,
            "summary": {
                "total_receivable_paise": total_receivable_paise,
                "total_receivable_display": format_rupees(total_receivable_paise),
                "collected_today_paise": collected_today_paise,
                "collected_today_display": format_rupees(collected_today_paise),
                "blocked_writes": blocked_count,
                "customer_count": len(customers),
            },
            "customers": customers,
            "pending_draft": self.get_pending_draft(session_id),
            "traces": traces,
        }

    def export_traces_jsonl(self) -> str:
        rows = self.db.query(
            "SELECT id, session_id, mode, redacted_transcript, language, keyterms_count, intent_json, guardrail_state, stt_ms, llm_ms, tts_ms, error, created_at FROM traces ORDER BY id ASC"
        )
        lines = []
        for r in rows:
            item = {
                "id": r["id"],
                "session_id": r["session_id"],
                "mode": r["mode"],
                "transcript": r["redacted_transcript"],
                "language": r["language"],
                "keyterms_count": r["keyterms_count"],
                "intent": json.loads(r["intent_json"] or "{}"),
                "guardrail_state": r["guardrail_state"],
                "stt_ms": r["stt_ms"],
                "llm_ms": r["llm_ms"],
                "tts_ms": r["tts_ms"],
                "error": r["error"],
                "created_at": r["created_at"],
            }
            lines.append(json.dumps(item, ensure_ascii=False))
        return "\n".join(lines) + ("\n" if lines else "")

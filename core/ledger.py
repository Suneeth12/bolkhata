from __future__ import annotations

import difflib
import json
import os
import re
from datetime import datetime, timezone
from typing import Any
from urllib.parse import quote

from core.db import SCHEMA_STATEMENTS, Database

PHONE_RE = re.compile(r"(?<!\d)(?:\+91[\s-]?)?[6-9]\d{9}(?!\d)")
AADHAAR_RE = re.compile(r"(?<!\d)\d{4}[\s-]?\d{4}[\s-]?\d{4}(?!\d)")
PAN_RE = re.compile(r"\b[A-Z]{5}\d{4}[A-Z]\b")
EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")

MAX_AMOUNT_RUPEES = 100_000.0

SEED_CUSTOMERS = [
    ("Ramesh", "9999999999", 450, "2kg rice, dal"),
    ("Ramesh Babu", "8888888888", 1200, "cooking oil tin, atta"),
    ("Sunita Devi", "7777777777", 750, "milk & groceries"),
    ("Lakshmi Narayana", "6666666666", 320, "sugar, tea powder"),
    ("Venkatesh", "9999988888", 0, ""),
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
    shop = (shop_name if shop_name is not None else os.getenv("SHOP_NAME", "Kirana Shop")).strip() or "Kirana Shop"
    at_shop = f" at {shop}" if shop else ""
    raw_upi = upi_id if upi_id is not None else os.getenv("SHOP_UPI_ID", "")
    upi = "" if raw_upi.strip().lower() in ("", "shop@upi", "your@upi") else raw_upi.strip()
    bal_str = format_rupees(balance_paise)
    lines = [f"Namaste {customer_name},"]
    if last_action:
        lines.append(last_action)
    if balance_paise > 0:
        lines.append(f"Your pending balance{at_shop} is {bal_str}.")
        if upi:
            lines.append(f"UPI: {upi}")
    elif balance_paise == 0:
        lines.append(f"Your balance{at_shop} is settled (₹0). Thank you!")
    else:
        lines.append(f"Advance credit{at_shop}: {format_rupees(abs(balance_paise))}.")
    msg = quote("\n".join(lines), safe="")
    digits = re.sub(r"\D", "", phone or "")
    if len(digits) == 10:
        return f"https://wa.me/91{digits}?text={msg}"
    if len(digits) == 12 and digits.startswith("91"):
        return f"https://wa.me/{digits}?text={msg}"
    return f"https://wa.me/?text={msg}"


class Ledger:
    def __init__(self, db_path: str | None = None) -> None:
        self.db = Database(db_path=db_path)
        self.init_schema()
        self.seed_if_empty()

    @property
    def backend_name(self) -> str:
        return self.db.backend_name

    def init_schema(self) -> None:
        self.db.execute_batch([(stmt, ()) for stmt in SCHEMA_STATEMENTS])

    def _seed_statements(self, now: str) -> list[tuple[str, tuple[Any, ...]]]:
        stmts: list[tuple[str, tuple[Any, ...]]] = []
        for name, phone, opening_rupees, note in SEED_CUSTOMERS:
            stmts.append(
                (
                    "INSERT INTO customers (name, phone, created_at) VALUES (?, ?, ?)",
                    (name, phone, now),
                )
            )
            if opening_rupees > 0:
                stmts.append(
                    (
                        "INSERT INTO entries (customer_id, kind, amount_paise, note, status, created_at) "
                        "SELECT id, 'udhaar', ?, ?, 'COMMITTED', ? FROM customers WHERE name = ?",
                        (int(opening_rupees * 100), note, now, name),
                    )
                )
        return stmts

    def seed_if_empty(self) -> None:
        rows = self.db.query("SELECT COUNT(*) AS cnt FROM customers")
        if rows and rows[0]["cnt"] > 0:
            return
        self.db.execute_batch(self._seed_statements(utc_now_iso()))

    def reset_demo(self) -> None:
        stmts: list[tuple[str, tuple[Any, ...]]] = [
            ("DELETE FROM pending_drafts", ()),
            ("DELETE FROM entries", ()),
            ("DELETE FROM customers", ()),
            ("DELETE FROM traces", ()),
            *self._seed_statements(utc_now_iso()),
        ]
        self.db.execute_batch(stmts)

    def list_customer_names(self) -> list[str]:
        rows = self.db.query("SELECT name FROM customers ORDER BY name ASC")
        return [r["name"] for r in rows]

    def add_customer(self, name: str, phone: str = "") -> dict[str, Any]:
        clean = re.sub(r"\s+", " ", name.strip())
        if not clean:
            raise ValueError("Customer name is required.")
        raw_digits = re.sub(r"\D", "", phone or "")
        if not raw_digits:
            clean_phone = ""
        elif len(raw_digits) == 10:
            clean_phone = raw_digits
        elif len(raw_digits) == 11 and raw_digits.startswith("0"):
            clean_phone = raw_digits[1:]
        elif len(raw_digits) == 12 and raw_digits.startswith("91"):
            clean_phone = raw_digits[2:]
        else:
            raise ValueError("Enter a valid 10-digit mobile number (or leave blank).")
        existing = self.db.query(
            "SELECT id, name, phone FROM customers WHERE LOWER(name) = LOWER(?)",
            (clean,),
        )
        if existing:
            row = existing[0]
            if clean_phone and clean_phone != (row.get("phone") or ""):
                self.db.execute("UPDATE customers SET phone = ? WHERE id = ?", (clean_phone, row["id"]))
                return {**row, "phone": clean_phone, "updated": True}
            return row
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
        customers = self.db.query(
            """
            SELECT c.id, c.name, c.phone,
                   COALESCE(SUM(CASE WHEN e.status='COMMITTED' AND e.kind='udhaar' THEN e.amount_paise
                                     WHEN e.status='COMMITTED' AND e.kind='jama' THEN -e.amount_paise
                                     ELSE 0 END), 0) AS balance_paise
            FROM customers c
            LEFT JOIN entries e ON e.customer_id = c.id
            GROUP BY c.id, c.name, c.phone
            ORDER BY c.name ASC
            """
        )
        enriched = [
            {**c, "balance_paise": int(c["balance_paise"]), "balance_display": format_rupees(int(c["balance_paise"]))}
            for c in customers
        ]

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

        # Fallback: fuzzy edit similarity >= 0.82 catches STT typos (e.g. Sunitha -> Sunita)
        # without hijacking genuinely new similar names (e.g. Rameshwar vs Ramesh).
        scored = []
        for c in enriched:
            nl = c["name"].lower()
            ratio = max(
                difflib.SequenceMatcher(None, q, nl).ratio(),
                max((difflib.SequenceMatcher(None, q, t).ratio() for t in nl.split()), default=0.0),
            )
            if ratio >= 0.82:
                scored.append((ratio, c))
        scored.sort(key=lambda item: item[0], reverse=True)
        return [c for _, c in scored]

    def _format_draft_row(
        self, row: dict[str, Any], customers_by_id: dict[int, dict[str, Any]] | None = None
    ) -> dict[str, Any]:
        candidate_ids = json.loads(row.get("candidate_ids_json") or "[]")
        candidates = []
        for cid in candidate_ids:
            cid_int = int(cid)
            if customers_by_id is not None and cid_int in customers_by_id:
                c = customers_by_id[cid_int]
                candidates.append(
                    {
                        "id": c["id"],
                        "name": c["name"],
                        "phone": c.get("phone", ""),
                        "balance_paise": c["balance_paise"],
                        "balance_display": c["balance_display"],
                    }
                )
            else:
                cust = self.get_customer_by_id(cid_int)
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

    def get_pending_draft(self, session_id: str, include_candidates: bool = True) -> dict[str, Any] | None:
        rows = self.db.query("SELECT * FROM pending_drafts WHERE session_id = ?", (session_id,))
        if not rows:
            return None
        if not include_candidates:
            return self._format_draft_row(rows[0], customers_by_id={})
        return self._format_draft_row(rows[0])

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
        draft = self.get_pending_draft(session_id, include_candidates=False)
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
                    "draft": self.get_pending_draft(session_id),
                }
            cust_rows, bal_rows = self.db.query_batch(
                [
                    ("SELECT id, name, phone FROM customers WHERE id = ?", (int(chosen_customer_id),)),
                    (
                        "SELECT COALESCE(SUM(CASE WHEN kind='udhaar' THEN amount_paise ELSE -amount_paise END), 0) AS bal "
                        "FROM entries WHERE customer_id = ? AND status = 'COMMITTED'",
                        (int(chosen_customer_id),),
                    ),
                ]
            )
            if not cust_rows:
                return {
                    "guardrail_state": "BLOCKED_AMBIGUOUS_CUSTOMER",
                    "message": "Selected customer was not found.",
                    "draft": self.get_pending_draft(session_id),
                }
            cust = cust_rows[0]
            bal = int(bal_rows[0]["bal"]) if bal_rows else 0
            self.db.execute(
                """
                UPDATE pending_drafts
                SET customer_id = ?, customer_name = ?, candidate_ids_json = '[]', reason = 'READBACK_CONFIRM'
                WHERE session_id = ?
                """,
                (cust["id"], cust["name"], session_id),
            )
            updated_draft = {
                **draft,
                "customer_id": cust["id"],
                "customer_name": cust["name"],
                "candidates": [],
                "reason": "READBACK_CONFIRM",
            }
            label = "udhaar (credit)" if draft["kind"] == "udhaar" else "jama (payment)"
            note_part = f" for {draft['note']}" if draft["note"] else ""
            return {
                "guardrail_state": "PENDING_CONFIRM",
                "message": f"Selected {cust['name']} ({format_rupees(bal)}). Confirm {draft['amount_display']} {label}{note_part}?",
                "draft": updated_draft,
            }

        if decision == "update_amount":
            if corrected_amount is None or corrected_amount <= 0 or corrected_amount > MAX_AMOUNT_RUPEES:
                return {
                    "guardrail_state": "BLOCKED_INVALID_AMOUNT",
                    "message": f"Blocked: please say a valid amount between ₹1 and ₹{int(MAX_AMOUNT_RUPEES):,}.",
                    "draft": draft,
                }
            new_paise = int(round(corrected_amount * 100))
            self.db.execute(
                "UPDATE pending_drafts SET amount_paise = ? WHERE session_id = ?",
                (new_paise, session_id),
            )
            updated = {
                **draft,
                "amount_paise": new_paise,
                "amount_rupees": round(new_paise / 100.0, 2),
                "amount_display": format_rupees(new_paise),
            }
            label = "udhaar (credit)" if draft["kind"] == "udhaar" else "jama (payment)"
            return {
                "guardrail_state": "PENDING_CONFIRM",
                "message": f"Updated amount to {format_rupees(new_paise)} {label} for {draft['customer_name']}. Say confirm or cancel.",
                "draft": updated,
            }

        if decision == "confirm":
            if draft["reason"] == "AMBIGUOUS_CUSTOMER" and not draft["customer_id"]:
                return {
                    "guardrail_state": "BLOCKED_AMBIGUOUS_CUSTOMER",
                    "message": "Blocked: pick the exact customer before confirming.",
                    "draft": self.get_pending_draft(session_id),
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
            # Batch commit + draft cleanup + balance read into one pipeline round-trip.
            _, _, bal_rows = self.db.query_batch(
                [
                    (
                        "INSERT INTO entries (customer_id, kind, amount_paise, note, status, created_at) VALUES (?, ?, ?, ?, 'COMMITTED', ?)",
                        (cid, draft["kind"], amount_paise, draft["note"], now),
                    ),
                    ("DELETE FROM pending_drafts WHERE session_id = ?", (session_id,)),
                    (
                        "SELECT COALESCE(SUM(CASE WHEN kind='udhaar' THEN amount_paise ELSE -amount_paise END), 0) AS bal "
                        "FROM entries WHERE customer_id = ? AND status = 'COMMITTED'",
                        (int(cid),),
                    ),
                ]
            )
            new_bal = int(bal_rows[0]["bal"]) if bal_rows else 0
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
        today_prefix = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        # Batch all 5 snapshot reads into one Turso HTTP pipeline request.
        customers_raw, recent_rows, stats_rows, trace_rows, draft_rows = self.db.query_batch(
            [
                (
                    """
                    SELECT c.id, c.name, c.phone,
                           COALESCE(SUM(CASE WHEN e.status='COMMITTED' AND e.kind='udhaar' THEN e.amount_paise
                                             WHEN e.status='COMMITTED' AND e.kind='jama' THEN -e.amount_paise
                                             ELSE 0 END), 0) AS balance_paise
                    FROM customers c
                    LEFT JOIN entries e ON e.customer_id = c.id
                    GROUP BY c.id, c.name, c.phone
                    ORDER BY c.name ASC
                    """,
                    (),
                ),
                (
                    """
                    SELECT e.id, e.customer_id, c.name AS customer_name, e.kind, e.amount_paise, e.note, e.status, e.created_at
                    FROM entries e
                    JOIN customers c ON c.id = e.customer_id
                    ORDER BY e.id DESC
                    LIMIT 25
                    """,
                    (),
                ),
                (
                    """
                    SELECT
                        (SELECT COALESCE(SUM(amount_paise), 0) FROM entries WHERE kind='jama' AND status='COMMITTED' AND created_at LIKE ?) AS collected_today,
                        (SELECT COUNT(*) FROM traces WHERE guardrail_state LIKE 'BLOCKED_%') AS blocked_count
                    """,
                    (f"{today_prefix}%",),
                ),
                (
                    "SELECT id, session_id, mode, redacted_transcript, language, keyterms_count, intent_json, guardrail_state, stt_ms, llm_ms, tts_ms, error, created_at FROM traces ORDER BY id DESC LIMIT 20",
                    (),
                ),
                (
                    "SELECT * FROM pending_drafts WHERE session_id = ?",
                    (session_id,),
                ),
            ]
        )

        last_by_customer: dict[int, dict[str, Any]] = {}
        recent_entries = []
        for lr in recent_rows:
            entry_view = {
                "id": lr["id"],
                "customer_id": lr["customer_id"],
                "customer_name": lr["customer_name"],
                "kind": lr["kind"],
                "amount_paise": int(lr["amount_paise"]),
                "amount_display": format_rupees(int(lr["amount_paise"])),
                "note": lr["note"] or "",
                "status": lr["status"],
                "created_at": lr["created_at"],
            }
            recent_entries.append(entry_view)
            if lr["customer_id"] not in last_by_customer:
                last_by_customer[lr["customer_id"]] = entry_view

        customers = []
        customers_by_id: dict[int, dict[str, Any]] = {}
        total_receivable_paise = 0
        for c in customers_raw:
            bal = int(c["balance_paise"])
            if bal > 0:
                total_receivable_paise += bal
            item = {
                "id": c["id"],
                "name": c["name"],
                "phone_masked": (c["phone"][-4:].rjust(len(c["phone"]), "*") if c["phone"] else ""),
                "balance_paise": bal,
                "balance_display": format_rupees(bal),
                "last_entry": last_by_customer.get(c["id"]),
                "whatsapp_url": build_whatsapp_link(c["name"], c["phone"] or "", bal),
            }
            customers.append(item)
            customers_by_id[int(c["id"])] = {**item, "phone": c["phone"] or ""}

        collected_today_paise = int(stats_rows[0]["collected_today"]) if stats_rows else 0
        blocked_count = int(stats_rows[0]["blocked_count"]) if stats_rows else 0

        traces = [
            {
                **{k: tr[k] for k in tr if k != "intent_json"},
                "intent": json.loads(tr["intent_json"] or "{}"),
            }
            for tr in trace_rows
        ]
        pending_draft = self._format_draft_row(draft_rows[0], customers_by_id) if draft_rows else None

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
            "recent_entries": recent_entries,
            "pending_draft": pending_draft,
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

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from core.ledger import Ledger, redact_pii
from core.voice import GEMINI_MODEL, format_localized_reply, parse_intent_fallback


def _temp_ledger(tmp_path: Path) -> Ledger:
    return Ledger(db_path=str(tmp_path / "test_bolkhata.db"))


def test_seeded_balances_and_totals(tmp_path: Path) -> None:
    ledger = _temp_ledger(tmp_path)
    snap = ledger.get_snapshot()
    assert snap["summary"]["customer_count"] == 5
    # 450 + 1200 + 750 + 320 = 2720
    assert snap["summary"]["total_receivable_paise"] == 272000
    assert snap["summary"]["total_receivable_display"] == "₹2,720"


def test_ambiguous_customer_blocks_write_and_lists_both(tmp_path: Path) -> None:
    ledger = _temp_ledger(tmp_path)
    res = ledger.propose_entry("s1", "Ramesh", "udhaar", 240, "sugar")
    assert res["guardrail_state"] == "BLOCKED_AMBIGUOUS_CUSTOMER"
    names = [c["name"] for c in res["draft"]["candidates"]]
    assert names == ["Ramesh", "Ramesh Babu"]

    # Trying to confirm directly before disambiguation must still stay blocked.
    blocked = ledger.resolve_draft("s1", "confirm")
    assert blocked["guardrail_state"] == "BLOCKED_AMBIGUOUS_CUSTOMER"
    # Balances remain unchanged.
    snap = ledger.get_snapshot("s1")
    assert snap["summary"]["total_receivable_paise"] == 272000


def test_disambiguate_confirm_commits_and_builds_wa_link(tmp_path: Path) -> None:
    ledger = _temp_ledger(tmp_path)
    res = ledger.propose_entry("s1", "Ramesh", "udhaar", 240, "2kg sugar")
    ramesh_id = next(c["id"] for c in res["draft"]["candidates"] if c["name"] == "Ramesh")

    step2 = ledger.resolve_draft("s1", "disambiguate", chosen_customer_id=ramesh_id)
    assert step2["guardrail_state"] == "PENDING_CONFIRM"
    assert ledger.get_customer_balance_paise(ramesh_id) == 45000

    step3 = ledger.resolve_draft("s1", "confirm")
    assert step3["guardrail_state"] == "COMMITTED"
    assert ledger.get_customer_balance_paise(ramesh_id) == 69000
    assert step3["whatsapp_url"].startswith("https://wa.me/919999999999?text=")


def test_cancel_leaves_balances_untouched(tmp_path: Path) -> None:
    ledger = _temp_ledger(tmp_path)
    ledger.propose_entry("s1", "Sunita Devi", "jama", 500, "cash")
    cancelled = ledger.resolve_draft("s1", "cancel")
    assert cancelled["guardrail_state"] == "CANCELLED"
    assert ledger.get_pending_draft("s1") is None
    assert ledger.get_snapshot("s1")["summary"]["total_receivable_paise"] == 272000


@pytest.mark.parametrize("bad_amount", [0, -50, 150000, None])
def test_invalid_amounts_are_blocked(tmp_path: Path, bad_amount: float | None) -> None:
    ledger = _temp_ledger(tmp_path)
    res = ledger.propose_entry("s1", "Venkatesh", "udhaar", bad_amount, "test")
    assert res["guardrail_state"] == "BLOCKED_INVALID_AMOUNT"
    assert ledger.get_pending_draft("s1") is None


def test_undo_reverses_without_deleting_audit_row(tmp_path: Path) -> None:
    ledger = _temp_ledger(tmp_path)
    ledger.propose_entry("s1", "Venkatesh", "udhaar", 300, "dal")
    ledger.resolve_draft("s1", "confirm")
    venk = ledger.find_customer_matches("Venkatesh")[0]
    assert ledger.get_customer_balance_paise(venk["id"]) == 30000

    undone = ledger.undo_last_entry()
    assert undone["reversed"] is True
    assert ledger.get_customer_balance_paise(venk["id"]) == 0

    rows = ledger.db.query("SELECT status FROM entries WHERE id = ?", (undone["entry_id"],))
    assert rows == [{"status": "REVERSED"}]


def test_dpdp_pii_redaction_in_traces_and_jsonl(tmp_path: Path) -> None:
    raw = "Call 9876543210, Aadhaar 1234 5678 9012, PAN ABCDE1234F, email test@example.com"
    masked = redact_pii(raw)
    assert "9876543210" not in masked and "[PHONE_REDACTED]" in masked
    assert "1234 5678 9012" not in masked and "[AADHAAR_REDACTED]" in masked
    assert "ABCDE1234F" not in masked and "[PAN_REDACTED]" in masked
    assert "test@example.com" not in masked and "[EMAIL_REDACTED]" in masked

    ledger = _temp_ledger(tmp_path)
    ledger.log_trace("s1", "text", raw, "en-IN", 5, {"action": "clarify"}, "CLARIFY")
    jsonl = ledger.export_traces_jsonl().strip()
    record = json.loads(jsonl)
    assert "9876543210" not in record["transcript"]
    assert "[PHONE_REDACTED]" in record["transcript"]


def test_fallback_parser_ignores_phone_as_amount() -> None:
    intent = parse_intent_fallback("Ramesh 9876543210 took 100", ["Ramesh", "Ramesh Babu"])
    assert intent.action == "add_credit"
    assert intent.amount_rupees == 100.0
    assert intent.customer_name == "Ramesh"


def test_frontier_model_and_multilingual_replies() -> None:
    assert GEMINI_MODEL == "gemini-4-helium"
    draft = {"customer_name": "Sunita Devi", "kind": "jama", "amount_display": "₹500"}
    te = format_localized_reply("PENDING_CONFIRM", "te-IN", "Confirm ₹500?", draft=draft)
    hi = format_localized_reply("PENDING_CONFIRM", "hi-IN", "Confirm ₹500?", draft=draft)
    assert "Sunita Devi" in te and "₹500" in te and "జమ" in te
    assert "Sunita Devi" in hi and "₹500" in hi and "जमा" in hi
    assert format_localized_reply("COMMITTED", "en-IN", "Saved.") == "Saved."


def test_api_end_to_end(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    os.environ["BOLKHATA_DB_PATH"] = str(tmp_path / "api_test.db")
    import importlib
    import api.index as api_mod

    importlib.reload(api_mod)
    client = TestClient(api_mod.app)

    h = client.get("/api/health")
    assert h.status_code == 200 and h.json()["ok"] is True

    # 1. Ambiguous name -> blocked
    t1 = client.post(
        "/api/turn/text",
        json={"text": "Ramesh took 2 kg sugar, put 240 on credit", "mode": "replay", "session_id": "t"},
    )
    assert t1.status_code == 200
    assert t1.json()["guardrail_state"] == "BLOCKED_AMBIGUOUS_CUSTOMER"
    cands = t1.json()["state"]["pending_draft"]["candidates"]
    ramesh_id = next(c["id"] for c in cands if c["name"] == "Ramesh")

    # 2. Disambiguate -> pending confirm
    d1 = client.post(
        "/api/draft/resolve",
        json={"session_id": "t", "decision": "disambiguate", "chosen_customer_id": ramesh_id},
    )
    assert d1.status_code == 200 and d1.json()["guardrail_state"] == "PENDING_CONFIRM"

    # 3. Spoken amount correction -> updated draft -> confirm -> committed
    upd = client.post(
        "/api/turn/text",
        json={"text": "no, make it 260", "mode": "replay", "session_id": "t"},
    )
    assert upd.status_code == 200 and upd.json()["guardrail_state"] == "PENDING_CONFIRM"
    assert upd.json()["state"]["pending_draft"]["amount_rupees"] == 260.0

    d2 = client.post("/api/draft/resolve", json={"session_id": "t", "decision": "confirm"})
    assert d2.status_code == 200
    assert d2.json()["guardrail_state"] == "COMMITTED"
    assert "wa.me" in d2.json()["whatsapp_url"]
    assert len(d2.json()["state"]["recent_entries"]) >= 5

    # 4. Undo -> reverted
    u = client.post("/api/undo", json={"session_id": "t"})
    assert u.status_code == 200 and u.json()["reversed"] is True

    # 5. PII masked in JSONL export
    client.post(
        "/api/turn/text",
        json={"text": "Ramesh 9876543210 took 100", "mode": "replay", "session_id": "t2"},
    )
    export = client.get("/api/traces.jsonl")
    assert export.status_code == 200
    assert "9876543210" not in export.text
    assert "[PHONE_REDACTED]" in export.text

    # 6. Reset demo restores exact seeded total
    r = client.post("/api/reset")
    assert r.status_code == 200
    assert r.json()["state"]["summary"]["total_receivable_display"] == "₹2,720"


def test_whatsapp_link_works_with_and_without_shop_name(monkeypatch):
    from urllib.parse import unquote
    from core.ledger import build_whatsapp_link

    monkeypatch.delenv("SHOP_NAME", raising=False)
    neutral = unquote(build_whatsapp_link("Ramesh", "9876543210", 45000))
    assert "Your pending balance is ₹450." in neutral
    assert " at " not in neutral

    monkeypatch.setenv("SHOP_NAME", "Rao Kirana")
    named = unquote(build_whatsapp_link("Ramesh", "9999999999", 45000))
    assert "Your pending balance at Rao Kirana is ₹450." in named


def test_add_and_update_customer_phone_flows_to_whatsapp(tmp_path) -> None:
    ledger = Ledger(db_path=str(tmp_path / "cust.db"))
    # Create customer without phone -> generic wa.me/?text= link
    ledger.add_customer("Kiran", "")
    snap1 = ledger.get_snapshot()
    kiran1 = next(c for c in snap1["customers"] if c["name"] == "Kiran")
    assert kiran1["whatsapp_url"].startswith("https://wa.me/?text=")

    # Update existing customer phone (+91 format) -> dynamic wa.me/91<phone> link from DB
    updated = ledger.add_customer("Kiran", "+91 77777 66666")
    assert updated["phone"] == "7777766666"
    assert updated.get("updated") is True
    snap2 = ledger.get_snapshot()
    kiran2 = next(c for c in snap2["customers"] if c["name"] == "Kiran")
    assert kiran2["whatsapp_url"].startswith("https://wa.me/917777766666?text=")

    # Reject malformed short phone numbers cleanly
    with pytest.raises(ValueError):
        ledger.add_customer("Kiran", "12345")


def test_spoken_exact_disambiguation_and_mid_draft_name_change(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("BOLKHATA_DB_PATH", str(tmp_path / "voice_flow.db"))
    monkeypatch.delenv("SARVAM_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    import api.index as idx

    idx.ledger = Ledger(db_path=str(tmp_path / "voice_flow.db"))
    client = TestClient(idx.app)

    # 1. Ambiguous "Ramesh" -> blocked with [Ramesh, Ramesh Babu]
    t1 = client.post("/api/turn/text", json={"text": "Ramesh took 550", "mode": "replay", "session_id": "v1"})
    assert t1.status_code == 200
    assert t1.json()["guardrail_state"] == "BLOCKED_AMBIGUOUS_CUSTOMER"

    # 2. Saying exact "Ramesh." must pick Ramesh (not loop forever!)
    t2 = client.post("/api/turn/text", json={"text": "Ramesh.", "mode": "replay", "session_id": "v1"})
    assert t2.status_code == 200
    assert t2.json()["guardrail_state"] == "PENDING_CONFIRM"
    assert t2.json()["state"]["pending_draft"]["customer_name"] == "Ramesh"

    # 3. Changing name mid-draft to a similar NEW name ("Rameshwar") must NOT hijack Ramesh
    t3 = client.post(
        "/api/turn/text",
        json={"text": "no, change name to Rameshwar", "mode": "replay", "session_id": "v1"},
    )
    assert t3.status_code == 200
    assert t3.json()["guardrail_state"] == "PENDING_NEW_CUSTOMER"
    draft3 = t3.json()["state"]["pending_draft"]
    assert draft3["customer_name"] == "Rameshwar"
    assert draft3["reason"] == "NEW_CUSTOMER_CONFIRM"
    assert draft3["amount_rupees"] == 550.0

    # 4. Spoken "yes" confirms & creates Rameshwar with ₹550 without clicking Confirm button
    t4 = client.post("/api/turn/text", json={"text": "yes", "mode": "replay", "session_id": "v1"})
    assert t4.status_code == 200
    assert t4.json()["guardrail_state"] == "COMMITTED"
    rameshwar = next(c for c in t4.json()["state"]["customers"] if c["name"] == "Rameshwar")
    assert rameshwar["balance_display"] == "₹550"

    # 5. Spoken "done" with no pending draft ends the continuous voice session cleanly
    t5 = client.post("/api/turn/text", json={"text": "done", "mode": "replay", "session_id": "v1"})
    assert t5.status_code == 200
    assert t5.json()["guardrail_state"] == "SESSION_ENDED"


def test_end_session_voice_phrases(monkeypatch) -> None:
    monkeypatch.delenv("SARVAM_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    assert parse_intent_fallback("stop listening", ["Ramesh"], {"reason": "READBACK_CONFIRM"}).action == "end_session"
    assert parse_intent_fallback("bye", ["Ramesh"], None).action == "end_session"
    assert parse_intent_fallback("done", ["Ramesh"], None).action == "end_session"
    # "done" during an active draft should NOT abruptly kill the session as end_session.
    assert parse_intent_fallback("done", ["Ramesh"], {"reason": "READBACK_CONFIRM"}).action != "end_session"


def test_fast_path_intent_zero_llm_latency() -> None:
    from core.voice import _fast_path_intent

    assert _fast_path_intent("yes", {"reason": "READBACK_CONFIRM"}, "en-IN").action == "confirm"
    assert _fast_path_intent("haan", {"reason": "READBACK_CONFIRM"}, "auto").action == "confirm"
    assert _fast_path_intent("cancel", {"reason": "READBACK_CONFIRM"}, "en-IN").action == "cancel"
    amb = {"reason": "AMBIGUOUS_CUSTOMER", "candidates": [{"id": 1, "name": "Ramesh"}, {"id": 2, "name": "Ramesh Babu"}]}
    assert _fast_path_intent("Ramesh.", amb, "en-IN").customer_name == "Ramesh"
    assert _fast_path_intent("Ramesh Babu", amb, "en-IN").customer_name == "Ramesh Babu"
    assert _fast_path_intent("done", None, "en-IN").action == "end_session"
    assert _fast_path_intent("Ramesh took 240 for sugar", None, "en-IN") is None

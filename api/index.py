from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Literal

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from dotenv import load_dotenv
from fastapi import FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field

from core.ledger import Ledger
from core.voice import (
    GEMINI_FALLBACK_MODELS,
    GEMINI_MODEL,
    SARVAM_CHAT_MODEL,
    SARVAM_STT_MODEL,
    SARVAM_TTS_MODEL,
    TurnIntent,
    _detect_language,
    format_localized_reply,
    parse_intent,
    synthesize_speech,
    transcribe_audio,
)

load_dotenv()

MAX_AUDIO_BYTES = 4 * 1024 * 1024
DAILY_LIVE_TURN_CAP = int(os.getenv("DAILY_LIVE_TURN_CAP", "50"))
ALLOWED_ORIGINS = [o.strip() for o in os.getenv("ALLOWED_ORIGINS", "*").split(",") if o.strip()]
PUBLIC_DIR = ROOT_DIR / "public"

app = FastAPI(title="BolKhata", version="0.1.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def security_headers(request: Request, call_next):
    resp = await call_next(request)
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    resp.headers["Permissions-Policy"] = "microphone=(self), camera=(), geolocation=()"
    return resp


ledger = Ledger()


class TextTurnRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str = Field(..., min_length=1, max_length=500)
    language_hint: str = Field(default="auto", max_length=16)
    session_id: str = Field(default="default", max_length=64)
    silent: bool = True
    mode: Literal["text", "replay"] = "text"


class DraftResolveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    session_id: str = Field(default="default", max_length=64)
    decision: Literal["confirm", "cancel", "disambiguate", "update_amount"]
    chosen_customer_id: int | None = None
    corrected_amount: float | None = None
    silent: bool = True


class AddCustomerRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(..., min_length=1, max_length=60)
    phone: str = Field(default="", max_length=20)


class UndoRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    session_id: str = "default"


async def _execute_intent(
    session_id: str,
    mode: str,
    transcript: str,
    language: str,
    keyterms_count: int,
    intent: TurnIntent,
    provider: str,
    stt_ms: int,
    llm_ms: int,
    silent: bool,
) -> dict:
    pending = ledger.get_pending_draft(session_id)
    whatsapp_url = None
    result_draft = None
    committed_customer = ""
    committed_balance = ""

    if intent.action == "undo":
        res = ledger.undo_last_entry()
        state = "REVERSED" if res["reversed"] else "NO_ENTRY"
        reply = res["message"]
    elif intent.action == "confirm":
        res = ledger.resolve_draft(session_id, "confirm")
        state = res["guardrail_state"]
        reply = res["message"]
        whatsapp_url = res.get("whatsapp_url")
        committed_customer = res.get("customer", "")
        committed_balance = res.get("new_balance_display", "")
    elif intent.action == "cancel":
        res = ledger.resolve_draft(session_id, "cancel")
        state = res["guardrail_state"]
        reply = res["message"]
    elif intent.action == "update_amount" and pending:
        res = ledger.resolve_draft(session_id, "update_amount", corrected_amount=intent.amount_rupees)
        state = res["guardrail_state"]
        reply = res["message"]
        result_draft = res.get("draft")
    elif intent.action == "disambiguate" and pending:
        matches = ledger.find_customer_matches(intent.customer_name or "")
        chosen_id = matches[0]["id"] if len(matches) == 1 else None
        res = ledger.resolve_draft(session_id, "disambiguate", chosen_customer_id=chosen_id)
        state = res["guardrail_state"]
        reply = res["message"]
        result_draft = res.get("draft")
    elif intent.action == "check_balance":
        matches = ledger.find_customer_matches(intent.customer_name or "")
        if len(matches) == 1:
            m = matches[0]
            state = "READ_ONLY"
            reply = f"{m['name']} has a pending balance of {m['balance_display']}."
        elif len(matches) >= 2:
            state = "BLOCKED_AMBIGUOUS_CUSTOMER"
            opts = " or ".join(f"{m['name']} ({m['balance_display']})" for m in matches[:4])
            reply = f"Multiple matches found: {opts}. Which one?"
        else:
            snap = ledger.get_snapshot(session_id)
            state = "READ_ONLY"
            reply = f"Total pending across {snap['summary']['customer_count']} customers is {snap['summary']['total_receivable_display']}."
    elif intent.action in ("add_credit", "record_payment"):
        kind = "udhaar" if intent.action == "add_credit" else "jama"
        res = ledger.propose_entry(
            session_id=session_id,
            customer_query=intent.customer_name or "",
            kind=kind,
            amount_rupees=intent.amount_rupees,
            note=intent.items_note,
        )
        state = res["guardrail_state"]
        reply = res["message"]
        result_draft = res.get("draft")
    else:
        state = "CLARIFY"
        reply = "Try saying a name and amount, like 'Ramesh took 240 for sugar' or 'Sunita paid 500'."

    detected_lang = _detect_language(transcript, language)
    effective_lang = detected_lang if detected_lang in ("te-IN", "hi-IN") else intent.reply_language
    reply_text = format_localized_reply(
        guardrail_state=state,
        lang=effective_lang,
        english_msg=reply,
        draft=result_draft,
        customer=committed_customer,
        new_balance=committed_balance,
    )
    audio_b64 = None
    tts_ms = 0
    if not silent and os.getenv("SARVAM_API_KEY", "").strip():
        audio_b64, tts_ms = await synthesize_speech(reply_text, effective_lang)

    intent_dict = {**intent.model_dump(), "provider": provider}
    trace = ledger.log_trace(
        session_id=session_id,
        mode=mode,
        raw_transcript=transcript,
        language=language,
        keyterms_count=keyterms_count,
        intent=intent_dict,
        guardrail_state=state,
        stt_ms=stt_ms,
        llm_ms=llm_ms,
        tts_ms=tts_ms,
    )
    return {
        "transcript": trace["redacted_transcript"],
        "language": language,
        "reply_text": reply_text,
        "guardrail_state": state,
        "audio_base64": audio_b64,
        "whatsapp_url": whatsapp_url,
        "trace": trace,
        "state": ledger.get_snapshot(session_id),
    }


@app.get("/api/health")
def health() -> dict:
    has_sarvam = bool(os.getenv("SARVAM_API_KEY", "").strip())
    has_gemini = bool(os.getenv("GEMINI_API_KEY", "").strip())
    used = ledger.count_live_turns_today()
    return {
        "ok": True,
        "sarvam_configured": has_sarvam,
        "gemini_configured": has_gemini,
        "db_backend": ledger.backend_name,
        "shop_name": os.getenv("SHOP_NAME", "Sri Lakshmi Kirana"),
        "live_turns_today": used,
        "daily_live_turn_cap": DAILY_LIVE_TURN_CAP,
        "models": {
            "stt": SARVAM_STT_MODEL,
            "tts": SARVAM_TTS_MODEL,
            "llm_primary": GEMINI_MODEL if os.getenv("PRIMARY_LLM", "sarvam").lower() == "gemini" else SARVAM_CHAT_MODEL,
            "llm_fallback": ", ".join([GEMINI_MODEL, *GEMINI_FALLBACK_MODELS]),
        },
        "mode_label": (
            "Sarvam + Gemini Live"
            if (has_sarvam and has_gemini)
            else "Sarvam Live"
            if has_sarvam
            else "Gemini Text + Replay"
            if has_gemini
            else "Offline Replay Mode"
        ),
    }


@app.get("/api/state")
def get_state(session_id: str = Query(default="default", max_length=64)) -> dict:
    return ledger.get_snapshot(session_id=session_id)


@app.post("/api/turn/text")
async def turn_text(req: TextTurnRequest) -> dict:
    text = req.text.strip()
    if not text:
        raise HTTPException(status_code=400, detail="Text cannot be empty.")
    names = ledger.list_customer_names()
    pending = ledger.get_pending_draft(req.session_id)
    force_fallback = req.mode == "replay"
    intent, provider, llm_ms = await parse_intent(
        text=text,
        customer_names=names,
        pending_draft=pending,
        language_hint=req.language_hint,
        force_fallback=force_fallback,
    )
    return await _execute_intent(
        session_id=req.session_id,
        mode=req.mode,
        transcript=text,
        language=intent.reply_language if req.language_hint == "auto" else req.language_hint,
        keyterms_count=len(names),
        intent=intent,
        provider=provider,
        stt_ms=0,
        llm_ms=llm_ms,
        silent=req.silent,
    )


@app.post("/api/turn/audio")
async def turn_audio(
    audio: UploadFile = File(...),
    language_hint: str = Form(default="auto"),
    session_id: str = Form(default="default"),
    silent: bool = Form(default=False),
) -> dict:
    if not os.getenv("SARVAM_API_KEY", "").strip():
        raise HTTPException(
            status_code=503,
            detail="SARVAM_API_KEY is not set on this server. Add it in .env or use the Silent Replay / text controls.",
        )
    used = ledger.count_live_turns_today()
    if used >= DAILY_LIVE_TURN_CAP:
        raise HTTPException(
            status_code=429,
            detail=f"Daily live voice cap reached ({DAILY_LIVE_TURN_CAP} turns) to protect free credits. Use text or Silent Replay.",
        )
    raw = await audio.read()
    if not raw:
        raise HTTPException(status_code=400, detail="Empty audio upload.")
    if len(raw) > MAX_AUDIO_BYTES:
        raise HTTPException(status_code=413, detail="Audio exceeds 4 MB limit. Please record under 20 seconds.")

    names = ledger.list_customer_names()
    try:
        transcript, detected_lang, stt_ms = await transcribe_audio(
            audio_bytes=raw,
            filename=audio.filename or "audio.wav",
            language_hint=language_hint,
            keyterms=names,
        )
    except RuntimeError as exc:
        ledger.log_trace(
            session_id=session_id,
            mode="audio",
            raw_transcript="[AUDIO_ERROR]",
            language=language_hint,
            keyterms_count=len(names),
            intent={},
            guardrail_state="ERROR_STT",
            error=str(exc),
        )
        return JSONResponse(status_code=402 if "402" in str(exc) else 502, content={"detail": str(exc)})
    except Exception as exc:
        ledger.log_trace(
            session_id=session_id,
            mode="audio",
            raw_transcript="[AUDIO_ERROR]",
            language=language_hint,
            keyterms_count=len(names),
            intent={},
            guardrail_state="ERROR_STT",
            error=str(exc),
        )
        raise HTTPException(status_code=502, detail="Speech transcription temporarily unavailable. Please try again.") from exc

    if not transcript:
        raise HTTPException(status_code=422, detail="Could not hear any speech. Please try again closer to the mic.")

    pending = ledger.get_pending_draft(session_id)
    intent, provider, llm_ms = await parse_intent(
        text=transcript,
        customer_names=names,
        pending_draft=pending,
        language_hint=detected_lang,
    )
    return await _execute_intent(
        session_id=session_id,
        mode="audio",
        transcript=transcript,
        language=detected_lang,
        keyterms_count=len(names),
        intent=intent,
        provider=provider,
        stt_ms=stt_ms,
        llm_ms=llm_ms,
        silent=silent,
    )


@app.post("/api/draft/resolve")
async def resolve_draft(req: DraftResolveRequest) -> dict:
    res = ledger.resolve_draft(
        session_id=req.session_id,
        decision=req.decision,
        chosen_customer_id=req.chosen_customer_id,
        corrected_amount=req.corrected_amount,
    )
    audio_b64 = None
    tts_ms = 0
    if not req.silent and os.getenv("SARVAM_API_KEY", "").strip():
        audio_b64, tts_ms = await synthesize_speech(res["message"], "en-IN")
    trace = ledger.log_trace(
        session_id=req.session_id,
        mode="ui_action",
        raw_transcript=f"[{req.decision.upper()}]",
        language="en-IN",
        keyterms_count=len(ledger.list_customer_names()),
        intent={"decision": req.decision, "chosen_customer_id": req.chosen_customer_id},
        guardrail_state=res["guardrail_state"],
        tts_ms=tts_ms,
    )
    return {
        "reply_text": res["message"],
        "guardrail_state": res["guardrail_state"],
        "whatsapp_url": res.get("whatsapp_url"),
        "audio_base64": audio_b64,
        "trace": trace,
        "state": ledger.get_snapshot(req.session_id),
    }


@app.post("/api/undo")
def undo(req: UndoRequest | None = None) -> dict:
    sid = req.session_id if req else "default"
    res = ledger.undo_last_entry()
    ledger.log_trace(
        session_id=sid,
        mode="ui_action",
        raw_transcript="[UNDO_LAST]",
        language="en-IN",
        keyterms_count=len(ledger.list_customer_names()),
        intent={"action": "undo"},
        guardrail_state="REVERSED" if res["reversed"] else "NO_ENTRY",
    )
    return {**res, "state": ledger.get_snapshot(sid)}


@app.post("/api/customers")
def add_customer(req: AddCustomerRequest) -> dict:
    try:
        cust = ledger.add_customer(req.name, req.phone)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"customer": cust, "state": ledger.get_snapshot()}


@app.post("/api/reset")
def reset_demo() -> dict:
    ledger.reset_demo()
    return {"ok": True, "state": ledger.get_snapshot()}


@app.get("/api/traces.jsonl")
def download_traces() -> PlainTextResponse:
    return PlainTextResponse(
        content=ledger.export_traces_jsonl(),
        media_type="application/x-ndjson",
        headers={"Content-Disposition": 'attachment; filename="bolkhata_traces.jsonl"'},
    )


if PUBLIC_DIR.exists():
    @app.get("/")
    def index_page() -> FileResponse:
        return FileResponse(PUBLIC_DIR / "index.html")

    app.mount("/static", StaticFiles(directory=str(PUBLIC_DIR)), name="static")

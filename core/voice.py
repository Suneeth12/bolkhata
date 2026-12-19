from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
import weakref
from typing import Any, Literal

import httpx
from pydantic import BaseModel, ConfigDict

logger = logging.getLogger("bolkhata.voice")
_HTTP_CLIENTS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, httpx.AsyncClient] = weakref.WeakKeyDictionary()


def _get_async_client() -> httpx.AsyncClient:
    # Reuse TLS connections per event loop across STT -> Chat -> TTS without leaking across test loops.
    loop = asyncio.get_running_loop()
    client = _HTTP_CLIENTS.get(loop)
    if client is None or client.is_closed:
        client = httpx.AsyncClient(timeout=30.0)
        _HTTP_CLIENTS[loop] = client
    return client

SARVAM_BASE = os.getenv("SARVAM_BASE_URL", "https://api.sarvam.ai").rstrip("/")
SARVAM_STT_MODEL = os.getenv("SARVAM_STT_MODEL", "saaras:v4")
SARVAM_TTS_MODEL = os.getenv("SARVAM_TTS_MODEL", "bulbul:v4-flash")
SARVAM_CHAT_MODEL = os.getenv("SARVAM_CHAT_MODEL", "sarvam-105b-conversations")
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-4-helium")
GEMINI_FALLBACK_MODELS = [
    m.strip()
    for m in os.getenv("GEMINI_FALLBACK_MODELS", "gemini-4-hydrogen,gemini-3.5-flash-lite").split(",")
    if m.strip()
]

BULBUL_SPEAKERS = {
    "te-IN": "kavitha_te_conversation",
    "hi-IN": "aparna_hi_customer",
    "en-IN": "simran_en_customer",
    "ta-IN": "gokul_ta_narration",
    "kn-IN": "chaitra_kn_conversation",
    "bn-IN": "roopa_bn_conversational",
    "gu-IN": "bhavik_gu_conversation",
    "pa-IN": "anand_pa_conversation",
}


class TurnIntent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal[
        "add_credit",
        "record_payment",
        "check_balance",
        "confirm",
        "cancel",
        "disambiguate",
        "update_amount",
        "update_customer",
        "undo",
        "end_session",
        "clarify",
    ]
    customer_name: str | None = None
    amount_rupees: float | None = None
    items_note: str = ""
    reply_language: Literal["en-IN", "hi-IN", "te-IN"] = "en-IN"


def _detect_language(text: str, language_hint: str = "auto") -> Literal["en-IN", "hi-IN", "te-IN"]:
    if language_hint == "te-IN":
        return "te-IN"
    if language_hint == "hi-IN":
        return "hi-IN"
    if language_hint == "en-IN":
        return "en-IN"
    if any("\u0c00" <= ch <= "\u0c7f" for ch in text):
        return "te-IN"
    if any("\u0900" <= ch <= "\u097f" for ch in text):
        return "hi-IN"
    low = text.lower()
    if any(w in low for w in ("ichadu", "avunu", "vaddu", "appu", "entha", "kavali", "ledu", "rupayalu")):
        return "te-IN"
    if any(w in low for w in ("udhaar", "jama", "diya", "liya", "baki", "haan", "nahi", "kitna", "rupaye")):
        return "hi-IN"
    return "en-IN"


def _sarvam_headers() -> dict[str, str]:
    key = os.getenv("SARVAM_API_KEY", "").strip()
    if not key:
        raise RuntimeError("SARVAM_API_KEY is not configured.")
    return {"api-subscription-key": key}


async def transcribe_audio(
    audio_bytes: bytes,
    filename: str = "audio.wav",
    language_hint: str = "auto",
    keyterms: list[str] | None = None,
) -> tuple[str, str, int]:
    """Sarvam saaras:v4 STT using official api-subscription-key header. Returns (transcript, lang_code, stt_ms)."""
    t0 = time.perf_counter()
    lang_code = language_hint if language_hint in ("en-IN", "hi-IN", "te-IN") else "unknown"
    headers = _sarvam_headers()
    mime = "audio/wav" if filename.endswith(".wav") else "audio/webm"
    clean_terms = [k[:64] for k in (keyterms or []) if k][:50]

    async def _send(include_keyterms: bool) -> httpx.Response:
        data: dict[str, str] = {
            "model": SARVAM_STT_MODEL,
            "mode": "codemix",
            "language_code": lang_code,
        }
        if include_keyterms and clean_terms:
            data["keyterms"] = json.dumps(clean_terms, ensure_ascii=False)
        files = {"file": (filename, audio_bytes, mime)}
        return await _get_async_client().post(f"{SARVAM_BASE}/speech-to-text", headers=headers, data=data, files=files)

    resp = await _send(include_keyterms=bool(clean_terms))
    if resp.status_code == 400 and clean_terms:
        resp = await _send(include_keyterms=False)
    if resp.status_code == 402:
        raise RuntimeError("Sarvam free credits exhausted (HTTP 402). Top up at dashboard.sarvam.ai.")
    resp.raise_for_status()
    payload = resp.json()
    transcript = (payload.get("transcript") or "").strip()
    detected = payload.get("language_code") or language_hint
    if detected not in ("en-IN", "hi-IN", "te-IN"):
        detected = _detect_language(transcript, language_hint)
    return transcript, detected, int((time.perf_counter() - t0) * 1000)


async def synthesize_speech(text: str, language_code: str = "en-IN") -> tuple[str | None, int]:
    """Sarvam bulbul:v4-flash TTS (16kHz MP3 cuts latency ~2x and payload ~5.7x vs 24kHz WAV)."""
    if not os.getenv("SARVAM_API_KEY", "").strip() or not text.strip():
        return None, 0
    t0 = time.perf_counter()
    lang = language_code if language_code in BULBUL_SPEAKERS else "en-IN"
    speaker = os.getenv("SARVAM_TTS_SPEAKER", "").strip() or BULBUL_SPEAKERS[lang]
    body = {
        "text": text[:280],
        "target_language_code": lang,
        "speech_sample_rate": 16000,
        "output_audio_codec": "mp3",
        "model": SARVAM_TTS_MODEL,
        "speaker": speaker,
        "enable_preprocessing": True,
    }
    try:
        client = _get_async_client()
        resp = await client.post(
            f"{SARVAM_BASE}/text-to-speech",
            headers={**_sarvam_headers(), "Content-Type": "application/json"},
            json=body,
            timeout=20.0,
        )
        if resp.status_code == 402:
            return None, int((time.perf_counter() - t0) * 1000)
        resp.raise_for_status()
        audios = resp.json().get("audios") or []
        return (audios[0] if audios else None), int((time.perf_counter() - t0) * 1000)
    except (httpx.HTTPError, KeyError, ValueError) as exc:
        logger.warning("Sarvam TTS fallback triggered: %s", type(exc).__name__)
        return None, int((time.perf_counter() - t0) * 1000)


def _extract_amount(text: str) -> float | None:
    cleaned = text.replace(",", "")
    # Remove 10-digit Indian phone numbers before hunting for amounts so PII is never parsed as rupees.
    cleaned = re.sub(r"(?<!\d)(?:\+91[\s-]?)?[6-9]\d{9}(?!\d)", " ", cleaned)
    # Match explicit rupee amounts first (e.g. "₹240", "rs 500", "240 rupees").
    m = re.search(r"(?:₹|rs\.?|inr)\s*(-?\d+(?:\.\d{1,2})?)", cleaned, re.IGNORECASE)
    if m:
        return float(m.group(1))
    m = re.search(r"(-?\d+(?:\.\d{1,2})?)\s*(?:rupees?|rs\.?|rupaye|rupayalu)\b", cleaned, re.IGNORECASE)
    if m:
        return float(m.group(1))
    # Ignore quantities like "2 kg" or "1 packet".
    cleaned = re.sub(r"\b\d+(?:\.\d+)?\s*(?:kg|g|gm|l|ltr|litre|liter|packet|packets|pkt|tin|box|pcs)\b", " ", cleaned, flags=re.IGNORECASE)
    nums = re.findall(r"-?\d+(?:\.\d{1,2})?", cleaned)
    if nums:
        return float(nums[-1])
    return None


def _extract_customer_name(text: str, customer_names: list[str]) -> str | None:
    low = text.lower()
    # Prefer longest known customer match first.
    for name in sorted(customer_names, key=len, reverse=True):
        if re.search(r"(?<!\w)" + re.escape(name.lower()) + r"(?!\w)", low):
            # If user only said "Ramesh" and both "Ramesh" and "Ramesh Babu" exist, return "Ramesh".
            return name
    # Extract leading capitalized word(s) or text before action verbs.
    cleaned = re.sub(r"(?<!\d)(?:\+91[\s-]?)?[6-9]\d{9}(?!\d)", " ", text)
    m = re.match(
        r"^\s*([A-Za-z][A-Za-z.\s]{1,30}?)\s+(?:took|bought|owes|paid|gave|sent|deposited|balance|baki|ko|ne|garu|ichadu|teesukunnadu|account|khata)\b",
        cleaned,
        re.IGNORECASE,
    )
    if m:
        return m.group(1).strip().title()
    m = re.search(r"\b(?:for|to|from)\s+([A-Za-z][A-Za-z\s]{1,25}?)(?:\s+\d|\s*$|,|\.)", cleaned, re.IGNORECASE)
    if m:
        return m.group(1).strip().title()
    return None


def _extract_note(text: str) -> str:
    m = re.search(r"\b(?:for|took|bought)\s+([a-zA-Z0-9,\s&]+?)(?:\s+(?:put|add|on|₹|rs|for\s+\d|\d{2,})|$)", text, re.IGNORECASE)
    if m:
        note = m.group(1).strip(" ,.")
        if note and not note.isdigit():
            return note[:80]
    return ""


def parse_intent_fallback(
    text: str,
    customer_names: list[str],
    pending_draft: dict[str, Any] | None = None,
    language_hint: str = "auto",
) -> TurnIntent:
    """Deterministic multilingual parser used offline, in tests, and in Silent Replay mode."""
    lang = _detect_language(text, language_hint)
    low = text.strip().lower()

    if any(w in low for w in ("undo", "revert", "reverse last", "pichla hatao", "venakki")):
        return TurnIntent(action="undo", reply_language=lang)

    if any(w in low for w in ("stop listening", "close mic", "end voice", "close voice", "goodbye", "bye")):
        return TurnIntent(action="end_session", reply_language=lang)
    if not pending_draft and re.fullmatch(
        r"(?:done|close|exit|stop|that'?s all|nothing else|all done|bas|band karo|aapeyi|chalu|pause)[.!?]*",
        low,
    ):
        return TurnIntent(action="end_session", reply_language=lang)

    if pending_draft:
        if any(w in low for w in ("confirm", "yes", "ok", "okay", "save", "haan", "avunu", "sare", "correct")):
            return TurnIntent(action="confirm", reply_language=lang)
        m_rename = re.search(
            r"(?:change\s+(?:the\s+)?name\s+to|change\s+to|put\s+it\s+(?:on|for)|for|make\s+it|not\s+\w+,?\s*(?:use|put)?)\s+([A-Za-z][A-Za-z.\s]{1,30})$",
            text.strip(),
            re.IGNORECASE,
        )
        if any(w in low for w in ("make it", "change to", "change name", "not ", "actually")):
            new_amt = _extract_amount(text)
            if new_amt is not None:
                return TurnIntent(action="update_amount", amount_rupees=new_amt, reply_language=lang)
            if m_rename:
                new_name = m_rename.group(1).strip(" .,").title()
                if new_name.lower() not in ("yes", "no", "ok", "cancel", "confirm"):
                    return TurnIntent(action="update_customer", customer_name=new_name, reply_language=lang)
        if any(w in low for w in ("cancel", "no", "stop", "nahi", "vaddu", "drop", "wrong")):
            new_amt = _extract_amount(text)
            if new_amt is not None:
                return TurnIntent(action="update_amount", amount_rupees=new_amt, reply_language=lang)
            if m_rename:
                new_name = m_rename.group(1).strip(" .,").title()
                if new_name.lower() not in ("yes", "no", "ok", "cancel", "confirm"):
                    return TurnIntent(action="update_customer", customer_name=new_name, reply_language=lang)
            return TurnIntent(action="cancel", reply_language=lang)
        if pending_draft.get("reason") == "AMBIGUOUS_CUSTOMER":
            cands = pending_draft.get("candidates", [])
            # Check longest full candidate name first so "Ramesh Babu" beats "Ramesh".
            for cand in sorted(cands, key=lambda c: len(c["name"]), reverse=True):
                if cand["name"].lower() in low:
                    return TurnIntent(
                        action="disambiguate",
                        customer_name=cand["name"],
                        reply_language=lang,
                    )
            if any(w in low for w in ("first", "1st", "pehla", "modati")) and cands:
                return TurnIntent(action="disambiguate", customer_name=cands[0]["name"], reply_language=lang)
            if any(w in low for w in ("second", "2nd", "doosra", "rendava")) and len(cands) >= 2:
                return TurnIntent(action="disambiguate", customer_name=cands[1]["name"], reply_language=lang)

    if any(w in low for w in ("balance", "baki", "kitna", "entha", "owes how much", "due")):
        return TurnIntent(
            action="check_balance",
            customer_name=_extract_customer_name(text, customer_names),
            reply_language=lang,
        )

    is_payment = any(w in low for w in ("paid", "jama", "gave", "deposited", "settled", "received", "ichadu", "diya", "bheja"))
    is_credit = any(w in low for w in ("took", "bought", "udhaar", "credit", "khata", "bill", "balance on", "appu", "teesukunnadu", "liya", "put"))
    amount = _extract_amount(text)
    name = _extract_customer_name(text, customer_names)

    if is_payment and (amount is not None or name):
        return TurnIntent(
            action="record_payment",
            customer_name=name,
            amount_rupees=amount,
            items_note=_extract_note(text) or "payment",
            reply_language=lang,
        )

    if (is_credit or (name and amount is not None)):
        return TurnIntent(
            action="add_credit",
            customer_name=name,
            amount_rupees=amount,
            items_note=_extract_note(text),
            reply_language=lang,
        )

    return TurnIntent(action="clarify", customer_name=name, amount_rupees=amount, reply_language=lang)


def _build_system_prompt(customer_names: list[str], pending_draft: dict[str, Any] | None) -> str:
    draft_txt = json.dumps(pending_draft, ensure_ascii=False) if pending_draft else "None"
    return (
        "You extract structured intent for BolKhata, an Indian shop credit (udhaar/jama) voice ledger.\n"
        "Input may mix English, Hindi, or Telugu.\n"
        f"Known customers: {', '.join(customer_names) or 'None'}\n"
        f"Active pending draft: {draft_txt}\n"
        "Return strictly ONE JSON object with ONLY these exact keys:\n"
        '{"action": "add_credit|record_payment|check_balance|confirm|cancel|disambiguate|update_amount|update_customer|undo|end_session|clarify", '
        '"customer_name": string|null, "amount_rupees": number|null, "items_note": string, "reply_language": "en-IN|hi-IN|te-IN"}\n'
        "Rules:\n"
        "- Convert spoken number words (like 'two hundred and forty') to numeric amount_rupees (240).\n"
        "- Set reply_language='te-IN' if the utterance has Telugu script or Telugu words, 'hi-IN' if Hindi/Hinglish, else 'en-IN'.\n"
        "- Never invent a surname. If the user says only 'Ramesh', output customer_name='Ramesh'.\n"
        "- For credit/taking goods -> action='add_credit'. For payments received -> action='record_payment'.\n"
        "- If active pending draft is AMBIGUOUS_CUSTOMER and user picks one of the listed candidates (by name, 'first'/'second', or balance) -> action='disambiguate' with that exact candidate customer_name.\n"
        "- If active pending draft exists and user changes the customer to a DIFFERENT or NEW name (e.g. 'no change name to Kiran' or 'put it on Rameshwar') -> action='update_customer' with the new customer_name.\n"
        "- If active pending draft exists and user corrects the amount (e.g. 'no make it 240') -> action='update_amount' with new amount_rupees.\n"
        "- If user confirms pending draft -> action='confirm'. Cancels -> action='cancel'.\n"
        "- If user explicitly wants to stop/close the voice session ('stop listening', 'close mic', 'bye', or 'done'/'that's all' when no draft is pending) -> action='end_session'.\n"
        "- Ignore phone numbers when extracting amount_rupees.\n"
        "- No extra keys, no markdown fences, no commentary."
    )


async def _call_sarvam_intent(prompt: str, text: str) -> TurnIntent | None:
    sarvam_key = os.getenv("SARVAM_API_KEY", "").strip()
    if not sarvam_key:
        return None
    resp = await _get_async_client().post(
        f"{SARVAM_BASE}/v1/chat/completions",
        headers={**_sarvam_headers(), "Content-Type": "application/json"},
        json={
            "model": SARVAM_CHAT_MODEL,
            "temperature": 0.0,
            "messages": [
                {"role": "system", "content": prompt},
                {"role": "user", "content": text},
            ],
        },
        timeout=10.0,
    )
    if resp.status_code != 200:
        raise RuntimeError(f"Sarvam chat HTTP {resp.status_code}")
    content = (resp.json()["choices"][0]["message"]["content"] or "").strip()
    content = re.sub(r"^```(?:json)?|```$", "", content, flags=re.MULTILINE).strip()
    return TurnIntent.model_validate_json(content)


async def _call_gemini_intent(prompt: str, text: str, model_name: str = GEMINI_MODEL) -> TurnIntent | None:
    gemini_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not gemini_key:
        return None
    from google import genai
    from google.genai import types

    schema = TurnIntent.model_json_schema()
    schema.pop("additionalProperties", None)
    client = genai.Client(api_key=gemini_key, http_options={"api_version": "v1beta"})
    resp = await asyncio.wait_for(
        client.aio.models.generate_content(
            model=model_name,
            contents=f"{prompt}\n\nUser utterance: {text}",
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                response_schema=schema,
                temperature=0.0,
            ),
        ),
        timeout=8.0,
    )
    return TurnIntent.model_validate_json(resp.text or "{}")


def _fast_path_intent(
    text: str,
    pending_draft: dict[str, Any] | None,
    language_hint: str,
) -> TurnIntent | None:
    """0ms deterministic fast-path for unambiguous short replies (skips LLM call & saves credits)."""
    clean = re.sub(r"[.!?,।]+$", "", text.strip()).strip().lower()
    if not clean or len(clean) > 32:
        return None
    lang = _detect_language(text, language_hint)
    if clean in ("stop listening", "close mic", "end voice", "close voice", "goodbye", "bye"):
        return TurnIntent(action="end_session", reply_language=lang)
    if not pending_draft and clean in ("done", "close", "exit", "stop", "that's all", "nothing else", "all done", "bas", "band karo", "aapeyi", "chalu", "pause"):
        return TurnIntent(action="end_session", reply_language=lang)
    if clean in ("undo", "revert", "reverse last", "pichla hatao", "venakki"):
        return TurnIntent(action="undo", reply_language=lang)
    if pending_draft:
        if clean in ("yes", "confirm", "ok", "okay", "save", "haan", "ha", "avunu", "sare", "correct"):
            return TurnIntent(action="confirm", reply_language=lang)
        if clean in ("no", "cancel", "nahi", "vaddu", "drop", "stop", "wrong"):
            return TurnIntent(action="cancel", reply_language=lang)
        if pending_draft.get("reason") == "AMBIGUOUS_CUSTOMER":
            for cand in pending_draft.get("candidates") or []:
                if clean == cand["name"].lower():
                    return TurnIntent(action="disambiguate", customer_name=cand["name"], reply_language=lang)
            if clean in ("first", "first one", "1st", "pehla", "modati") and pending_draft.get("candidates"):
                return TurnIntent(action="disambiguate", customer_name=pending_draft["candidates"][0]["name"], reply_language=lang)
            if clean in ("second", "second one", "2nd", "doosra", "rendava") and len(pending_draft.get("candidates") or []) >= 2:
                return TurnIntent(action="disambiguate", customer_name=pending_draft["candidates"][1]["name"], reply_language=lang)
    return None


async def parse_intent(
    text: str,
    customer_names: list[str],
    pending_draft: dict[str, Any] | None = None,
    language_hint: str = "auto",
    force_fallback: bool = False,
) -> tuple[TurnIntent, str, int]:
    """Returns (TurnIntent, provider_used, llm_ms). Fast-paths 1-word replies in 0ms; chains sarvam-105b -> gemini-4-helium -> gemini-4-hydrogen -> gemini-3.5-flash-lite -> offline."""
    t0 = time.perf_counter()
    if force_fallback:
        return (
            parse_intent_fallback(text, customer_names, pending_draft, language_hint),
            "deterministic_fallback",
            int((time.perf_counter() - t0) * 1000),
        )

    fast = _fast_path_intent(text, pending_draft, language_hint)
    if fast is not None:
        return fast, "fast_path", int((time.perf_counter() - t0) * 1000)

    prompt = _build_system_prompt(customer_names, pending_draft)
    prefer_gemini = os.getenv("PRIMARY_LLM", "sarvam").strip().lower() == "gemini"
    gemini_chain = [
        (m, (lambda m_name: (lambda p, t: _call_gemini_intent(p, t, m_name)))(m))
        for m in [GEMINI_MODEL, *GEMINI_FALLBACK_MODELS]
    ]
    chain = (
        [*gemini_chain, (SARVAM_CHAT_MODEL, _call_sarvam_intent)]
        if prefer_gemini
        else [(SARVAM_CHAT_MODEL, _call_sarvam_intent), *gemini_chain]
    )

    for model_label, caller in chain:
        try:
            intent = await caller(prompt, text)
            if intent is not None:
                return intent, model_label, int((time.perf_counter() - t0) * 1000)
        except (httpx.HTTPError, asyncio.TimeoutError, ValueError, RuntimeError) as exc:
            logger.warning("Intent provider %s failed (%s), falling through", model_label, type(exc).__name__)
        except BaseException as exc:
            if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                raise
            logger.warning("Intent provider %s SDK error (%s), falling through", model_label, type(exc).__name__)

    return (
        parse_intent_fallback(text, customer_names, pending_draft, language_hint),
        "deterministic_fallback",
        int((time.perf_counter() - t0) * 1000),
    )


def format_localized_reply(
    guardrail_state: str,
    lang: str,
    english_msg: str,
    draft: dict[str, Any] | None = None,
    customer: str = "",
    new_balance: str = "",
) -> str:
    """Concise, natural spoken reply in te-IN / hi-IN / en-IN using deterministic Python values (cuts TTS cost ~40%)."""
    if lang == "te-IN":
        if guardrail_state in ("PENDING_CONFIRM", "PENDING_NEW_CUSTOMER") and draft:
            kind_te = "అప్పు" if draft["kind"] == "udhaar" else "జమ"
            if guardrail_state == "PENDING_NEW_CUSTOMER":
                return f"{draft['customer_name']} కొత్త ఖాతాగా చేర్చి {draft['amount_display']} {kind_te} నమోదు చేయాలా? కన్ఫర్మ్ లేదా క్యాన్సిల్ చెప్పండి."
            return f"{draft['customer_name']} ఖాతాలో {draft['amount_display']} {kind_te} నమోదు చేయాలా? కన్ఫర్మ్ లేదా క్యాన్సిల్ చెప్పండి."
        if guardrail_state == "BLOCKED_AMBIGUOUS_CUSTOMER" and draft and draft.get("candidates"):
            opts = " లేదా ".join(f"{c['name']} ({c['balance_display']})" for c in draft["candidates"][:3])
            return f"ఒకటి కన్నా ఎక్కువ పేర్లు ఉన్నాయి: {opts}. ఎవరి ఖాతాలో వేయాలి?"
        if guardrail_state == "COMMITTED" and customer and new_balance:
            return f"{customer} ఖాతా సేవ్ అయింది. కొత్త బ్యాలెన్స్ {new_balance}."
        if guardrail_state == "CANCELLED":
            return "ఎంట్రీ క్యాన్సిల్ చేశాము. ఖాతా మారలేదు."
        if guardrail_state == "SESSION_ENDED":
            return "వాయిస్ సెషన్ ఆపాము. మళ్ళీ మాట్లాడటానికి బటన్ నొక్కండి."
    if lang == "hi-IN":
        if guardrail_state in ("PENDING_CONFIRM", "PENDING_NEW_CUSTOMER") and draft:
            kind_hi = "उधार" if draft["kind"] == "udhaar" else "जमा"
            if guardrail_state == "PENDING_NEW_CUSTOMER":
                return f"{draft['customer_name']} को नया ग्राहक जोड़कर {draft['amount_display']} {kind_hi} सेव करें? कन्फर्म या कैंसल बोलिए।"
            return f"{draft['customer_name']} के खाते में {draft['amount_display']} {kind_hi} सेव करें? कन्फर्म या कैंसल बोलिए।"
        if guardrail_state == "BLOCKED_AMBIGUOUS_CUSTOMER" and draft and draft.get("candidates"):
            opts = " या ".join(f"{c['name']} ({c['balance_display']})" for c in draft["candidates"][:3])
            return f"एक से ज़्यादा नाम मिले हैं: {opts}. किसका खाता अपडेट करें?"
        if guardrail_state == "COMMITTED" and customer and new_balance:
            return f"{customer} की एंट्री सेव हो गई। नया बैलेंस {new_balance} है।"
        if guardrail_state == "CANCELLED":
            return "एंट्री कैंसल कर दी गई। खाता नहीं बदला।"
        if guardrail_state == "SESSION_ENDED":
            return "वॉइस सेशन बंद किया गया। फिर बात करने के लिए टैप करें।"
    return english_msg

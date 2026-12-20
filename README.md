# BolKhata

**Live Demo:** https://bolkhata-teal.vercel.app

Voice credit (`udhaar`/`jama`) ledger for local shops and families. Speak in Telugu, Hindi, or English to record credit, log payments, check balances, and generate a WhatsApp reminder link.

## Features

- **Fuzzy name collision guard:** When both `Ramesh` (₹450) and `Ramesh Babu` (₹1,200) exist, Python blocks the write and asks which account to update (`_pick_candidate_id` resolves exact full names, ordinals, or balances; `0.82` fuzzy threshold avoids hijacking new similar names like `Rameshwar`).
- **Continuous hands-free voice loop:** Tap **Tap to speak** once. Silence detection (`1.0s` pause, echo cancellation, noise suppression, and leading/trailing silence trimming) sends each turn, plays a compact `16kHz` MP3 reply, and keeps listening across disambiguation, mid-draft renames (`update_customer`), confirmations, and follow-up entries until you tap **End voice**, say `"done"` / `"bye"` / `"stop listening"`, or stay silent for `12s`.
- **Two-step commit state machine:** `propose_entry` writes only to `pending_drafts`. No balance changes until `resolve_draft("confirm")` runs after spoken read-back or button confirmation.
- **Immutable undo:** Reversing the last entry marks it `REVERSED` instead of deleting the audit row.
- **PII redaction:** Phone numbers, Aadhaar-like numbers, PAN, and emails are masked before trace storage and JSONL export.
- **Quick-entry and mute controls:** Three one-click quick entries and a `Mute audio` toggle make testing and silent walkthroughs straightforward without mic or speaker conflicts.

## Stack

- **STT:** Sarvam `saaras:v4` (`codemix` mode, dynamic customer `keyterms`)
- **TTS:** Sarvam `bulbul:v4-flash` (`16kHz` MP3, Telugu, Hindi, and Indian English voices)
- **Intent parser:** `0ms` deterministic fast-path for short commands, Sarvam `sarvam-105b-conversations` primary, Gemini 4 (`gemini-4-helium`, `gemini-4-hydrogen`, `gemini-3.5-flash-lite`) fallback, and deterministic offline parser
- **Database:** Local SQLite (`bolkhata.db`) or batched Turso HTTP SQLite (`TURSO_DATABASE_URL` + `TURSO_AUTH_TOKEN`)
- **Backend / UI:** FastAPI (`api/index.py`, `core/db.py`, `core/ledger.py`, `core/voice.py`) and single-file vanilla HTML/CSS/JS (`public/index.html`)
- **Hosting:** Vercel (`bom1` Mumbai region)

## Run locally

```powershell
uv venv
.venv\Scripts\activate
uv pip install -r requirements.txt pytest
copy .env.example .env   # add SARVAM_API_KEY and GEMINI_API_KEY
uvicorn api.index:app --reload --port 8000
```

Run tests:

```powershell
pytest -v
```

## Deploy to Vercel

1. Push this repo to GitHub (`.env` is gitignored).
2. Import the repo at [vercel.com](https://vercel.com).
3. Add `SARVAM_API_KEY` and `GEMINI_API_KEY` in Environment Variables (optionally add `TURSO_DATABASE_URL` and `TURSO_AUTH_TOKEN` for persistent cloud SQLite, and `SHOP_NAME` to customize the header and WhatsApp reminder label, defaulting to `Kirana Shop`).
4. Deploy. Open the HTTPS URL on a laptop or phone to use the microphone.

## Architecture

- `api/index.py` - FastAPI routes, `_pick_candidate_id` exact disambiguation, `update_customer` / `end_session` actions, 4 MB upload limit, daily voice cap (`DAILY_LIVE_TURN_CAP=50`), and security / `no-store` headers.
- `core/db.py` - Local SQLite adapter and batched Turso HTTP `/v2/pipeline` client (`execute_batch`, `query_batch`).
- `core/ledger.py` - Seeded synthetic sample contacts, dynamic customer phone add/update, `0.82` fuzzy matching, two-step draft/confirm state machine, immutable undo, `wa.me` link builder, PII redaction, and JSONL trace export.
- `core/voice.py` - Sarvam `saaras:v4` STT, `bulbul:v4-flash` TTS, keep-alive HTTP pooling, strict Pydantic `TurnIntent` schema, `0ms` fast-path intents, Gemini/Sarvam/offline parser chain, and native Telugu/Hindi read-backs.
- `public/index.html` - Responsive single-screen counter UI (1920x1080 desktop down to 360px mobile) with pure-JS 16kHz mono PCM WAV recorder, continuous hands-free RMS VAD loop, `End voice` / `Mute audio` controls, conditional confirmation banner, live ledger, and trace panel.
- `tests/test_bolkhata.py` - 18 unit and API tests covering guardrails, disambiguation, mid-draft rename, `end_session`, fast-path intents, `SHOP_NAME` default/override, phone updates, and PII redaction.

<a id="submission-notes"></a>
## Engineering Notes

- **Why voice + guardrails:** Typing Telugu or Hindi names and amounts on a phone while someone waits at a counter is slow. Voice solves input speed, while deterministic Python validation keeps model errors from writing directly to the ledger.
- **Key bugs found and fixed:**
  - *Disambiguation loop on `"Ramesh."`:* Passing `"Ramesh"` back into fuzzy matching returned both `Ramesh` and `Ramesh Babu`. Added `_pick_candidate_id` for exact full-name, longest-match, ordinal, and balance resolution.
  - *Similar new names hijacking existing accounts:* Tightened fuzzy fallback from `0.72` to `0.82` and added `update_customer` so saying *"no, change name to Rameshwar"* creates a `PENDING_NEW_CUSTOMER` draft instead of updating `Ramesh`.
  - *Telugu speech replying in English:* Added script/language routing and native Telugu/Hindi templates (`PENDING_CONFIRM`, `PENDING_NEW_CUSTOMER`, `SESSION_ENDED`).
  - *Cloud DB round-trips (~6.1s resets):* Batched `get_snapshot`, `resolve_draft("confirm")`, and `reset_demo` into single Turso `/v2/pipeline` calls, cutting `/api/reset` to ~850 ms and `/api/state` to ~470 ms.
  - *Vercel FastAPI 404 on `/api/*`:* Removed a catch-all rewrite in `vercel.json` so Vercel's native FastAPI routing preserves ASGI paths.
  - *Gemini strict schema mismatch:* Stripped `additionalProperties` before SDK calls, pinned `v1beta`, and kept strict Pydantic validation on the returned JSON.
  - *End-to-end voice latency (`7.5s` to `1.66s`):* Pinned Vercel execution to `bom1` (Mumbai) next to Sarvam AI, switched TTS to `16kHz` MP3, trimmed dead silence from browser WAV uploads, added a `0ms` fast-path for short replies, batched pre-STT Turso queries, and ran TTS concurrently with the DB snapshot read (`STT 184ms | LLM 164ms | TTS 861ms` live on production, fast-path `LLM 0ms`).
- **Next steps:** Per-user auth with Postgres row-level security, an offline browser queue for weak Wi-Fi, an item price list, and streaming WebSocket barge-in (e.g., Silero VAD) for noisy counters.

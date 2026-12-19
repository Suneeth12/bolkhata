# BolKhata

**Live Demo:** https://bolkhata-teal.vercel.app  
**Repository:** https://github.com/Suneeth12/bolkhata

Voice credit (udhaar/jama) ledger for local shops and families. Speak naturally in Telugu, Hindi, or English to record credit, log payments, check balances, and generate a ready-to-send WhatsApp reminder.

## Why this is not a ChatGPT/Gemini wrapper

A normal voice chat app can transcribe speech, but it cannot safely own a money ledger. BolKhata puts deterministic Python code between the model and the database:

- **Fuzzy name collision guard:** When both `Ramesh` (₹450) and `Ramesh Babu` (₹1,200) exist, Python blocks the write and asks which account to update.
- **2-step commit state machine:** `propose_entry` only creates a pending draft. Nothing is written to `entries` until `resolve_draft("confirm")` runs after read-back.
- **Immutable undo:** Reversing the last entry marks it `REVERSED` instead of deleting the audit row.
- **DPDP-safe PII redaction:** Phone numbers, Aadhaar-like numbers, PAN, and emails are masked before trace storage and JSONL export.
- **Zero-key Silent Replay mode:** Includes 3 one-click replay buttons and a Silent mode toggle so the demo works cleanly during a Chrome screen-share interview without mic conflicts.

## Stack ($0, no credit card required)

- **STT:** Sarvam `saaras:v4` (₹100 free non-expiring credits, `codemix` mode, dynamic customer `keyterms`)
- **TTS:** Sarvam `bulbul:v4-flash` (natural Telugu, Hindi, and Indian English voices)
- **Intent parser:** Sarvam `sarvam-105b-conversations` (~320ms, ₹0.004/turn), with Gemini 4 (`gemini-4-helium` -> `gemini-4-hydrogen` -> `gemini-3.5-flash-lite`, $0 free tier) fallback and deterministic offline parser
- **DB:** Local SQLite (`bolkhata.db`) or optional Turso HTTP SQLite (`TURSO_DATABASE_URL` + `TURSO_AUTH_TOKEN`)
- **Backend / UI:** FastAPI (`api/index.py`, `core/ledger.py`, `core/voice.py`) + single vanilla HTML/JS file (`public/index.html`)
- **Hosting:** Direct GitHub to Vercel Hobby (free HTTPS, no credit card)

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

## Deploy to Vercel (free HTTPS, no card)

1. Push this repo to GitHub (make sure `.env` is ignored).
2. Import the repo at [vercel.com](https://vercel.com).
3. Add `SARVAM_API_KEY` and `GEMINI_API_KEY` in Environment Variables (optionally add `TURSO_DATABASE_URL` and `TURSO_AUTH_TOKEN` for persistent cloud SQLite across serverless cold starts).
4. Click Deploy. Open the HTTPS URL on a phone or laptop to test the microphone.

## Architecture

- `api/index.py` - FastAPI routes, 4 MB audio upload guard, daily live turn cap (`DAILY_LIVE_TURN_CAP=50`), security headers.
- `core/db.py` - SQLite local adapter and batched Turso HTTP `/v2/pipeline` client.
- `core/ledger.py` - Fuzzy matching, 2-step draft/confirm state machine, immutable undo, `wa.me` link builder, PII redaction, JSONL trace export.
- `core/voice.py` - Sarvam `saaras:v4` STT, `bulbul:v4-flash` TTS, strict Pydantic `TurnIntent` schema, Gemini/Sarvam/offline parser chain.
- `public/index.html` - Single-screen 4-panel counter UI with pure-JS 16kHz mono PCM WAV recorder, Silent Replay controls, conditional confirmation banner, live ledger, and trace panel.
- `tests/test_bolkhata.py` - Unit and API tests covering every guardrail and PII rule.

## Submission Notes

- **Who it is for and why I picked this:** Local kirana shops, small vendors, and families who still track daily credit (`udhaar`/`jama`) in paper notebooks because typing Telugu or Hindi names and amounts on a phone while someone waits at the counter is slow. Speaking is faster, but a normal voice chatbot is unsafe on a money ledger without confirmation and name-collision checks.
- **What broke during testing and what I fixed:**
  - *Telugu speech replying in English:* Sarvam chat returned `en-IN` even when speech came in Telugu. I added explicit script/language routing so Telugu and Hindi turns read back natively.
  - *Slow Turso writes and resets (~6.1s):* Sequential HTTP queries added up on Vercel serverless. Batching `get_snapshot`, `resolve_draft(confirm)`, and `reset_demo` into single Turso `/v2/pipeline` calls cut `/api/reset` to ~850 ms and `/api/state` to ~470 ms.
  - *Vercel FastAPI 404 on `/api/*`:* A catch-all rewrite in `vercel.json` mangled ASGI path routing. Removing the rewrite and using native Vercel FastAPI routing fixed all routes.
  - *Gemini JSON schema mismatch:* Gemini rejected `additionalProperties` from strict Pydantic schemas and returned 404 on `v1`. I stripped `additionalProperties` before the SDK call, pinned `v1beta`, and kept strict Pydantic validation on the response.
  - *Audio feedback during screen-share walkthroughs:* Added a `Mute audio` toggle and silent quick-entry buttons so live demos don't clash with browser call microphones.
- **What I would build next in one week:** Per-user auth with Postgres row-level security, an offline browser queue for patchy shop Wi-Fi, an item price list, and streaming barge-in tested on noisy counters.
- **Tools and AI systems used:** Sarvam `saaras:v4`, `bulbul:v4-flash`, and `sarvam-105b-conversations`; Gemini 4 (`gemini-4-helium` / `gemini-4-hydrogen`) fallback via `google-genai`; FastAPI, SQLite / Turso, vanilla HTML/JS, and Vercel. AI coding tools were used for scaffolding and debugging; all guardrails, API flows, and live deployments were verified with automated tests and live runs.

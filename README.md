# BolKhata

**Live Demo:** https://bolkhata-teal.vercel.app  
**Repository:** https://github.com/Suneeth12/bolkhata

Voice credit (udhaar/jama) ledger for local shops and families. Speak naturally in Telugu, Hindi, or English to record credit, log payments, check balances, and generate a ready-to-send WhatsApp reminder.

## Why this is not a ChatGPT/Gemini wrapper

A normal voice chat app can transcribe speech, but it cannot safely own a money ledger. BolKhata puts deterministic Python code between the model and the database:

- **Fuzzy name collision guard:** When both `Ramesh` (₹450) and `Ramesh Babu` (₹1,200) exist, Python blocks the write and asks which account to update (`_pick_candidate_id` resolves exact full names, ordinals, or balances; `0.82` fuzzy threshold avoids hijacking new similar names like `Rameshwar`).
- **Continuous hands-free voice loop:** Tap **Tap to speak** once—pure-JS silence detection (`1.0s` pause, echo cancellation + noise suppression, leading/trailing silence trimmed) sends each turn, plays compact `16kHz` MP3 audio replies, and keeps listening across disambiguation, mid-draft rename (`update_customer`), confirmation, and follow-up entries until you tap **End voice**, say `"done"` / `"bye"` / `"stop listening"`, or stay silent for `12s`.
- **2-step commit state machine:** `propose_entry` only creates a pending draft. Nothing is written to `entries` until `resolve_draft("confirm")` runs after spoken read-back (or button confirmation).
- **Immutable undo:** Reversing the last entry marks it `REVERSED` instead of deleting the audit row.
- **DPDP-safe PII redaction:** Phone numbers, Aadhaar-like numbers, PAN, and emails are masked before trace storage and JSONL export.
- **Zero-key quick replay & mute controls:** Includes 3 one-click quick-entry buttons and a `Mute audio` toggle so you can test or walk through the app cleanly without mic or speaker conflicts.

## Stack ($0, no credit card required)

- **STT:** Sarvam `saaras:v4` (free credits, `codemix` mode, dynamic customer `keyterms`)
- **TTS:** Sarvam `bulbul:v4-flash` (Telugu, Hindi, and Indian English voices)
- **Intent parser:** Sarvam `sarvam-105b-conversations` (~320 ms locally), with Gemini 4 (`gemini-4-helium` -> `gemini-4-hydrogen` -> `gemini-3.5-flash-lite`) fallback and deterministic offline parser
- **DB:** Local SQLite (`bolkhata.db`) or optional Turso HTTP SQLite (`TURSO_DATABASE_URL` + `TURSO_AUTH_TOKEN`)
- **Backend / UI:** FastAPI (`api/index.py`, `core/db.py`, `core/ledger.py`, `core/voice.py`) + single vanilla HTML/JS file (`public/index.html`)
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

- `api/index.py` - FastAPI routes, `_pick_candidate_id` exact disambiguation, `update_customer` / `end_session` actions, 4 MB audio upload guard, daily live turn cap (`DAILY_LIVE_TURN_CAP=50`), security & `no-store` headers.
- `core/db.py` - SQLite local adapter and batched Turso HTTP `/v2/pipeline` client (`execute_batch`, `query_batch`).
- `core/ledger.py` - Synthetic dummy seed contacts, dynamic customer phone add/update, `0.82` fuzzy matching, 2-step draft/confirm state machine, immutable undo, `wa.me` link builder, PII redaction, JSONL trace export.
- `core/voice.py` - Sarvam `saaras:v4` STT, `bulbul:v4-flash` TTS, keep-alive HTTP pooling, strict Pydantic `TurnIntent` schema (including `update_customer` and `end_session`), Gemini/Sarvam/offline parser chain, native Telugu/Hindi read-backs.
- `public/index.html` - Single-screen responsive counter UI (1920x1080 desktop to 360px mobile) with pure-JS 16kHz mono PCM WAV recorder, continuous hands-free RMS VAD loop, `End voice` / `Mute audio` controls, conditional confirmation banner, live ledger, and trace panel.
- `tests/test_bolkhata.py` - 18 unit and API tests covering every guardrail, disambiguation, mid-draft rename, `end_session`, fast-path intents, `SHOP_NAME` default/override, phone updates, and PII rule.

## Submission Notes

- **Who it is for and why I picked this:** Local kirana shops, small vendors, and families who still track daily credit (`udhaar`/`jama`) in paper notebooks because typing Telugu or Hindi names and amounts on a phone while someone waits at the counter is slow. Speaking is faster, but a normal voice chatbot is unsafe on a money ledger without confirmation and name-collision checks.
- **Live human test:** Tested end-to-end with real microphone speech on the live HTTPS deployment across multi-turn disambiguation, confirmation, and continuous voice turns.
- **What broke during testing and what I fixed:**
  - *Disambiguation loop on `"Ramesh."`:* Passing `"Ramesh"` back into fuzzy matching returned both `Ramesh` and `Ramesh Babu`, looping forever. Added `_pick_candidate_id` for exact full-name, longest-match, ordinal, and balance resolution.
  - *New similar names hijacking existing accounts:* Tightened fuzzy fallback from `0.72` to `0.82` and added `update_customer` so saying *"no, change name to Rameshwar"* creates a `PENDING_NEW_CUSTOMER` draft instead of writing to `Ramesh`.
  - *Telugu speech replying in English:* Sarvam chat returned `en-IN` even when speech came in Telugu. Added explicit script/language routing and native Telugu/Hindi templates (`PENDING_CONFIRM`, `PENDING_NEW_CUSTOMER`, `SESSION_ENDED`).
  - *Slow Turso writes and resets (~6.1s):* Sequential HTTP queries added up on Vercel serverless. Batching `get_snapshot`, `resolve_draft(confirm)`, and `reset_demo` into single Turso `/v2/pipeline` calls cut `/api/reset` to ~850 ms and `/api/state` to ~470 ms.
  - *Vercel FastAPI 404 on `/api/*`:* A catch-all rewrite in `vercel.json` mangled ASGI path routing. Removing the rewrite and using native Vercel FastAPI routing fixed all routes.
  - *Gemini JSON schema mismatch:* Gemini rejected `additionalProperties` from strict Pydantic schemas and returned 404 on `v1`. Stripped `additionalProperties` before the SDK call, pinned `v1beta`, and kept strict Pydantic validation on the response.
  - *Voice latency (`STT 1716ms | LLM 360ms | TTS 1753ms`, `7.5s` E2E):* Found Vercel serverless was defaulting to `iad1` (US East) while Sarvam AI runs in India. Pinning `"regions": ["bom1"]` (Mumbai), switching TTS to `16kHz` MP3 (`bulbul:v4-flash`), trimming dead silence from browser WAV uploads, adding a `0ms` fast-path for 1-word replies (`yes`/`cancel`/`done`/exact candidate name), batching pre-STT Turso queries, and running TTS in parallel with the DB snapshot cut live production audio turns to **`1.66s` E2E (`STT 184ms | LLM 164ms | TTS 861ms`, fast-path `LLM 0ms`)**.
  - *Demo phone privacy:* Replaced active-series `987650xxxx` demo numbers with synthetic dummy numbers (`9999999999`, `8888888888`, etc.) and fixed updating phones on existing customers so `wa.me` links always come from the DB.
- **What I would build next in one week:** Per-user auth with Postgres row-level security, an offline browser queue for patchy shop Wi-Fi, an item price list, and streaming WebSocket barge-in (e.g., Silero VAD) tested on noisy counters.
- **Tools and AI systems used:** Sarvam `saaras:v4`, `bulbul:v4-flash`, and `sarvam-105b-conversations`; Gemini 4 (`gemini-4-helium` / `gemini-4-hydrogen`) fallback via `google-genai`; FastAPI, SQLite / Turso, vanilla HTML/JS, and Vercel. AI coding tools were used for scaffolding and debugging; all guardrails, API flows, and live deployments were verified with automated tests and live runs.

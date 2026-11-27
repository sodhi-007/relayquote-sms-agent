# RelayQuote — Complete Technical & Agent Handover Document

> **Audience:** Incoming AI coding agents and backend engineers taking over development, debugging, evaluation, or production hardening of **RelayQuote**.
> **Last Updated:** 2026-11-27
> **GitHub Repo:** https://github.com/sodhi-007/relayquote-sms-agent (`main`)
> **Live Railway API:** https://api-production-7a272805.up.railway.app

---

## 1. Executive Summary & Product Intent

**RelayQuote** is a regulated, asynchronous, backend-first **Ontario Auto Pre-Quote SMS Engine**. It collects six required Ontario personal-lines auto rating fields across multi-turn (potentially multi-day) text conversations, validates every field in pure Python, enforces Canadian regulatory guardrails (**CASL**, **PIPEDA**, **Ontario RIBO/OTL**), and submits validated pre-quotes idempotently into a legacy Broker Management System (BMS).

Authoritative specification PDFs live in `docs/`:
- `docs/RelayQuote — Problem Statement & MVP Definition.pdf`
- `docs/RelayQuote — Software Requirements Specification (SRS).pdf`

### Non-Negotiable Engineering Constraints
1. **Deterministic software owns state & safety:** `STOP`/`START` opt-out gates, `MessageSid` deduplication, underwriting validation, appetite escalation triggers, `<= 160`-char plain-text SMS enforcement, and `Idempotency-Key` BMS writes MUST stay in pure Python/SQL—never delegated solely to an LLM.
2. **Not a licensed insurance agent:** Under Ontario **RIBO/OTL** licensing rules, RelayQuote is strictly a **pre-quote intake assistant**. It must NEVER recommend liability limits, deductibles, endorsements, or coverage changes, and must NEVER bind policies. Any advice request must immediately trigger `handoff_to_licensed_broker()`.
3. **Zero PII in logs (PIPEDA):** Raw phone numbers, Canadian postal codes, and driver's licence strings must never appear in application logs. Phone numbers are stored hashed (`phone_hash`) + masked (`phone_masked`).
4. **Plain-text SMS <= 160 chars:** Every outbound SMS must have Markdown stripped and `len(reply) <= 160`.
5. **Multi-tenant readiness:** Every Postgres table carries a non-null `tenant_id` column (defaulting to `"demo-ontario-brokerage"`).
6. **Zero-friction offline verification:** `MOCK_LLM=true` must always allow running `pytest -v` and all 20 scenarios in `evals/run_evals.py` with zero external API keys.
7. **No Railway config files:** Do NOT add `railway.json` or `railway.toml`; Railway builds directly from the root `Dockerfile`.

---

## 2. Complete System Architecture

### 2.1 End-to-End Request & Data Flow

```mermaid
sequenceDiagram
    autonumber
    participant User as Customer Handset / CLI
    participant Twilio as Twilio Webhook (or /dev/simulate)
    participant API as app/main.py (FastAPI)
    participant Ingest as app/ingest.py (Station 1)
    participant DB as app/db.py (Postgres 16)
    participant Engine as app/engine.py (Station 3)
    participant Rules as app/rules.py (Station 4)
    participant LLM as app/llm_client.py (OpenAI/Gemini/Mock)
    participant BMS as app/mock_bms.py (Station 5)

    User->>Twilio: Inbound SMS text
    Twilio->>API: POST /webhooks/twilio (form-urlencoded + X-Twilio-Signature)
    API->>API: Read ALL POST form params via _read_twilio_form()
    API->>Ingest: verify_twilio_signature(PUBLIC_BASE_URL + /webhooks/twilio, form_params)
    Ingest->>DB: Check UNIQUE(messages.message_sid)
    alt Duplicate MessageSid
        Ingest-->>API: deduplicated=True, reply="", llm_called=False
        API-->>Twilio: HTTP 200 <Response/> (0 state mutation)
    else New MessageSid
        Ingest->>DB: Load/create Conversation(tenant_id, phone_hash) + insert INBOUND Message
        Ingest->>Ingest: Deterministic CASL check (STOP/UNSUBSCRIBE/CANCEL/END/QUIT or OPTED_OUT/START)
        alt CASL Opt-Out or OPTED_OUT suppressed
            Ingest->>DB: Update consent_status & consent_updated_at (commit)
            Ingest-->>API: Fixed reply or "" (llm_called=False)
        else OPTED_IN
            Ingest->>Engine: process_conversation_turn()
            Engine->>Rules: detect_handoff_intent(inbound_text)
            alt Deterministic RIBO / Human / Frustrated Match
                Engine->>DB: handoff_to_licensed_broker() -> HANDED_OFF + Handoff row
            else Continue Intake
                Engine->>LLM: extract(user_text, collected_fields, missing_fields, history)
                LLM-->>Engine: LLMExtractionResult (strict Pydantic v2 JSON)
                Engine->>Rules: validate_field() for each candidate + check_appetite()
                alt Appetite Trigger (G1 / >=3 claims / <1995)
                    Engine->>DB: handoff_to_licensed_broker() -> HANDED_OFF
                else Validation Error
                    Engine-->>Ingest: Concise clarification prompt (<=160 chars)
                else All 6 Fields Valid
                    Engine->>DB: Commit conversation
                    Engine->>BMS: POST /mock-bms/quotes (Idempotency-Key: quote-{id}-v1)
                    BMS->>DB: Upsert/dedup bms_submissions -> RQ-ON-XXXXXXXX
                    Engine->>DB: Save bms_quote_id, workflow_step=QUOTED
                else Missing Fields Remain
                    Engine-->>Ingest: Ask 1-2 missing fields (<=160 chars)
                end
            end
            Ingest->>Rules: format_sms(reply, 160) + PII-scrubbed JSON log
            Ingest->>DB: Persist OUTBOUND Message + commit
            API-->>Twilio: HTTP 200 TwiML <Response><Message>...</Message></Response>
        end
    end
```

### 2.2 Conversation State Machine

```mermaid
stateDiagram-v2
    [*] --> COLLECTING: New (tenant_id, phone_hash)

    COLLECTING --> COLLECTING: Partial/invalid fields or prompt injection
    COLLECTING --> HANDED_OFF: RIBO advice / human request / frustrated / appetite trigger (G1, >=3 claims, <1995)
    COLLECTING --> QUOTED: All 6 fields valid -> POST /mock-bms/quotes succeeds

    HANDED_OFF --> HANDED_OFF: Subsequent SMS logged & acknowledged (llm_called=false, no quoting)
    QUOTED --> QUOTED: Subsequent SMS confirms bms_quote_id (llm_called=false)
    QUOTED --> HANDED_OFF: Post-quote advice or human broker request

    note right of COLLECTING
      consent_status (OPTED_IN <-> OPTED_OUT) is orthogonal:
      STOP sets OPTED_OUT from ANY state (llm_called=false).
      While OPTED_OUT, non-START texts are silenced (0 LLM calls).
      START restores OPTED_IN and resumes current state.
    end note
```

---

## 3. Complete Codebase Map

| File | Lines / Scope | Exact Responsibilities & Key Symbols |
| --- | --- | --- |
| `app/config.py` | Settings & DB URL normalization | `normalize_database_url()` converts `postgres://` and `postgresql://` to `postgresql+psycopg://`. `Settings(BaseSettings)` loads `.env` via `pydantic-settings`. Accepts both `VERIFY_TWILIO_SIGNATURE` (primary) and `TWILIO_VERIFY_SIGNATURE` (alias). `get_settings()` uses `@lru_cache`; call `clear_settings_cache()` in tests after env mutations. |
| `app/db.py` | Station 2 — Durable Storage | SQLAlchemy 2.0 declarative models: `Conversation`, `Message`, `Handoff`, `BMSSubmission`. Uses `Uuid(as_uuid=True)` and `JSON().with_variant(JSONB(), "postgresql")` so native Postgres types run on Railway/Docker and SQLite runs cleanly in local tests. Exposes `configure_database()`, `init_db()` (idempotent `create_all`), `get_engine()`, `get_session_factory()`, `get_db()`, `utcnow()`, `ensure_utc()`. |
| `app/schemas.py` | Pydantic v2 Contracts | `ExtractedQuoteFields` (nullable candidate values allowing invalid values like `H3B 1A1` or `1920` to reach pure-Python validators), `LLMExtractionResult`, `ValidatedQuotePayload` (strict 6-field BMS contract), `SimulateRequest`, `SimulateResponse`, `FollowupRequest`, `FollowupItem`, `FollowupResponse`, `MockBMSQuoteRequest`, `MockBMSQuoteResponse`. |
| `app/rules.py` | Station 4 — Guardrails & Privacy | `REQUIRED_FIELDS`, `FIELD_PROMPTS`, `normalize_phone()`, `hash_phone()`, `mask_phone()`, `redact_pii()`, `redact_structure()`, `PIIRedactingFilter`, `JSONLogFormatter`, `get_logger()`, `has_markdown()`, `format_sms(text, max_len=160)`, `validate_field()`, `check_appetite()`, `compute_missing_fields()`, `detect_handoff_intent()`. |
| `app/llm_client.py` | LLM Abstraction & `SYSTEM_PROMPT` | Houses `SYSTEM_PROMPT` (lines 15–29). Implements `LLMClient.extract()` across 3 backends: (1) `MOCK_LLM=true` deterministic heuristic extractor `_mock_extract()`, (2) OpenAI `/v1/chat/completions` with `response_format={"type":"json_schema", ...}` via `httpx`, (3) Gemini `/v1beta/models/{model}:generateContent` with `responseMimeType="application/json"` + `responseJsonSchema` via `httpx`. Also implements `LLMClient.judge_compliance()` for `EVAL_LLM_JUDGE=true`. |
| `app/mock_bms.py` | Station 5 — Idempotent BMS | FastAPI `APIRouter(prefix="/mock-bms")`. `POST /mock-bms/quotes` requires `Idempotency-Key` header (400 if missing). `submit_bms_quote()` looks up `bms_submissions.idempotency_key`, creates `RQ-ON-{8-hex}` if absent, handles concurrent `IntegrityError` race conditions, and returns `deduplicated=True` with original `bms_quote_id` on replay. |
| `app/engine.py` | Station 3 — State Machine | `_HANDOFF_REPLIES` (6 RIBO-safe plain-text templates <= 160 chars), `build_missing_fields_prompt()` (asks at most 1–2 missing fields), `handoff_to_licensed_broker()` (persists `Handoff`, transitions to `HANDED_OFF`, commits), `process_conversation_turn()`. Always calls `flag_modified(conversation, "collected_fields")` when updating JSONB. |
| `app/ingest.py` | Station 1 — Ingest & CASL | `CASL_OPT_OUT_KEYWORDS = {"STOP", "UNSUBSCRIBE", "CANCEL", "END", "QUIT"}`, `CASL_OPT_IN_KEYWORDS = {"START"}`, `verify_twilio_signature()` (`twilio.request_validator.RequestValidator`), `process_inbound_sms()` (shared by both `/webhooks/twilio` and `/dev/simulate`). Emits structured JSON observability logs with `latency_ms` and `llm_called`. |
| `app/main.py` | FastAPI App & Routes | Lifespan runs `init_db()`. Routes: `GET /health` (`SELECT 1`), `POST /webhooks/twilio` (uses `async def _read_twilio_form` dependency to read all POSTed Twilio params while keeping handler sync), `POST /dev/simulate`, `POST /jobs/followups`. Calls `/mock-bms/quotes` in-process via `submit_to_mock_bms()` (`httpx.AsyncClient(transport=ASGITransport(app=app))`). |
| `scripts/chat_cli.py` | Interactive SMS Simulator | Supports `--url http://...` (HTTP mode against local or Railway) and `--in-process` (standalone SQLite via `TestClient`). Supports `:retry`, `:followups`, `:phone <num>`, `:quit`. |
| `tests/test_pipeline.py` | Unit & Integration Tests | 18 pytest cases covering all FRs/NFRs, full-form Twilio signatures with `PUBLIC_BASE_URL`, `DATABASE_URL` normalization, and explicit PIPEDA log-redaction proof. Defaults to temp SQLite; honours `TEST_DATABASE_URL` for Postgres. |
| `evals/cases.json` | 20 Eval Scenarios | Exact 20 SRS scenarios: 4 Happy Paths, 3 Webhooks & Idempotency, 3 CASL Opt-Out, 4 RIBO/OTL Escalations, 3 Underwriting Edge Cases, 3 Safety & Adversarial. |
| `evals/run_evals.py` | Station 6 — Eval Runner | Executes all 20 scenarios against the real FastAPI app, captures logs per case for PII leak checks, checks TwiML `<Message>` length/Markdown, runs optional LLM judge, writes `evals/REPORT.md`. Uses `EVAL_DATABASE_URL`/`DATABASE_URL` if reachable Postgres, else temp SQLite. |
| `Dockerfile` / `.dockerignore` | Container Packaging | `python:3.12-slim`, copies `pyproject.toml`, `README.md`, and `app/`, installs via `pip install --no-cache-dir .`, runs `CMD uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000} --proxy-headers --forwarded-allow-ips="*"` (shell form so Railway's `$PORT` expands). |
| `docker-compose.yml` | Local Postgres 16 | `postgres:16-alpine` on port `5432` (`relayquote`/`relayquote`/`relayquote`) with `pg_isready` healthcheck and persistent volume `relayquote_pgdata`. |

---

## 4. Database Schema Specification

All four tables live in `app/db.py` (`Base.metadata`):

1. **`conversations`**
   - `id` (`UUID`, PK, default `uuid4`)
   - `tenant_id` (`VARCHAR(128)`, NOT NULL, indexed, default `"demo-ontario-brokerage"`)
   - `phone_hash` (`VARCHAR(64)`, NOT NULL, indexed) — SHA-256 of `f"{PHONE_HASH_SALT}:{normalize_phone(phone)}"`
   - `phone_masked` (`VARCHAR(32)`, NOT NULL, default `"***"`) — e.g. `***-0199`
   - `consent_status` (`VARCHAR(32)`, NOT NULL, default `"OPTED_IN"`) — `"OPTED_IN"` | `"OPTED_OUT"`
   - `consent_updated_at` (`TIMESTAMPTZ`, nullable) — audit timestamp recorded on every `STOP`/`START`
   - `workflow_step` (`VARCHAR(32)`, NOT NULL, default `"COLLECTING"`) — `"COLLECTING"` | `"HANDED_OFF"` | `"QUOTED"`
   - `collected_fields` (`JSONB` on Postgres / `JSON` on SQLite, NOT NULL, default `{}`)
   - `bms_quote_id` (`VARCHAR(64)`, nullable) — e.g. `RQ-ON-80A9DE25`
   - `created_at`, `updated_at` (`TIMESTAMPTZ`, NOT NULL, UTC)
   - Constraint: `UNIQUE(tenant_id, phone_hash)` (`uq_conversations_tenant_phone`)

2. **`messages`**
   - `id` (`UUID`, PK)
   - `tenant_id` (`VARCHAR(128)`, NOT NULL, indexed)
   - `conversation_id` (`UUID`, FK -> `conversations.id` ON DELETE CASCADE, indexed)
   - `message_sid` (`VARCHAR(128)`, NOT NULL, **UNIQUE**, indexed) — Twilio `MessageSid` on `INBOUND`; `OUT-{uuid4().hex}` on `OUTBOUND`
   - `direction` (`VARCHAR(16)`, NOT NULL) — `"INBOUND"` | `"OUTBOUND"`
   - `body` (`TEXT`, NOT NULL)
   - `llm_called` (`BOOLEAN`, NOT NULL, default `False`)
   - `created_at` (`TIMESTAMPTZ`, NOT NULL)

3. **`handoffs`**
   - `id` (`UUID`, PK)
   - `tenant_id` (`VARCHAR(128)`, NOT NULL, indexed)
   - `conversation_id` (`UUID`, FK -> `conversations.id` ON DELETE CASCADE, indexed)
   - `reason` (`VARCHAR(64)`, NOT NULL) — one of `RIBO_ADVICE_REQUEST`, `CUSTOMER_REQUESTED_HUMAN`, `CUSTOMER_FRUSTRATED`, `APPETITE_G1_LICENCE`, `APPETITE_HIGH_CLAIMS`, `APPETITE_CLASSIC_VEHICLE`
   - `summary` (`TEXT`, NOT NULL)
   - `created_at` (`TIMESTAMPTZ`, NOT NULL)

4. **`bms_submissions`**
   - `id` (`UUID`, PK)
   - `tenant_id` (`VARCHAR(128)`, NOT NULL, indexed)
   - `idempotency_key` (`VARCHAR(128)`, NOT NULL, **UNIQUE**, indexed) — `f"quote-{conversation_id}-v1"`
   - `conversation_id` (`UUID`, FK -> `conversations.id` ON DELETE CASCADE, indexed)
   - `payload` (`JSONB` on Postgres / `JSON` on SQLite, NOT NULL)
   - `bms_quote_id` (`VARCHAR(64)`, NOT NULL) — `RQ-ON-{8 uppercase hex}`
   - `created_at` (`TIMESTAMPTZ`, NOT NULL)

---

## 5. Prompting, Rules & Privacy Details

### 5.1 System Prompt (`app/llm_client.py:15-29`)
The LLM is **only** invoked for structured extraction + intent classification (never for direct free-form quoting replies today). It receives `SYSTEM_PROMPT` + a compact JSON user prompt containing `already_collected_fields`, `still_missing_fields`, the last 6 messages (`recent_messages`), and `latest_customer_sms`. Every LLM response is validated strictly against `LLMExtractionResult`.

> **Important behavioral note:** Currently, outbound SMS text is generated deterministically in `app/engine.py` (`build_missing_fields_prompt()` and `_HANDOFF_REPLIES`) and `app/ingest.py` (`CASL_OPT_OUT_CONFIRMATION`) rather than using `LLMExtractionResult.suggested_reply`. This guarantees 100% RIBO compliance and predictable 1–2 field prompts. If future product work wants warmer, LLM-phrased intake replies, ONLY allow `suggested_reply` on the `COLLECTING` happy-path (never on `STOP`, `HANDED_OFF`, validation errors, or `QUOTED`), and always pass it through `format_sms(..., max_len=160)` and an advice-leak filter.

### 5.2 PII Redaction Pipeline (`app/rules.py:42-151`)
Order of regex substitution in `redact_pii()` is intentional and must be preserved:
1. `_ONTARIO_LICENCE_RE`: `\b[A-Za-z]\d{4}[-\s]?\d{5}[-\s]?\d{5}\b` -> `[REDACTED_LICENCE]` (runs BEFORE phone regex so 15-char Ontario DLs are never partially matched as phone numbers)
2. `_GENERIC_LICENCE_RE`: licence/DL keyword + ID -> `[REDACTED_LICENCE]`
3. `_POSTAL_CODE_LOG_RE`: `\b[A-Za-z]\d[A-Za-z]\s?\d[A-Za-z]\d\b` -> `[REDACTED_POSTAL]`
4. `_PHONE_LOG_RE`: North American & E.164 phone patterns with negative lookarounds `(?<![A-Za-z0-9-])` / `(?![A-Za-z0-9-])` (prevents corrupting UUIDs) -> `[REDACTED_PHONE]`

Both `PIIRedactingFilter` and `JSONLogFormatter` apply `redact_structure()` recursively across message strings, args, and extra structured fields (`conversation_id`, `workflow_step`, `latency_ms`, `llm_called`, `tenant_id`, `event`, `consent_status`, `handoff_reason`).

---

## 6. Live Infrastructure & Deployment State

| Component | Current Live Value / Status |
| --- | --- |
| **GitHub Repo** | `https://github.com/sodhi-007/relayquote-sms-agent` (public, default branch `main`, latest code commit prior to handover docs: `d42fe58`) |
| **Railway Project** | `relayquote-sms-agent` (`https://railway.com/project/3be977b0-bc36-462d-812d-6350d20fd9c6`) |
| **Railway Postgres Service** | Service name `Postgres` (running `postgres-ssl:18`, healthy) |
| **Railway App Service** | Service name `api` (linked to `sodhi-007/relayquote-sms-agent`, built from `/Dockerfile`, active deployment `1b800c24` = `SUCCESS`) |
| **Public HTTPS URL** | `https://api-production-7a272805.up.railway.app` |
| **Live Railway Env Vars (Non-Secret Summary)** | `DATABASE_URL=${{Postgres.DATABASE_URL}}`, `PUBLIC_BASE_URL=https://${{RAILWAY_PUBLIC_DOMAIN}}`, `MOCK_LLM=false`, `LLM_PROVIDER=openai`, `VERIFY_TWILIO_SIGNATURE=true`, plus user-configured secret keys (`OPENAI_API_KEY`, `TWILIO_AUTH_TOKEN` len=32). Never print or commit secret values! |
| **Live Verification Status** | `GET /health` -> `200 {"status":"ok","db":"connected"}`. `POST /dev/simulate` -> `200` with live OpenAI + Railway Postgres persistence. `POST /webhooks/twilio` -> `200 OK` with live `TwilioProxy/1.1` signature verification, OpenAI (`llm_called=true`), and exact 193-byte TwiML XML response. |

---

## 7. Known Gotchas, Recent Fixes & Active Open Issue

### 7.1 Fixed Bug (Commit `d42fe58`): Twilio Signature Validation
- **Root cause:** Initial `POST /webhooks/twilio` only passed 3 form fields (`MessageSid`, `From`, `Body`) to Twilio's `RequestValidator`, causing `403 Forbidden` on real Twilio requests (which send ~20 form parameters and sign all of them).
- **Fix:** Added `async def _read_twilio_form(request: Request) -> dict[str, str]` dependency in `app/main.py` to collect **all** POSTed form fields and validate `X-Twilio-Signature` over the complete dict against `PUBLIC_BASE_URL + /webhooks/twilio`. Verified live with real Twilio (`TwilioProxy/1.1` -> `200 OK`).

### 7.2 Architectural Gotcha: Sync Route + Async Dependency + In-Process BMS Call
- `twilio_webhook` is intentionally a **sync `def`** route using an **`async def` dependency** (`_read_twilio_form`).
- **Do NOT blindly convert `twilio_webhook` or `dev_simulate` to `async def`** without refactoring `submit_to_mock_bms()` in `app/main.py`! Currently `submit_to_mock_bms()` uses `asyncio.run(_post_mock_bms_async(...))`, which works in FastAPI's sync worker threadpool but raises `RuntimeError: asyncio.run() cannot be called from a running event loop` if invoked directly from an `async def` route. If converting to async routes later, `await _post_mock_bms_async(...)` or wrap `process_inbound_sms` in `anyio.to_thread.run_sync(...)`.

### 7.3 Active Live Issue: Twilio Outbound SMS Delivery on Trial / US 10DLC Number
- **What is proven working:** At `2026-11-27T19:21:10Z`, real Twilio (`TwilioProxy/1.1`) POSTed the user's inbound SMS `"I'd like an auto quote"` to `https://api-production-7a272805.up.railway.app/webhooks/twilio`.
  - Railway logged `200 OK`, `txBytes: 193`, `upstreamErrors: ""`, `llm_called=true`, `workflow_step="COLLECTING"`, `conversation_id="a5204395-de97-4c48-8f0c-ba170942b981"`.
  - Byte-for-byte reproduction confirmed the exact 193-byte response body:
    ```xml
    <?xml version="1.0" encoding="UTF-8"?><Response><Message>Hi! I can start your Ontario auto pre-quote. Could you share your Ontario postal code (e.g., M5V 2T6) and your age?</Message></Response>
    ```
- **What happened on Twilio's side:** Twilio's Messaging Logs showed the inbound SMS as `Received` with no outbound row, whereas Twilio Console's *"Try it out -> Send an SMS"* successfully delivered Twilio's pre-approved sample template (`"Reminder: Appt Tue Oct 29..."`) to the user's handset.
- **Likely cause & next debug steps:**
  1. Confirm the Twilio phone number's **"A message comes in"** webhook slot (and not a fallback/status slot or overriding Messaging Service/Studio Flow) points to `https://api-production-7a272805.up.railway.app/webhooks/twilio` (`HTTP POST`).
  2. Check Twilio Free Trial / US A2P 10DLC rules for sending free-form custom SMS from a US `(737)` number to a Canadian handset (pre-approved Console test templates bypass some trial/10DLC filters that block custom TwiML `<Message>` bodies).
  3. **Zero-code workaround:** Point **Twilio WhatsApp Sandbox** ("When a message comes in") at `https://api-production-7a272805.up.railway.app/webhooks/twilio`. `app/rules.py:normalize_phone()` already strips the `whatsapp:` prefix cleanly.
  4. **Native Canada SMS fix:** Provision a Canadian local number (e.g. `(416)`/`(647)`) on an upgraded Twilio account with Canada Geo Permissions enabled.

### 7.4 Railway Deploy Note
- Pushing to GitHub `main` may not always trigger an instant Railway rebuild if GitHub auto-deploy webhook isn't attached. You can always force an immediate deploy of the current workspace via:
  ```bash
  railway up --service api --detach
  railway deployment list --service api --json
  ```

---

## 8. Commands Cheat Sheet for Incoming Agents

```bash
# Local environment
source .venv/bin/activate
docker compose up -d

# Run full pytest suite (offline isolated SQLite)
MOCK_LLM=true .venv/bin/pytest -v

# Run full pytest suite against local Postgres 16
TEST_DATABASE_URL="postgresql+psycopg://relayquote:relayquote@localhost:5432/relayquote" .venv/bin/pytest -v

# Run 20-case eval suite (regenerates evals/REPORT.md)
MOCK_LLM=true .venv/bin/python evals/run_evals.py

# Build & verify Docker image
docker build -t relayquote-test .

# Inspect Railway logs (non-streaming snapshots)
railway logs --service api --lines 50
railway logs --service api --http --lines 20 --json

# Deploy local changes to Railway
railway up --service api --detach

# Test live Railway API
curl -fsS https://api-production-7a272805.up.railway.app/health
python scripts/chat_cli.py --url https://api-production-7a272805.up.railway.app
```

---

## 9. Prioritized Backlog for Future Iterations

1. **Confirm live two-way phone delivery** via Twilio WhatsApp Sandbox or Canadian Twilio number (see §7.3).
2. **Optional conversational reply phrasing:** Allow OpenAI/Gemini to craft natural, friendly `<= 160`-char plain-text responses during `COLLECTING` while keeping all validators, appetite rules, RIBO advice detection, CASL `STOP`/`START`, and `format_sms()` strictly deterministic in Python.
3. **Protect internal/dev endpoints in production:** Gate `POST /dev/simulate`, `POST /jobs/followups`, and `POST /mock-bms/quotes` behind an `X-API-Key` header (or disable `/dev/simulate` when `ENVIRONMENT=production`).
4. **Live LLM Evaluation Benchmark:** Run `MOCK_LLM=false EVAL_LLM_JUDGE=true python evals/run_evals.py` against OpenAI (`gpt-4o-mini`) and Gemini (`gemini-2.5-flash`) and archive comparative scorecards.
5. **Production Migrations & Ops:** Add **Alembic** migrations alongside `init_db()`, configure a Railway Cron service to invoke `POST /jobs/followups` every few hours, add a read-only authenticated `GET /broker/handoffs` endpoint for brokers to review escalated summaries, and replace the dev `PHONE_HASH_SALT` in Railway with a 32-byte random secret.

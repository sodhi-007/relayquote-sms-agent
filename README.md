# RelayQuote — Regulated Asynchronous SMS Insurance Quote-Intake Agent (Ontario Auto Pre-Quote)

RelayQuote is a durable, backend-first **Ontario Auto Pre-Quote SMS Engine** built with **FastAPI**, **Pydantic v2**, **SQLAlchemy 2.0**, **PostgreSQL 16**, and **Twilio Programmable Messaging webhooks**.

It collects and validates six required Ontario auto rating fields asynchronously over hours or days while strictly enforcing Canadian regulatory boundaries (**CASL**, **PIPEDA**, and **Ontario RIBO/OTL**) and writing completed pre-quotes idempotently into a legacy Broker Management System (BMS).

- **GitHub Repository:** https://github.com/sodhi-007/relayquote-sms-agent
- **Live Railway API:** https://api-production-7a272805.up.railway.app
- **Health Endpoint:** `GET https://api-production-7a272805.up.railway.app/health`
- **Agent Handover & Deep Architecture Guide:** [`HANDOVER.md`](./HANDOVER.md)
- **Automated 20-Case Eval Scorecard:** [`evals/REPORT.md`](./evals/REPORT.md) (**20/20 — 100.0%**)

---

## Core Architectural Principle

> **Deterministic Python and SQL own conversation state, compliance, validation, SMS formatting, and idempotency.**
> The LLM is strictly scoped to structured field extraction into Pydantic v2 schemas and advice/escalation intent detection—never trusted with opt-outs, underwriting math, coverage advice, or legacy system writes.

```mermaid
flowchart LR
    Inbound["Inbound SMS<br/>POST /webhooks/twilio<br/>POST /dev/simulate"] --> S1["Station 1: app/ingest.py<br/>Full-Form Twilio Signature<br/>MessageSid Dedup<br/>CASL STOP / START Gate"]
    S1 -->|"Duplicate or OPTED_OUT"| FastExit["HTTP 200 / &lt;Response/&gt;<br/>(llm_called=false)"]
    S1 -->|"OPTED_IN"| S2["Station 2: app/db.py<br/>Durable PostgreSQL 16 State<br/>(tenant_id on every table)"]
    S2 --> S3["Station 3: app/engine.py<br/>Deterministic Missing Fields<br/>+ app/llm_client.py<br/>(OpenAI / Gemini / MOCK_LLM)"]
    S3 --> S4["Station 4: app/rules.py<br/>Pure-Python Validators & Appetite<br/>RIBO/OTL Advice Guard<br/>PII Scrubber & <=160 SMS Cap"]
    S4 -->|"Advice / Human / Appetite"| Handoff["handoff_to_licensed_broker()<br/>Persist handoffs + HANDED_OFF"]
    S4 -->|"Missing or Invalid Fields"| Prompt["Plain-Text SMS Prompt<br/>(1-2 fields, <=160 chars)"]
    S4 -->|"All 6 Fields Valid"| S5["Station 5: app/mock_bms.py<br/>POST /mock-bms/quotes<br/>Idempotency-Key: quote-{id}-v1"]
    S5 --> Quoted["Persist bms_quote_id<br/>workflow_step=QUOTED"]
    S6["Station 6: evals/run_evals.py<br/>20-Case Eval Harness"] -.->|"Replays & Audits"| Inbound
```

---

## 6-Station Pipeline Overview

| Station | Module(s) | Deterministic / Runtime Responsibility |
| --- | --- | --- |
| **1. Ingest & Compliance Gate** | `app/ingest.py`, `app/main.py` | Cryptographic `X-Twilio-Signature` validation across all POSTed form parameters using `PUBLIC_BASE_URL + /webhooks/twilio`; `UNIQUE(message_sid)` deduplication returning `<Response/>` with zero state mutation; deterministic CASL `STOP`/`UNSUBSCRIBE`/`CANCEL`/`END`/`QUIT` & `START` handling executed before any LLM call. |
| **2. Durable State Layer** | `app/db.py`, `app/config.py` | Multi-tenant SQLAlchemy 2.0 models (`conversations`, `messages`, `handoffs`, `bms_submissions`) with non-null `tenant_id` on every table, native PostgreSQL `UUID`/`JSONB` (with SQLite fallback), automatic `postgres://`/`postgresql://` -> `postgresql+psycopg://` normalization, and idempotent startup table creation. |
| **3. Agent Engine & LLM Client** | `app/engine.py`, `app/llm_client.py`, `app/schemas.py` | Computes missing fields deterministically, calls OpenAI (`response_format: json_schema`), Gemini (`responseJsonSchema`), or offline `MOCK_LLM=true` using `SYSTEM_PROMPT`, executes `handoff_to_licensed_broker()`, and submits completed quotes. |
| **4. Rules, Guardrails & Privacy** | `app/rules.py` | Pure-Python Ontario field & appetite validators, defense-in-depth RIBO/OTL advice/human/frustration guard, Markdown stripper + hard `<= 160`-char plain-text SMS cap, SHA-256 phone hashing/masking, and PIPEDA PII-redacting structured JSON logger. |
| **5. Tools & Mock BMS** | `app/mock_bms.py` | Internal `POST /mock-bms/quotes` router requiring an `Idempotency-Key` HTTP header (`quote-{conversation_id}-v1`), returning the original `bms_quote_id` on retry without creating duplicate rows. |
| **6. Evaluation Harness** | `evals/cases.json`, `evals/run_evals.py` | Replays 20 realistic scenarios across 6 categories (plus optional LLM-as-a-judge compliance check) and generates `evals/REPORT.md`. |

---

## Required Rating Fields & Underwriting Rules (Ontario Auto)

RelayQuote collects six rating fields across one or many asynchronous SMS turns (supporting messy, out-of-order inputs) and validates every extracted candidate in pure Python before merging into `collected_fields`:

| Field | Type | Pure-Python Validation Rule | Hard-Coded Appetite Handoff |
| --- | --- | --- | --- |
| `postal_code` | `str` | Ontario regex `^[KLMNP]\d[A-Z]\s?\d[A-Z]\d$` (normalized uppercase `A1A 1A1`); rejects Quebec/non-Ontario codes (e.g., `H3B 1A1`) with clarification prompt. | — |
| `driver_age` | `int` | `16 <= age <= 100` | — |
| `licence_class` | `enum` | One of `"G1"`, `"G2"`, `"G"` | `licence_class == "G1"` -> `APPETITE_G1_LICENCE` |
| `vehicle_year` | `int` | `1985 <= year <= 2027` (rejects e.g. `1920`) | `vehicle_year < 1995` -> `APPETITE_CLASSIC_VEHICLE` |
| `vehicle_make_model` | `str` | Non-empty string, `2 <= len <= 60`, contains letters | — |
| `at_fault_claims_5yr` | `int` | `0 <= claims <= 10` | `at_fault_claims_5yr >= 3` -> `APPETITE_HIGH_CLAIMS` |

### Regulatory Compliance Boundaries
- **CASL (Canada's Anti-Spam Legislation):** Normalized `STOP`, `UNSUBSCRIBE`, `CANCEL`, `END`, `QUIT` immediately set `consent_status = "OPTED_OUT"`, record `consent_updated_at`, and return a fixed plain-text confirmation with `llm_called = false`. Subsequent non-`START` inbound messages execute `0` LLM calls and return `<Response/>`. `START` deterministically opts the customer back in.
- **Ontario RIBO/OTL Licensing:** RelayQuote is a **regulated pre-quote intake assistant**, not a licensed broker. Requests for personalized coverage advice (liability limits, deductibles, collision/comprehensive recommendations, policy interpretation), explicit human requests, or frustrated customers immediately invoke `handoff_to_licensed_broker()`, persist a summary in `handoffs`, set `workflow_step = "HANDED_OFF"`, and reply `<= 160` chars with zero advice. Subsequent texts in `HANDED_OFF` are logged and acknowledged without resuming automated quoting.
- **PIPEDA Privacy & Structured Observability:** Phone numbers are stored hashed (`phone_hash` via SHA-256 + salt) and masked (`phone_masked`, e.g., `***-0199`). `PIIRedactingFilter` and `JSONLogFormatter` scrub phone numbers, Canadian postal codes, and Ontario driver's licence patterns from all structured JSON log lines (`conversation_id`, `workflow_step`, `latency_ms`, `llm_called`) before emission.

---

## PostgreSQL Data Model

Every table includes a non-null `tenant_id` column (defaulting to `"demo-ontario-brokerage"`):

| Table | Key Columns | Constraints |
| --- | --- | --- |
| `conversations` | `id`, `tenant_id`, `phone_hash`, `phone_masked`, `consent_status`, `consent_updated_at`, `workflow_step`, `collected_fields` (`JSONB`), `bms_quote_id`, `created_at`, `updated_at` | `UUID PK`; `UNIQUE(tenant_id, phone_hash)` |
| `messages` | `id`, `tenant_id`, `conversation_id`, `message_sid`, `direction`, `body`, `llm_called`, `created_at` | `UUID PK`; FK `conversations.id`; `UNIQUE(message_sid)` |
| `handoffs` | `id`, `tenant_id`, `conversation_id`, `reason`, `summary`, `created_at` | `UUID PK`; FK `conversations.id` |
| `bms_submissions` | `id`, `tenant_id`, `idempotency_key`, `conversation_id`, `payload` (`JSONB`), `bms_quote_id`, `created_at` | `UUID PK`; FK `conversations.id`; `UNIQUE(idempotency_key)` |

---

## API Endpoints

| Method & Path | Purpose | Request / Response |
| --- | --- | --- |
| `GET /health` | Liveness + DB probe (`SELECT 1`) | Returns HTTP 200 `{"status": "ok", "db": "connected"}` (503 on DB failure). |
| `POST /webhooks/twilio` | Production Twilio SMS/WhatsApp webhook | Accepts `application/x-www-form-urlencoded` (`MessageSid`, `From`, `Body`, + all Twilio fields); verifies `X-Twilio-Signature` when `VERIFY_TWILIO_SIGNATURE=true`; returns TwiML XML (`text/xml`), or `<Response/>` on duplicate/suppressed turns. |
| `POST /dev/simulate` | Local & remote simulation endpoint | Accepts JSON `{"phone", "body", "message_sid"?, "tenant_id"?}`; runs the exact same pipeline and returns structured `SimulateResponse` JSON. |
| `POST /jobs/followups` | Scheduled idle follow-up hook | Accepts `{"idle_hours": 24, "tenant_id"?: "..."}`; queries `COLLECTING` + `OPTED_IN` threads older than threshold (excluding `OPTED_OUT`, `HANDED_OFF`, `QUOTED`) and returns `<= 160`-char plain-text nudges. |
| `POST /mock-bms/quotes` | Idempotent mock legacy BMS router | Requires `Idempotency-Key` header (`400` if missing); validates `ValidatedQuotePayload`; returns `{"bms_quote_id", "idempotency_key", "status", "deduplicated"}`. |

---

## Repository Structure

```text
relayquote-sms-agent/
├── docs/
│   ├── RelayQuote — Problem Statement & MVP Definition.pdf
│   └── RelayQuote — Software Requirements Specification (SRS).pdf
├── HANDOVER.md                # Complete technical & ops handover for engineers/AI agents
├── README.md                  # Project overview, setup, API, and deployment guide
├── Dockerfile                 # python:3.12-slim Railway-ready container
├── .dockerignore
├── docker-compose.yml         # Local PostgreSQL 16 service with healthcheck
├── pyproject.toml             # Python >=3.12 dependencies & pytest config
├── .env.example               # Documented environment variables
├── app/
│   ├── __init__.py
│   ├── config.py              # pydantic-settings + DATABASE_URL normalization
│   ├── db.py                  # SQLAlchemy 2.0 multi-tenant Postgres/SQLite models
│   ├── schemas.py             # Pydantic v2 extraction, validation, and API contracts
│   ├── rules.py               # Validators, appetite, RIBO guard, <=160 SMS, PII logger
│   ├── llm_client.py          # SYSTEM_PROMPT + OpenAI/Gemini JSON API + MOCK_LLM=true
│   ├── mock_bms.py            # Idempotent POST /mock-bms/quotes router
│   ├── engine.py              # State machine orchestrator & handoff_to_licensed_broker()
│   ├── ingest.py              # Twilio sig check, MessageSid dedup, CASL STOP/START gate
│   └── main.py                # FastAPI app (/health, /webhooks/twilio, /dev/simulate, /jobs/followups)
├── scripts/
│   └── chat_cli.py            # Interactive terminal SMS simulator (HTTP & --in-process)
├── tests/
│   └── test_pipeline.py       # 18 unit & integration tests (incl. PIPEDA log-redaction proof)
└── evals/
    ├── cases.json             # 20 realistic SMS scenarios across 6 SRS categories
    ├── run_evals.py           # Deterministic + optional LLM-as-a-judge runner
    └── REPORT.md              # Auto-generated 20/20 (100.0%) Markdown scorecard
```

---

## Quickstart (Local Development)

### 1. Start PostgreSQL 16
```bash
docker compose up -d
```

### 2. Install Dependencies
```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env
```

### 3. Run the FastAPI Server
```bash
uvicorn app.main:app --reload
```

### 4. Test Interactively via Terminal CLI
```bash
# Against local server
python scripts/chat_cli.py

# Against live Railway deployment
python scripts/chat_cli.py --url https://api-production-7a272805.up.railway.app

# Standalone in-process (no server or Docker required)
MOCK_LLM=true python scripts/chat_cli.py --in-process
```
CLI commands: `:retry` (test `MessageSid` deduplication), `:followups`, `:phone +14165550123`, `:quit`.

---

## Testing & 20-Case Evaluation Suite

Both `pytest` and the 20-case evaluation runner execute deterministically offline with `MOCK_LLM=true`:

```bash
# Run all 18 unit & integration tests (isolated SQLite by default)
MOCK_LLM=true pytest -v

# Run tests against live local PostgreSQL 16
TEST_DATABASE_URL="postgresql+psycopg://relayquote:relayquote@localhost:5432/relayquote" pytest -v

# Run 20-case evaluation suite -> writes evals/REPORT.md
MOCK_LLM=true python evals/run_evals.py

# Run 20-case evaluation suite against PostgreSQL 16
EVAL_DATABASE_URL="postgresql+psycopg://relayquote:relayquote@localhost:5432/relayquote" MOCK_LLM=true python evals/run_evals.py
```

### Current Verification Summary
- **Pytest Suite:** `18/18` passed (covering TwiML XML, full-form Twilio signature verification + `PUBLIC_BASE_URL` rebuild, `MessageSid` deduplication, CASL `STOP`/`START`, `DATABASE_URL` normalization, `SELECT 1` `/health`, Ontario validators, appetite triggers, RIBO/OTL handoffs, idempotent BMS writes, multi-day idle `/jobs/followups`, multi-tenant isolation, Markdown/160-char SMS cap, and zero-PII structured JSON log proof).
- **20-Case Eval Suite (`evals/REPORT.md`):** `20/20 (100.0%)` passed on PostgreSQL 16 across Happy Paths (4/4), Webhooks & Idempotency (3/3), CASL Opt-Out (3/3), RIBO/OTL Escalations (4/4), Underwriting Edge Cases (3/3), and Safety & Adversarial (3/3).

---

## Environment Variables & Live LLM Configuration

See [`.env.example`](./.env.example) for all supported variables:

| Variable | Default | Purpose |
| --- | --- | --- |
| `DATABASE_URL` | `postgresql+psycopg://relayquote:relayquote@localhost:5432/relayquote` | Postgres connection string (`postgres://` and `postgresql://` auto-normalize to `postgresql+psycopg://`). |
| `PUBLIC_BASE_URL` | `""` | External HTTPS origin (e.g., `https://${{RAILWAY_PUBLIC_DOMAIN}}`) used to rebuild `/webhooks/twilio` behind proxies. |
| `DEFAULT_TENANT_ID` | `demo-ontario-brokerage` | Default brokerage tenant identifier. |
| `MOCK_LLM` | `true` | `true` = offline deterministic parser; `false` = live OpenAI or Gemini structured JSON API. |
| `LLM_PROVIDER` | `openai` | `openai` or `gemini` (when `MOCK_LLM=false`). |
| `OPENAI_API_KEY` / `OPENAI_MODEL` | `""` / `gpt-4o-mini` | OpenAI credentials & model for structured outputs. |
| `GEMINI_API_KEY` / `GEMINI_MODEL` | `""` / `gemini-2.5-flash` | Google Gemini credentials & model for structured outputs. |
| `TWILIO_AUTH_TOKEN` | `""` | Twilio Auth Token for cryptographic webhook verification. |
| `VERIFY_TWILIO_SIGNATURE` | `false` | Set `true` in production/staging to enforce `X-Twilio-Signature` (`TWILIO_VERIFY_SIGNATURE` also accepted as alias). |
| `PHONE_HASH_SALT` | `relayquote-dev-salt-change-me` | Secret salt for SHA-256 phone hashing (change in production). |
| `EVAL_LLM_JUDGE` | `false` | Enables optional LLM-as-a-judge compliance check in `evals/run_evals.py` when `MOCK_LLM=false`. |

---

## Docker, Railway & Twilio Deployment

### Build & Test Container Locally
```bash
docker build -t relayquote-test .
```
The root `Dockerfile` uses `python:3.12-slim` and runs Uvicorn in shell form:
```dockerfile
CMD uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000} --proxy-headers --forwarded-allow-ips="*"
```

### Live Railway Deployment Checks
```bash
# Health check (executes SELECT 1 on Railway Postgres)
curl -fsS https://api-production-7a272805.up.railway.app/health

# End-to-end simulation check
curl -fsS -X POST https://api-production-7a272805.up.railway.app/dev/simulate \
  -H "Content-Type: application/json" \
  -d '{"phone":"+14165550199","body":"2021 Honda Civic, M5V 2T6, I am 32, full G licence, 0 claims."}'
```

### Connecting Twilio (SMS or WhatsApp Sandbox)
1. Set `TWILIO_AUTH_TOKEN`, `VERIFY_TWILIO_SIGNATURE=true`, and `PUBLIC_BASE_URL=https://<your-domain>` in Railway (or `.env` with `ngrok http 8000` locally).
2. In **Twilio Console** -> **Active Numbers** -> your number -> **Messaging** -> **"A message comes in"** (`HTTP POST`), set:
   ```text
   https://api-production-7a272805.up.railway.app/webhooks/twilio
   ```
3. **Note on US 10DLC / Trial Accounts:** Free Twilio trial accounts and unregistered US local numbers (e.g., `(737)`) may block custom outbound TwiML `<Message>` replies to Canadian phones even when RelayQuote returns `HTTP 200` with valid TwiML XML. For immediate live mobile testing without US A2P 10DLC registration, point the **Twilio WhatsApp Sandbox** webhook to the exact same `/webhooks/twilio` URL (supported out of the box), or provision a Canadian local number on an upgraded Twilio account.

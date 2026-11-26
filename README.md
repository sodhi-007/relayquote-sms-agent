# RelayQuote — Regulated Asynchronous SMS Insurance Quote-Intake Agent (MVP)

RelayQuote is a durable, backend-first **Ontario Auto Pre-Quote SMS Engine** built with **FastAPI**, **Pydantic v2**, **SQLAlchemy 2.0**, **PostgreSQL 16**, and **Twilio webhooks**.

It collects and validates six required Ontario auto rating fields asynchronously over days while enforcing Canadian regulatory compliance (**CASL**, **PIPEDA**, **Ontario RIBO/OTL**) and idempotent writes into a legacy Broker Management System (BMS).

---

## Architecture (6-Station Pipeline)

Deterministic Python and SQL own conversation state, `MessageSid` deduplication, CASL `STOP`/`START` consent gates, Ontario underwriting & appetite rules, RIBO/OTL advice-scope limits, PIPEDA PII log redaction, `<= 160`-character plain-text SMS enforcement, and `Idempotency-Key` BMS writes. The LLM is strictly scoped to structured field extraction and advice/escalation intent detection.

| Station | Module | Responsibility |
| --- | --- | --- |
| **1. Ingest & Compliance Gate** | `app/ingest.py` | Twilio signature verification, `UNIQUE(message_sid)` deduplication, deterministic CASL `STOP`/`START` gate (`0` LLM calls on opt-out). |
| **2. Durable State Layer** | `app/db.py` | Multi-tenant PostgreSQL 16 tables (`conversations`, `messages`, `handoffs`, `bms_submissions`) with `tenant_id` on every table. |
| **3. Agent Engine** | `app/engine.py`, `app/llm_client.py`, `app/schemas.py` | Deterministic missing-field progression, Pydantic v2 structured extraction (OpenAI, Gemini, or `MOCK_LLM=true`), `handoff_to_licensed_broker` tool. |
| **4. Rules, Guardrails & Privacy** | `app/rules.py` | Pure-Python Ontario field & appetite validators, RIBO/OTL advice guard, `<= 160`-char plain-text SMS formatter, and PIPEDA PII-redacting JSON logger. |
| **5. Tools & Integrations** | `app/mock_bms.py` | Internal `POST /mock-bms/quotes` router requiring `Idempotency-Key: quote-{conversation_id}-v1`. |
| **6. Evaluation Harness** | `evals/cases.json`, `evals/run_evals.py` | 20-case automated scenario runner generating `evals/REPORT.md`. |

---

## Quickstart

### 1. Start PostgreSQL 16

```bash
docker compose up -d
```

### 2. Create Virtual Environment & Install Dependencies

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env
```

### 3. Run the API Server

```bash
uvicorn app.main:app --reload
```

Available endpoints:
- `GET /health` — liveness check
- `POST /webhooks/twilio` — Twilio SMS webhook (`application/x-www-form-urlencoded` -> TwiML `text/xml`)
- `POST /dev/simulate` — local JSON simulation endpoint executing the identical pipeline
- `POST /jobs/followups` — scheduled follow-up sweep for idle `COLLECTING` & `OPTED_IN` threads
- `POST /mock-bms/quotes` — idempotent mock BMS quote submission (`Idempotency-Key` header required)

---

## Interactive Terminal SMS Simulator

Talk to the running server:

```bash
python scripts/chat_cli.py
```

Or run standalone in-process (no separate server or Docker needed):

```bash
python scripts/chat_cli.py --in-process
```

Supported CLI commands: `:retry` (test `MessageSid` deduplication), `:followups`, `:phone +14165550123`, `:quit`.

---

## Running Tests & 20-Case Evaluation Suite

Both `pytest` and the 20-case evaluation suite work offline out of the box with `MOCK_LLM=true`:

```bash
# Unit & integration tests (including PIPEDA PII log-redaction proof)
pytest -v

# 20-case automated evaluation suite -> generates evals/REPORT.md
MOCK_LLM=true python evals/run_evals.py
```

To run against a live PostgreSQL database during tests/evals:

```bash
TEST_DATABASE_URL="postgresql+psycopg://relayquote:relayquote@localhost:5432/relayquote" pytest -v
EVAL_DATABASE_URL="postgresql+psycopg://relayquote:relayquote@localhost:5432/relayquote" MOCK_LLM=true python evals/run_evals.py
```

---

## Enabling Real OpenAI or Gemini APIs

Update `.env`:

```env
# OpenAI
MOCK_LLM=false
LLM_PROVIDER=openai
OPENAI_API_KEY=sk-...
OPENAI_MODEL=gpt-4o-mini

# Or Google Gemini
# MOCK_LLM=false
# LLM_PROVIDER=gemini
# GEMINI_API_KEY=...
# GEMINI_MODEL=gemini-2.5-flash

# Optional LLM-as-a-judge during evals/run_evals.py
EVAL_LLM_JUDGE=true
```

---

## Connecting a Real Twilio Sandbox Webhook via ngrok

1. Start PostgreSQL and the FastAPI server:
   ```bash
   docker compose up -d
   uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload
   ```
2. Expose port `8000` over HTTPS with ngrok:
   ```bash
   ngrok http 8000
   ```
3. In `.env`, enable cryptographic Twilio signature verification:
   ```env
   TWILIO_AUTH_TOKEN=your_twilio_auth_token
   VERIFY_TWILIO_SIGNATURE=true
   PUBLIC_BASE_URL=https://<your-ngrok-subdomain>.ngrok-free.app
   ```
4. In the **Twilio Console** (Messaging -> Try it out / Phone Numbers -> Active Numbers), set **"A message comes in"** webhook to:
   ```text
   https://<your-ngrok-subdomain>.ngrok-free.app/webhooks/twilio   (HTTP POST)
   ```
5. Send an SMS to your Twilio number to test live TwiML replies, `STOP`/`START` CASL opt-out, RIBO advice handoffs, and durable multi-day resume.

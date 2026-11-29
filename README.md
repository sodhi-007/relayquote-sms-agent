# Angad AI Services — SMS Client Intake, RAG Discovery & Automated Quoting Pipeline

A durable, backend-first **AI Enablement Client Intake & Automated Quoting Engine** built with **FastAPI**, **Pydantic v2**, **SQLAlchemy 2.0**, **PostgreSQL 16**, and **Twilio SMS / WhatsApp webhooks**.

Prospects text in over SMS/WhatsApp, get classified into an **Individual / Small Team (`<=10` users)** or **Organization (`>10` users)** track, complete a mobile-friendly tokenized requirements form, undergo local TF-IDF RAG + structured LLM use-case analysis and concise SMS sizing clarifications, and receive a **100% deterministically computed itemized quote** backed by `knowledge_base/tech_stack_pricing.yaml`.

- **GitHub Repository:** https://github.com/sodhi-007/relayquote-sms-agent
- **Live Railway API:** https://api-production-7a272805.up.railway.app
- **Automated Eval Scorecard:** [`evals/REPORT.md`](./evals/REPORT.md)

---

## Core Architecture

> **Deterministic Python and SQL own conversation state, CASL opt-outs, `MessageSid` deduplication, PII redaction, SMS formatting, and every dollar calculation.**
> The LLM is strictly scoped to structured Pydantic v2 classification, use-case selection from the catalog, and sizing clarification—never dollar arithmetic.

```mermaid
stateDiagram-v2
    [*] --> INITIAL_CONTACT: First inbound SMS ("Hello")
    INITIAL_CONTACT --> CLASSIFYING: Welcome + BACKGROUND_URL + team size prompt
    CLASSIFYING --> AWAITING_REQ_FORM: Individual (<=10) or Org (>10) + /req/{type}/{token}

    AWAITING_REQ_FORM --> CLARIFYING: POST /req/individual/{token} -> RAG + LLM -> 1-3 clarifying Qs
    AWAITING_REQ_FORM --> USE_CASE_SELECTION: POST /req/org/{token} -> RAG + LLM -> numbered shortlist

    USE_CASE_SELECTION --> CLARIFYING: User confirms use-case numbers -> 2nd LLM pass -> clarifying Qs
    CLARIFYING --> QUOTED: 1-3 sizing turns -> Deterministic pricing_engine.py -> /quote/{token}

    CLASSIFYING --> HANDED_OFF: Ask for Angad / human or frustrated
    AWAITING_REQ_FORM --> HANDED_OFF: Ask for Angad / human or frustrated
    USE_CASE_SELECTION --> HANDED_OFF: Ask for Angad / human or frustrated
    CLARIFYING --> HANDED_OFF: Ask for Angad / human or frustrated
    QUOTED --> HANDED_OFF: Ask for Angad / human or frustrated
```

---

## Key Capabilities & Guardrails

- **Preserved Production Ingest (`app/ingest.py`, `app/main.py`):**
  - Full-form cryptographic `X-Twilio-Signature` validation rebuilt from `PUBLIC_BASE_URL + /webhooks/twilio` (`VERIFY_TWILIO_SIGNATURE=true`).
  - `UNIQUE(messages.message_sid)` webhook deduplication returning HTTP 200 `<Response/>` with zero state mutation.
  - Deterministic CASL `STOP`/`UNSUBSCRIBE`/`CANCEL`/`END`/`QUIT` and `START` gate (`0` LLM calls when `OPTED_OUT`).
  - Sync `def` webhook/simulate routes with `async def _read_twilio_form` dependency.
- **RAG + Deterministic Pricing (`app/rag_analyzer.py`, `app/pricing_engine.py`):**
  - `knowledge_base/use_cases.json`: 12 AI enablement use cases ranked via zero-ML-dependency TF-IDF + tag overlap scoring.
  - `knowledge_base/tech_stack_pricing.yaml`: Pure-Python unit pricing for LLM APIs (fast/frontier), hosting/Postgres+pgvector tiers, Twilio SMS/A2P, OCR/TTS/webhook APIs, private LLM hosting, and Angad AI Services build/retainer fees.
- **Mobile-Friendly Web Forms & Itemized Quotes (`app/web_forms.py`):**
  - `GET` / `POST /req/individual/{token}` and `GET` / `POST /req/org/{token}` (accepts both HTML form POSTs and JSON).
  - Proactive outbound Twilio REST SMS on form submission when `TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN`, and `TWILIO_FROM_NUMBER` are configured (using Fernet-encrypted `phone_encrypted`, never logged); otherwise instructs user to text `"DONE"` for TwiML handoff.
  - `GET /quote/{token}` (itemized HTML quote) and `GET /quote/{token}.json` (structured JSON).
- **Performance, Privacy & SMS Hygiene (`app/llm_client.py`, `app/rules.py`):**
  - Pooled module-level `httpx.Client` across OpenAI and Gemini structured JSON calls (plus deterministic offline `MOCK_LLM=true`).
  - PIPEDA PII-redacting structured JSON logs scrubbing phones, emails, postal codes, licence strings, and Fernet ciphertexts; `whatsapp:` phone prefix normalization.
  - Plain-text Markdown stripping with `<= 160` chars for normal turns and `<= 320` chars only when a URL is included.

---

## Repository Structure

```text
relayquote-sms-agent/
├── knowledge_base/
│   ├── use_cases.json             # 12 AI enablement use cases with tags, complexity & components
│   └── tech_stack_pricing.yaml    # Deterministic unit costs & Angad AI Services fee tables
├── app/
│   ├── config.py                  # pydantic-settings + DATABASE_URL normalization
│   ├── db.py                      # Multi-tenant SQLAlchemy 2.0 models + idempotent column migration
│   ├── schemas.py                 # Pydantic v2 contracts for forms, LLM outputs, pricing & APIs
│   ├── rules.py                   # Phone norm/hash/mask/Fernet, PII logger, 160/320 SMS, handoff rules
│   ├── llm_client.py              # Pooled httpx.Client + OpenAI / Gemini / MOCK_LLM=true
│   ├── rag_analyzer.py            # Pure-Python TF-IDF + tag retrieval & LLM requirements analyzer
│   ├── pricing_engine.py          # Pure-Python deterministic cost calculator (zero LLM math)
│   ├── engine.py                  # 7-state orchestrator & handoff_to_human()
│   ├── ingest.py                  # Twilio signature, MessageSid dedup, CASL gate, proactive REST SMS
│   ├── web_forms.py               # /req/individual/{token}, /req/org/{token}, /quote/{token}[.json]
│   └── main.py                    # FastAPI app (/health, /webhooks/twilio, /dev/simulate, /jobs/followups)
├── scripts/
│   └── chat_cli.py                # Interactive terminal simulator with :submit and :quote helpers
├── tests/
│   └── test_pipeline.py           # Full Individual/Org E2E, pricing math, CASL, Twilio & PIPEDA tests
├── evals/
│   ├── cases.json                 # 18 automated end-to-end scenarios
│   ├── run_evals.py               # Deterministic + optional LLM-as-a-judge runner
│   └── REPORT.md                  # Auto-generated scorecard
├── Dockerfile                     # python:3.12-slim container (no railway.json / railway.toml)
├── docker-compose.yml             # Local PostgreSQL 16
└── pyproject.toml
```

---

## Quickstart & Verification

```bash
# 1. Start PostgreSQL 16 (optional for local dev; tests fall back cleanly to isolated SQLite)
docker compose up -d

# 2. Install dependencies
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env

# 3. Run unit & integration tests (offline MOCK_LLM=true)
MOCK_LLM=true pytest -v

# 4. Run 18-case evaluation harness -> writes evals/REPORT.md
MOCK_LLM=true python evals/run_evals.py

# 5. Start API server & test interactively via CLI
uvicorn app.main:app --reload
# In a second terminal:
python scripts/chat_cli.py
# Or standalone in-process (no server needed):
MOCK_LLM=true python scripts/chat_cli.py --in-process
```

### Key Environment Variables (`.env.example`)
| Variable | Purpose |
| --- | --- |
| `DATABASE_URL` | Postgres URL (`postgres://` and `postgresql://` auto-normalize to `postgresql+psycopg://`). |
| `DEFAULT_TENANT_ID` | Defaults to `angad-ai-services`. |
| `PUBLIC_BASE_URL` | External HTTPS origin (e.g., `https://${{RAILWAY_PUBLIC_DOMAIN}}`) for form/quote URLs & Twilio signature rebuild. |
| `BACKGROUND_URL` | Link to Angad's background/bio included in the welcome SMS. |
| `MOCK_LLM` / `LLM_PROVIDER` | `true` for offline deterministic mode; `false` with `openai` or `gemini` API keys. |
| `VERIFY_TWILIO_SIGNATURE` | Set `true` in production with `TWILIO_AUTH_TOKEN`. |
| `TWILIO_ACCOUNT_SID` / `TWILIO_FROM_NUMBER` | Optional; when set with `TWILIO_AUTH_TOKEN`, form submission sends proactive outbound REST SMS automatically. |
| `PHONE_HASH_SALT` / `PHONE_ENCRYPTION_KEY` | PIPEDA hashing salt and Fernet key for encrypted phone storage (never logged). |

### Docker Build
```bash
docker build -t angad-ai-services-test .
```

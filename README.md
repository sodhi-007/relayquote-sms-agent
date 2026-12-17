# Angad AI Services — WhatsApp & SMS Client Intake, RAG Discovery & Automated Quoting Pipeline

A durable, backend-first **AI Enablement Client Intake & Automated Quoting Engine** built with **FastAPI**, **Pydantic v2**, **SQLAlchemy 2.0**, **PostgreSQL 16**, the **Meta WhatsApp Cloud API**, and optional **Twilio SMS / WhatsApp webhooks**.

Prospects message in over WhatsApp (Meta Cloud API), the live web chat, or Twilio SMS, get classified into an **Individual / Small Team (`<=10` users)** or **Organization (`>10` users)** track, complete a mobile-friendly tokenized requirements form, undergo local TF-IDF RAG + structured LLM use-case analysis and concise SMS sizing clarifications, and receive a **100% deterministically computed itemized quote** backed by `knowledge_base/tech_stack_pricing.yaml`.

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
  - After form submission, an optional Twilio REST message uses the addresses from the signed inbound webhook. Replying `DONE` in the original chat retrieves the current prompt, including after a delivery failure.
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
│   ├── ingest.py                  # Shared intake: MessageSid dedup, CASL gate, channel-aware proactive sends
│   ├── whatsapp_cloud.py          # Meta Cloud API: verify handshake, X-Hub-Signature-256, parsing, Graph sends
│   ├── web_forms.py               # /req/individual/{token}, /req/org/{token}, /quote/{token}[.json]
│   └── main.py                    # FastAPI app (/health, /webhooks/whatsapp, /webhooks/twilio, /dev/simulate, /jobs/followups)
├── scripts/
│   └── chat_cli.py                # Interactive terminal simulator with :submit and :quote helpers
├── tests/
│   ├── test_pipeline.py           # Full Individual/Org E2E, pricing math, CASL, Twilio & PIPEDA tests
│   ├── test_prompt_replay.py      # DONE replays the current prompt without advancing state
│   └── test_whatsapp_cloud.py     # Meta handshake, signatures, dedup, BSUID users, STOP, form follow-ups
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

### Try the conversation on your phone

Open the [live web chat](https://api-production-7a272805.up.railway.app/chat), send `Hello`, and answer the team-size question. Open the form link, submit the form, then return to the same chat and send `DONE`. An individual or small team receives a sizing question. An organization first receives a numbered list of use cases and can reply with the numbers it wants or `ALL`. Answer the sizing questions to receive the itemized quote link.

### WhatsApp setup (Meta Cloud API, free test number)

WhatsApp is the primary phone channel. Meta's free test number can send the agent's own LLM-written replies to phone numbers you register as test recipients. These are free-form replies within the 24-hour customer service window that opens when the user messages first. Meta's current pricing includes 1,000 free service messages per month per business number.

1. At [developers.facebook.com](https://developers.facebook.com/apps), create an app with the **Connect with customers through WhatsApp** use case (or add the WhatsApp product).
2. Open **WhatsApp → API Setup**. Copy the **Phone number ID** and generate an access token. Temporary tokens expire quickly, so for a lasting demo create a System User token with `whatsapp_business_messaging` and `whatsapp_business_management`. Add and verify your own phone number as a test recipient.
3. Copy **App settings → Basic → App secret**.
4. On Railway, set `WHATSAPP_ACCESS_TOKEN`, `WHATSAPP_PHONE_NUMBER_ID`, `WHATSAPP_APP_SECRET`, a random `WHATSAPP_VERIFY_TOKEN`, and optionally `WHATSAPP_DISPLAY_NUMBER`.
5. Open **WhatsApp → Configuration** (or **Use cases → Customize → Configuration**). Set **Callback URL** to `https://api-production-7a272805.up.railway.app/webhooks/whatsapp` and **Verify token** to the same `WHATSAPP_VERIFY_TOKEN`. Click **Verify and save**, then subscribe to the `messages` field.
6. From your phone, send `Hello` to the test number on WhatsApp.

If replies don't arrive, check `railway logs --service api` for `whatsapp_send_failed`. `meta_error_code=131030` means the recipient isn't in the test number's allowed list. `190` means the access token expired. A `whatsapp_signature_invalid` event means `WHATSAPP_APP_SECRET` is wrong. [Meta: Get started](https://developers.facebook.com/docs/whatsapp/cloud-api/get-started) · [Meta: Webhooks](https://developers.facebook.com/docs/whatsapp/cloud-api/guides/set-up-webhooks)

### Twilio (optional)

For SMS, the sender must support custom two-way messaging. On the Twilio Free Units trial, both SMS and WhatsApp restrict outbound messages to Twilio templates and exclude inline TwiML replies. The trial can forward a real inbound text to Railway and show a successful webhook while the handset receives no agent reply. [Twilio SMS trial](https://www.twilio.com/docs/usage/trials/try-out-sms#receive-and-reply-to-sms-messages) · [Twilio WhatsApp trial](https://www.twilio.com/docs/usage/trials/try-out-whatsapp#receive-and-reply-to-whatsapp-messages)

On an upgraded account, use an active SMS-capable number. If the existing number is active there, start with it. In its messaging configuration, set **A message comes in** to **Webhook**, select **HTTP POST**, and save `https://api-production-7a272805.up.railway.app/webhooks/twilio`. For WhatsApp, configure the same incoming webhook on the WhatsApp-enabled sender or supported development Sandbox and start the conversation from the handset. After sending `Hello`, check the inbound entry and the matching outbound reply in **Monitor → Logs → Messaging**. A failed or undelivered reply has delivery details that can identify the next fix. [Twilio Messaging Logs](https://www.twilio.com/docs/messaging/features/messaging-logs) · [WhatsApp Sandbox](https://www.twilio.com/docs/whatsapp/sandbox)

### Local development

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
| `WHATSAPP_ACCESS_TOKEN` / `WHATSAPP_PHONE_NUMBER_ID` | Meta Cloud API credentials for sending WhatsApp replies via `graph.facebook.com/{WHATSAPP_GRAPH_API_VERSION}`. |
| `WHATSAPP_VERIFY_TOKEN` / `WHATSAPP_APP_SECRET` | Webhook verification handshake and `X-Hub-Signature-256` validation. All four Meta values are required, or `/webhooks/whatsapp` returns `503`. |
| `WHATSAPP_DISPLAY_NUMBER` | Optional E.164 test number; adds a WhatsApp button to `/chat`. |
| `TWILIO_ACCOUNT_SID` | Enables automatic post-form replies with the auth token and signature verification. The signed inbound `To` supplies the SMS or WhatsApp sender. Web chat users can send `DONE` in their browser. |
| `PHONE_HASH_SALT` / `PHONE_ENCRYPTION_KEY` | PIPEDA hashing salt and Fernet key for encrypted phone storage (never logged). |
| `JOBS_API_KEY` | Required as `X-Api-Key` on `/jobs/*` when set. Set it in production. |
| `DEMO_CHAT_ENABLED` / `DEV_API_KEY` | `/dev/simulate` is open while the demo chat is enabled (default). Set `DEMO_CHAT_ENABLED=false` to require `DEV_API_KEY`. |
| `WORKER_ENABLED` / `WORKER_POLL_SECONDS` | Background job worker thread inside the app (default on, polls every 5 s). |
| `SMTP_HOST` / `SMTP_PORT` / `SMTP_USERNAME` / `SMTP_PASSWORD` / `SMTP_FROM` / `OWNER_EMAIL` | Email to Angad on handoffs. Off until `SMTP_HOST` and `OWNER_EMAIL` are set. |
| `PORTFOLIO_URL` / `PROPOSAL_DEADLINE_MIN` | Proposal agent settings (portfolio link; minutes before falling back to Angad). |

### Database migrations and background jobs

The app applies [Alembic](https://alembic.sqlalchemy.org/) migrations from `app/migrations/` on startup, so Railway needs no separate migrate step. A database created before Alembic (the live Railway one) is detected, brought up to the `0001` baseline, stamped, and then upgraded. To add a migration after changing `app/db.py`:

```bash
DATABASE_URL=sqlite:///./scratch.db .venv/bin/alembic upgrade head
DATABASE_URL=sqlite:///./scratch.db .venv/bin/alembic revision --autogenerate -m "describe change"
```

Slow work (owner emails now, proposal drafting next) runs as rows in the `jobs` table, handled by a worker thread started with the app (`app/worker.py`). Failed jobs retry after 1, 3 and 9 minutes. A job past its deadline runs its fallback instead, and a job interrupted by a restart is picked up again after 5 minutes.

### Docker Build
```bash
docker build -t angad-ai-services-test .
```

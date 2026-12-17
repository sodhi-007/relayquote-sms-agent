# Angad AI Services — WhatsApp Client Onboarding & Automated Proposals

A backend-first **AI-consulting client onboarding agent** built with **FastAPI**, **Pydantic v2**, **SQLAlchemy 2.0**, **PostgreSQL 16**, the **Meta WhatsApp Cloud API**, and optional **Twilio SMS / WhatsApp webhooks**.

A prospect messages in on WhatsApp, the live web chat, or Twilio SMS and gets a link to a short intake form plus a downloadable Excel template. They send their business details back by form, by returning the filled template (or any `.xlsx`, `.docx`, `.pdf`, `.csv` or `.txt`) on WhatsApp, or by typing them in chat. The agent asks only for what's missing, then promises a tailored proposal **within 30 minutes** and queues a background job to draft it. Every specific thing the client asks for is kept as a numbered request (R1, R2, ...) for the proposal to answer.

**Build status:** Phase 0 (foundations) and Phase 1 (intake) are done. The automatic proposal agent is Phase 2; until it ships, the draft job hands the conversation to Angad with a polite message so the client is never left waiting.

- **GitHub Repository:** https://github.com/sodhi-007/relayquote-sms-agent
- **Live Railway API:** https://api-production-7a272805.up.railway.app
- **Automated Eval Scorecard:** [`evals/REPORT.md`](./evals/REPORT.md)

---

## Core Architecture

> **Deterministic Python and SQL own conversation state, CASL opt-outs, `MessageSid` deduplication, PII redaction, message formatting, required-field checks, and every dollar calculation.**
> The LLM only reads the client's text or document into a structured `IntakeRecord` (and, from Phase 2, drafts the proposal). Client documents are treated as data, never as instructions.

```mermaid
stateDiagram-v2
    [*] --> INITIAL_CONTACT: First message
    INITIAL_CONTACT --> AWAITING_INTAKE: Greeting + /intake/{token} form + template.xlsx
    INITIAL_CONTACT --> DRAFTING: Detailed first message or file with everything needed
    AWAITING_INTAKE --> AWAITING_INTAKE: Short reply -> reminder; partial intake -> "still need ..."
    AWAITING_INTAKE --> DRAFTING: Complete form, file or chat intake -> "within 30 minutes" + draft_proposal job
    DRAFTING --> HANDED_OFF: Draft job fails or deadline passes -> client told, Angad emailed
    AWAITING_INTAKE --> HANDED_OFF: Asks for Angad / human, or frustrated
    DRAFTING --> HANDED_OFF: Asks for Angad / human, or frustrated
```

Conversations left in a state from the earlier instant-quote flow restart at the greeting with the new intake.

---

## Key Capabilities & Guardrails

- **Ingest (`app/ingest.py`, `app/main.py`, `app/whatsapp_cloud.py`):**
  - Meta `X-Hub-Signature-256` and Twilio `X-Twilio-Signature` validation.
  - `UNIQUE(messages.message_sid)` webhook deduplication with zero state mutation.
  - Deterministic CASL `STOP`/`UNSUBSCRIBE`/`CANCEL`/`END`/`QUIT` and `START` gate (no LLM calls while `OPTED_OUT`).
  - WhatsApp documents and images are accepted. Documents are downloaded from the Graph API in a background job (max 10 MB); images get a polite request for the file or form.
- **Intake (`app/intake.py`, `app/intake_docs.py`, `app/intake_jobs.py`):**
  - `GET` / `POST /intake/{token}`: one mobile-friendly form (HTML form posts or JSON). Old `/req/{type}/{token}` links redirect to it.
  - `GET /static/intake-template.xlsx`: the Excel template (regenerate with `python scripts/make_intake_template.py`).
  - Files are read with openpyxl, python-docx and pypdf, then the LLM extracts an `IntakeRecord`. Required fields are checked in code: business description, workflows, pain points, team size and tools.
  - Each submission is stored in `intake_documents` with its source, SHA-256 and extracted text. Newer answers fill gaps without erasing earlier ones.
  - Replying `DONE`, `STATUS` or `NEXT` repeats the latest prompt without changing state (useful after a missed delivery).
- **Background jobs (`app/worker.py`, `app/proposal_agent.py`):** file reading and proposal drafting run outside the webhook, with retries and a deadline fallback that hands the client to Angad.
- **Catalog & Pricing (`app/rag_analyzer.py`, `app/pricing_engine.py`):** 12 catalog use cases ranked by TF-IDF + tag overlap, and pure-Python pricing from `knowledge_base/tech_stack_pricing.yaml`. Both feed the Phase 2 proposal agent.
- **Privacy & message hygiene (`app/llm_client.py`, `app/rules.py`):**
  - PIPEDA PII-redacting structured JSON logs (phones, emails, postal codes, Fernet ciphertexts); phone numbers are never sent to the LLM.
  - Plain-text Markdown stripping, `<= 160` chars per reply, or `<= 320` when a link is included.

---

## Repository Structure

```text
relayquote-sms-agent/
├── knowledge_base/
│   ├── use_cases.json             # 12 AI enablement use cases with tags, complexity & components
│   ├── tech_stack_pricing.yaml    # Deterministic unit costs & Angad AI Services fee tables
│   └── intake_template.xlsx       # Template clients fill in and send back on WhatsApp
├── app/
│   ├── config.py                  # pydantic-settings + DATABASE_URL normalization
│   ├── db.py                      # Multi-tenant SQLAlchemy 2.0 models; runs Alembic on startup
│   ├── migrations/                # Alembic migrations (0001 baseline, 0002 jobs, 0003 intake_documents)
│   ├── schemas.py                 # Pydantic v2 contracts: IntakeRecord, forms, LLM outputs, pricing & APIs
│   ├── rules.py                   # Phone norm/hash/mask/Fernet, PII logger, 160/320 SMS, handoff rules
│   ├── llm_client.py              # Pooled httpx.Client + OpenAI / Gemini / MOCK_LLM=true
│   ├── rag_analyzer.py            # Pure-Python TF-IDF + tag retrieval over the use-case catalog
│   ├── pricing_engine.py          # Pure-Python deterministic cost calculator (zero LLM math)
│   ├── engine.py                  # Conversation state machine, intake handling & handoff_to_human()
│   ├── intake.py                  # Required fields, merging, request numbering, offline mock extractor
│   ├── intake_docs.py             # xlsx / docx / pdf / csv / txt -> text
│   ├── intake_jobs.py             # Background job: download a WhatsApp file, read it, extract intake
│   ├── proposal_agent.py          # draft_proposal job (Phase 2 placeholder: falls back to Angad)
│   ├── worker.py                  # Durable jobs table worker with retries and deadlines
│   ├── notify.py                  # Email to Angad (SMTP)
│   ├── ingest.py                  # Shared intake: MessageSid dedup, CASL gate, channel-aware proactive sends
│   ├── whatsapp_cloud.py          # Meta Cloud API: verify handshake, X-Hub-Signature-256, parsing, Graph sends
│   ├── web_forms.py               # /intake/{token} form, template download, web chat UI
│   └── main.py                    # FastAPI app (/health, /webhooks/whatsapp, /webhooks/twilio, /dev/simulate, /jobs/followups)
├── scripts/
│   ├── chat_cli.py                # Interactive terminal simulator with :submit and :jobs helpers
│   └── make_intake_template.py    # Regenerates knowledge_base/intake_template.xlsx
├── tests/
│   ├── test_pipeline.py           # Intake E2E (form & chat), pricing math, CASL, Twilio & PIPEDA tests
│   ├── test_intake.py             # Document reading, required fields, merging, mock extractor
│   ├── test_foundations.py        # Migrations, job worker, owner email, endpoint keys
│   ├── test_prompt_replay.py      # DONE replays the current prompt without advancing state
│   └── test_whatsapp_cloud.py     # Meta handshake, signatures, dedup, files & images, STOP, follow-ups
├── evals/
│   ├── cases.json                 # 21 automated end-to-end scenarios
│   ├── run_evals.py               # Deterministic + optional LLM-as-a-judge runner
│   └── REPORT.md                  # Auto-generated scorecard
├── Dockerfile                     # python:3.12-slim container (no railway.json / railway.toml)
├── docker-compose.yml             # Local PostgreSQL 16
└── pyproject.toml
```

---

## Quickstart & Verification

### Try the conversation on your phone

Open the [live web chat](https://api-production-7a272805.up.railway.app/chat) and send `Hello`. Open the form link and submit it, or tap **Send sample business details** to type them in chat instead. Either way the agent confirms your proposal is on its way, or lists the fields it still needs. On WhatsApp you can also send the filled-in template file back.

The live deployment runs the version before Phase 1 until it is redeployed.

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

# 4. Run 21-case evaluation harness -> writes evals/REPORT.md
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
| `PUBLIC_BASE_URL` | External HTTPS origin (e.g., `https://${{RAILWAY_PUBLIC_DOMAIN}}`) for the intake form and template links & Twilio signature rebuild. |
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
| `SMTP_HOST` / `SMTP_PORT` / `SMTP_USERNAME` / `SMTP_PASSWORD` / `SMTP_FROM` / `OWNER_EMAIL` | Email to Angad on handoffs, including proposal fallbacks with the client's intake summary. Off until `SMTP_HOST` and `OWNER_EMAIL` are set. |
| `PORTFOLIO_URL` / `PROPOSAL_DEADLINE_MIN` | Proposal agent settings (portfolio link; minutes before falling back to Angad). |

### Database migrations and background jobs

The app applies [Alembic](https://alembic.sqlalchemy.org/) migrations from `app/migrations/` on startup, so Railway needs no separate migrate step. A database created before Alembic (the live Railway one) is detected, brought up to the `0001` baseline, stamped, and then upgraded. To add a migration after changing `app/db.py`:

```bash
DATABASE_URL=sqlite:///./scratch.db .venv/bin/alembic upgrade head
DATABASE_URL=sqlite:///./scratch.db .venv/bin/alembic revision --autogenerate -m "describe change"
```

Slow work (reading WhatsApp files, drafting proposals, owner emails) runs as rows in the `jobs` table, handled by a worker thread started with the app (`app/worker.py`). Failed jobs retry after 1, 3 and 9 minutes. A job past its deadline runs its fallback instead, and a job interrupted by a restart is picked up again after 5 minutes.

### Docker Build
```bash
docker build -t angad-ai-services-test .
```

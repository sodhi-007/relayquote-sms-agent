# Angad AI Services — WhatsApp Client Onboarding & Automated Proposals

A backend-first **AI-consulting client onboarding agent** built with **FastAPI**, **Pydantic v2**, **SQLAlchemy 2.0**, **PostgreSQL 16**, the **Meta WhatsApp Cloud API**, and optional **Twilio SMS / WhatsApp webhooks**.

A prospect messages in on WhatsApp, the live web chat, or Twilio SMS and gets a link to a short intake form plus a downloadable Excel template. They send their business details back by form, by returning the filled template (or any `.xlsx`, `.docx`, `.pdf`, `.csv` or `.txt`) on WhatsApp, or by typing them in chat. The agent asks only for what's missing, then promises a tailored proposal **within 30 minutes**. A background proposal agent works out the use cases, answers every specific thing the client asked for (R1, R2, ...), has code calculate the prices, and sends the proposal as a PDF on WhatsApp with **Accept / Request changes / Not interested** buttons. Angad is only pulled in if the agent fails or the client replies to the proposal.

**Build status:** Phases 0 (foundations), 1 (intake) and 2 (automatic proposal) are done. Phase 3 (negotiation, scope lock, rejection) and Phase 4 (follow-ups, go-live hardening) are next; see the [Roadmap](#roadmap). Until Phase 3, accepting, declining or asking for changes hands the client to Angad.

- **GitHub Repository:** https://github.com/sodhi-007/relayquote-sms-agent
- **Live Railway API:** https://api-production-7a272805.up.railway.app
- **Automated Eval Scorecard:** [`evals/REPORT.md`](./evals/REPORT.md)

---

## Core Architecture

> **Deterministic Python and SQL own conversation state, CASL opt-outs, `MessageSid` deduplication, PII redaction, message formatting, required-field checks, and every dollar calculation.**
> The LLM reads the client's text or document into a structured `IntakeRecord` and writes the proposal's words. It never sets a price, and its drafts must pass code checks before anything is sent. Client documents are treated as data, never as instructions.

```mermaid
stateDiagram-v2
    [*] --> INITIAL_CONTACT: First message
    INITIAL_CONTACT --> AWAITING_INTAKE: Greeting + /intake/{token} form + template.xlsx
    INITIAL_CONTACT --> DRAFTING: Detailed first message or file with everything needed
    AWAITING_INTAKE --> AWAITING_INTAKE: Short reply -> reminder; partial intake -> "still need ..."
    AWAITING_INTAKE --> DRAFTING: Complete form, file or chat intake -> "within 30 minutes" + draft_proposal job
    DRAFTING --> PROPOSAL_SENT: Proposal agent -> PDF + summary + Accept / Request changes / Not interested
    DRAFTING --> HANDED_OFF: No valid proposal by the 25-minute deadline -> client told, Angad emailed
    PROPOSAL_SENT --> PROPOSAL_SENT: Greeting or short reply -> proposal link + options; DONE -> replay
    PROPOSAL_SENT --> HANDED_OFF: Accept, decline or change request -> Angad (Phase 3 automates this)
    AWAITING_INTAKE --> HANDED_OFF: Asks for Angad / human, or frustrated
    DRAFTING --> HANDED_OFF: Asks for Angad / human, or frustrated
```

### The proposal agent (`app/proposal_agent.py`)

A fixed pipeline of focused AI steps with code checks between them, so timing is predictable and no guarantee can be skipped:

| Step | Who | What |
| --- | --- | --- |
| A. Ground | Code | Top 6 catalog use cases for this client (`retrieve_use_cases`) |
| B. Devise | AI (`PROPOSAL_MODEL`) | `ProposalDraft`: 2-4 use cases (catalog or new), one answer per request, deliverables, constraints. No prices shown or allowed. |
| C. Check | Code (`app/proposal_checks.py`) | Every request answered exactly once, known components only, no amounts or absolute promises, length limits. Up to 2 AI repair rounds with the exact errors. |
| E. Critic | AI (cheap model) | Does each answer really address its request? One repair round if not; a critic failure never blocks a valid draft. |
| D. Price | Code (`calculate_proposal_pricing`) | Build fees split into Phase 1 and later phases, fixed-fee Discovery items, monthly running costs, retainer, out-of-range note. |
| F. Render | Code (`app/proposal_service.py`) | A stored, versioned `proposals` row with an audit trail; `/proposal/{token}` page and `.pdf` (WeasyPrint). |
| G. Send | Code | Only if the client is still opted in and waiting. WhatsApp gets the PDF + buttons; SMS gets the summary and link. |

AI or network errors retry the job after 1, 3 and 9 minutes. A proposal is marked sent before delivery, so a retry never sends twice. Each request is marked **covered**, **covered with a condition** or **not feasible yet** (with an alternative).

Conversations left in a state from the earlier instant-quote flow restart at the greeting with the new intake.

---

## Roadmap

The target: a prospect messages in, sends their details, and gets a proposal within 30 minutes with no human approval. The client can then negotiate. The conversation ends one of two ways:
- **Accept:** the Phase 1 scope is locked in writing and Angad is emailed to send the contract (the contract stays manual).
- **Reject:** the lead is dropped and every automated message stops.

| Phase | Outcome | Status |
| --- | --- | --- |
| **0. Foundations** | Alembic migrations, `jobs` table + background worker, owner email, API keys on `/dev` and `/jobs` | Done |
| **1. Intake** | Web form, Excel template or file on WhatsApp, or chat; AI extraction into `IntakeRecord` with numbered specific requests; missing-field prompts | Done |
| **2. Automatic proposal** | Proposal agent (A-G above), code-only pricing with Discovery items, versioned proposals, web page + PDF, WhatsApp document + buttons, retries and 25-minute fallback to Angad | Done |
| **3. Negotiation & closing** | Change requests produce a revised proposal (v2, v3, ...) through the same pipeline. **Accept** shows the Phase 1 deliverables and asks the client to reply `CONFIRM`, which locks that version (hash, message ID, time) and emails Angad. **Not interested** (confirmed with one tap) moves to `REJECTED`, and a single `can_send()` check blocks every later message | Next |
| **4. Follow-ups & hardening** | Reminders to silent leads at 48 h and 5 days (a Meta `intake_reminder` template outside the 24-hour window), archive after 14 days, hourly Railway cron on `/jobs/followups`, read-only `/admin/proposals`, a live-AI eval run, proposal-time tracking against the 30-minute target | Planned |

Planned states after Phase 3: `PROPOSAL_SENT -> REVISING -> PROPOSAL_SENT`, `PROPOSAL_SENT -> AWAITING_SCOPE_CONFIRM -> ACCEPTED`, `-> REJECTED` from any active state, and `-> ARCHIVED` after 14 silent days.

**Needed from the owner before go-live:**
- an OpenAI API key, plus a stronger `PROPOSAL_MODEL`;
- a Meta WhatsApp app with its 4 secrets on Railway;
- the `SMTP_*` settings and `OWNER_EMAIL`;
- `PORTFOLIO_URL`.

The current defaults are a $750 Discovery item, a normal build price range of $1,500-$25,000, and organization pricing above 10 people; they can be changed in `knowledge_base/tech_stack_pricing.yaml`.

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
- **Proposals (`app/proposal_service.py`, `app/web_forms.py`):** `GET /proposal/{token}` (web page) and `GET /proposal/{token}.pdf`. Links are unguessable tokens marked `noindex`; unsent or discarded proposals return 404.
- **Web chat (`/chat`, `POST /dev/chat-history`):** a browser stand-in for WhatsApp. It restores the conversation after a reload and, while it waits for the client's details or the proposal, checks every 5 seconds, so the form confirmation and the proposal appear without typing. Chat IDs are 32 random digits, and only simulated conversations can be read.
- **Catalog & Pricing (`app/rag_analyzer.py`, `app/pricing_engine.py`):** 12 catalog use cases ranked by TF-IDF + tag overlap, and pure-Python pricing from `knowledge_base/tech_stack_pricing.yaml`. The `proposal:` section there sets the Discovery item fee ($750), the normal build price range ($1,500-$25,000) and the individual/organization team-size cut-off.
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
│   ├── migrations/                # Alembic migrations (0001 baseline, 0002 jobs, 0003 intake_documents, 0004 proposals)
│   ├── schemas.py                 # Pydantic v2 contracts: IntakeRecord, forms, LLM outputs, pricing & APIs
│   ├── rules.py                   # Phone norm/hash/mask/Fernet, PII logger, 160/320 SMS, handoff rules
│   ├── llm_client.py              # Pooled httpx.Client + OpenAI / Gemini / MOCK_LLM=true
│   ├── rag_analyzer.py            # Pure-Python TF-IDF + tag retrieval over the use-case catalog
│   ├── pricing_engine.py          # Pure-Python deterministic cost calculator (zero LLM math)
│   ├── engine.py                  # Conversation state machine, intake handling & handoff_to_human()
│   ├── intake.py                  # Required fields, merging, request numbering, offline mock extractor
│   ├── intake_docs.py             # xlsx / docx / pdf / csv / txt -> text
│   ├── intake_jobs.py             # Background job: download a WhatsApp file, read it, extract intake
│   ├── proposal_agent.py          # draft_proposal job: the A-G proposal pipeline and deadline fallback
│   ├── proposal_checks.py         # Code checks every AI draft must pass
│   ├── proposal_service.py        # Proposal versions, web page / PDF rendering, WhatsApp delivery
│   ├── proposal_mock.py           # Offline stand-ins for the proposal AI steps (MOCK_LLM=true)
│   ├── worker.py                  # Durable jobs table worker with retries and deadlines
│   ├── notify.py                  # Email to Angad (SMTP)
│   ├── ingest.py                  # Shared intake: MessageSid dedup, CASL gate, channel-aware proactive sends
│   ├── whatsapp_cloud.py          # Meta Cloud API: verify handshake, X-Hub-Signature-256, parsing, Graph sends
│   ├── web_forms.py               # /intake/{token} form, template download, proposal page & PDF, web chat UI
│   └── main.py                    # FastAPI app (/health, /webhooks/whatsapp, /webhooks/twilio, /dev/simulate, /dev/chat-history, /jobs/followups)
├── scripts/
│   ├── chat_cli.py                # Interactive terminal simulator with :submit and :jobs helpers
│   └── make_intake_template.py    # Regenerates knowledge_base/intake_template.xlsx
├── tests/
│   ├── test_pipeline.py           # Intake → proposal E2E (form & chat), web chat history, pricing, CASL, Twilio & PIPEDA
│   ├── test_intake.py             # Document reading, required fields, merging, mock extractor
│   ├── test_proposal.py           # Proposal checks, pricing, repair/critic rounds, retries, deadline, send guard
│   ├── test_foundations.py        # Migrations, job worker, owner email, endpoint keys, chat-history access
│   ├── test_prompt_replay.py      # DONE replays the current prompt without advancing state
│   └── test_whatsapp_cloud.py     # Meta handshake, signatures, dedup, files & images, STOP, follow-ups
├── evals/
│   ├── cases.json                 # 27 automated end-to-end scenarios
│   ├── run_evals.py               # Deterministic + optional LLM-as-a-judge runner
│   └── REPORT.md                  # Auto-generated scorecard
├── Dockerfile                     # python:3.12-slim container (no railway.json / railway.toml)
├── docker-compose.yml             # Local PostgreSQL 16
└── pyproject.toml
```

---

## Quickstart & Verification

### Try the conversation on your phone

Open the [live web chat](https://api-production-7a272805.up.railway.app/chat) and send `Hello`. Open the form link and submit it, or tap **Send sample business details** to type them in chat instead. Either way the agent confirms your proposal is on its way, or lists the fields it still needs. A few seconds later the proposal link appears in the chat by itself (the page checks every 5 seconds while the proposal is being prepared, and reloading keeps the conversation). On WhatsApp you can also send the filled-in template file back.

The live Railway deployment runs an earlier version until it is redeployed (`railway up`). Locally, everything above works offline with `MOCK_LLM=true`. Without an AI key, a simple offline stand-in writes the proposal text, so the wording is generic.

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

# 4. Run 27-case evaluation harness -> writes evals/REPORT.md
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
| `TWILIO_ACCOUNT_SID` | Enables automatic post-form replies with the auth token and signature verification. The signed inbound `To` supplies the SMS or WhatsApp sender. |
| `PHONE_HASH_SALT` / `PHONE_ENCRYPTION_KEY` | PIPEDA hashing salt and Fernet key for encrypted phone storage (never logged). |
| `JOBS_API_KEY` | Required as `X-Api-Key` on `/jobs/*` when set. Set it in production. |
| `DEMO_CHAT_ENABLED` / `DEV_API_KEY` | `/dev/simulate` and `/dev/chat-history` are open while the demo chat is enabled (default). Set `DEMO_CHAT_ENABLED=false` to require `DEV_API_KEY`. |
| `WORKER_ENABLED` / `WORKER_POLL_SECONDS` | Background job worker thread inside the app (default on, polls every 5 s). |
| `SMTP_HOST` / `SMTP_PORT` / `SMTP_USERNAME` / `SMTP_PASSWORD` / `SMTP_FROM` / `OWNER_EMAIL` | Email to Angad on handoffs, including proposal fallbacks with the client's intake summary. Off until `SMTP_HOST` and `OWNER_EMAIL` are set. |
| `PORTFOLIO_URL` / `PROPOSAL_DEADLINE_MIN` | Portfolio link in proposals (left out when empty); minutes before falling back to Angad (default 25). |
| `PROPOSAL_MODEL` / `PROPOSAL_CRITIC_MODEL` | Model that writes proposals (a stronger one than the chat model is recommended) and the critic model. Empty = `OPENAI_MODEL` / `GEMINI_MODEL`. |
| `PROPOSAL_LLM_TIMEOUT_SECONDS` | Time limit for one proposal-writing AI call (default 120). |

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

The image includes pango and DejaVu fonts, which WeasyPrint needs to render proposal PDFs. On macOS, run `brew install pango` for local PDF rendering; without it the `.pdf` link returns 503 and WhatsApp gets the proposal link instead of the PDF.

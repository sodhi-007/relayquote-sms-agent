# Angad AI Services — WhatsApp Client Onboarding & Automated Proposals

A backend-first **AI-consulting client onboarding agent** built with **FastAPI**, **Pydantic v2**, **SQLAlchemy 2.0**, **PostgreSQL 16**, the **Meta WhatsApp Cloud API**, and optional **Twilio SMS / WhatsApp webhooks**.

A prospect messages in on WhatsApp, the live web chat, or Twilio SMS and gets a link to a short intake form plus a downloadable Excel template. They send their business details back by form, by returning the filled template (or any `.xlsx`, `.docx`, `.pdf`, `.csv` or `.txt`) on WhatsApp, or by typing them in chat. The agent asks only for what's missing, then promises a tailored proposal **within 30 minutes**. A background proposal agent works out the use cases, answers every specific thing the client asked for (R1, R2, ...), has code calculate the prices, and sends the proposal as a PDF on WhatsApp with **Accept / Request changes / Not interested** buttons. The client can then ask questions or request changes (each change produces a new version of the proposal), accept it, or walk away. Angad is only pulled in once the client confirms the Phase 1 scope, if the agent fails, or if the client asks for him.

**Build status:** Phases 0-4 are built: foundations, intake, automatic proposal, negotiation (scope lock, rejection), and follow-ups with archiving and an admin view. Going live needs the owner items listed under the [Roadmap](#roadmap).

- **GitHub Repository:** https://github.com/sodhi-007/relayquote-sms-agent
- **Hosting:** The Azure pilot uses Azure Container Apps and Azure Database for PostgreSQL in Canada Central. Every merge to `main` runs the tests, builds the Docker image and deploys it to the Container App. See [Deploying to Azure](#deploying-to-azure).
- **Automated Eval Scorecard:** [`evals/REPORT.md`](./evals/REPORT.md)

### Live pilot

| What | Link |
| --- | --- |
| Client chat | https://angad-ai-web.yellowwater-2ed9c43f.canadacentral.azurecontainerapps.io/chat |
| Admin view | https://angad-ai-web.yellowwater-2ed9c43f.canadacentral.azurecontainerapps.io/admin/proposals |
| Health check | https://angad-ai-web.yellowwater-2ed9c43f.canadacentral.azurecontainerapps.io/health |
| Azure portal | https://portal.azure.com → subscription **Azure for Students** → resource group `angad-ai` → Container App `angad-ai-web` |

**Status (29 December 2026).** WhatsApp is built but not connected yet, so the web chat is the live channel. The live site still runs the build from before the proposal-format update (PR #8); the new proposal layout and its two bug fixes go live with the next deploy.

What's done:

1. **Foundations:** database migrations, background jobs with retries, and the "stop all messages" kill switch.
2. **Intake:** chat, web form, Excel template and file upload, with the AI pulling out the business details and asking for anything missing.
3. **Automatic proposal:** use cases, an answer to every request, prices from code, a web page and PDF, and quality checks.
4. **Negotiation:** questions, change requests with new versions, accept plus CONFIRM to lock the scope, and reject.
5. **Follow-ups:** reminders, archiving after 14 days, and the admin view.
6. **Deployment:** live on Azure (Container App plus Postgres), web chat open to the public with rate limits, and the real OpenAI models.

What's left:

- **WhatsApp:** create a Meta developer account, connect a number, and get the reminder message template approved.
- **Email alerts to the owner:** SMTP setup.
- **Automatic deploys:** run the one-time setup in [Deploying to Azure](#deploying-to-azure), then deploy.
- Refining proposal quality and the final scope-agreement document.

### Live architecture

```mermaid
flowchart TB
    client(["Client<br/>web browser"])
    owner(["Owner<br/>web browser"])
    meta["Meta WhatsApp Cloud API<br/>(built, not connected yet)"]

    subgraph gh["GitHub"]
        actions["GitHub Actions<br/>tests, evals, image build"]
        ghcr[("GHCR<br/>Docker image")]
    end

    subgraph azure["Azure for Students · resource group angad-ai · Canada Central"]
        subgraph ca["Container App: angad-ai-web (1 replica, port 8000)"]
            api["FastAPI web app<br/>/chat · /intake · /proposal page + PDF<br/>/admin/proposals · /webhooks/whatsapp"]
            worker["Background worker<br/>proposal agent, checks, pricing in code,<br/>PDF rendering, follow-ups"]
            api -->|"queue job"| worker
        end
        db[("Azure Database for PostgreSQL<br/>conversations, proposals, jobs")]
    end

    openai["OpenAI API<br/>gpt-4o-mini: chat · gpt-4o: proposals"]
    smtp["Email alerts to the owner<br/>(SMTP, not set up yet)"]

    client -->|"HTTPS"| api
    owner -->|"HTTPS"| api
    client -.->|"WhatsApp"| meta
    meta -.->|"HTTPS webhook"| api
    api <-->|"SQL"| db
    worker <-->|"SQL"| db
    api -->|"HTTPS"| openai
    worker -->|"HTTPS"| openai
    worker -.->|"alerts"| smtp
    actions -->|"push image"| ghcr
    ghcr -->|"pull image"| ca
    actions -.->|"deploy new revision (OIDC)"| ca
```

Solid lines are live. Dotted lines are built but not connected yet. Phone numbers never reach the AI provider.

---

## Core Architecture

> **Deterministic Python and SQL own conversation state, CASL opt-outs, `MessageSid` deduplication, PII redaction, message formatting, required-field checks, and every dollar calculation.**
> The LLM reads the client's text or document into a structured `IntakeRecord` and writes the proposal's words. It never sets a price, and its drafts must pass code checks before anything is sent. Client documents are treated as data, never as instructions.

```mermaid
stateDiagram-v2
    [*] --> INITIAL_CONTACT: First message
    INITIAL_CONTACT --> AWAITING_INTAKE: Greeting + /intake/{token} form + template.xlsx
    INITIAL_CONTACT --> DRAFTING: Detailed first message or file with everything needed
    AWAITING_INTAKE --> AWAITING_INTAKE: Short reply -> reminder, partial intake -> "still need ..."
    AWAITING_INTAKE --> DRAFTING: Complete form, file or chat intake -> "within 30 minutes" + draft_proposal job
    DRAFTING --> PROPOSAL_SENT: Proposal agent -> PDF + summary + Accept / Request changes / Not interested
    DRAFTING --> HANDED_OFF: No valid proposal by the 25-minute deadline -> client told, Angad emailed
    PROPOSAL_SENT --> PROPOSAL_SENT: Greeting -> options, question -> checked answer from the proposal
    PROPOSAL_SENT --> REVISING: Change request -> revise_proposal job
    REVISING --> PROPOSAL_SENT: Version n+1 sent (the old version is marked superseded)
    REVISING --> HANDED_OFF: No valid revision by the deadline, or version limit reached
    PROPOSAL_SENT --> AWAITING_SCOPE_CONFIRM: Accept -> Phase 1 deliverables + "reply CONFIRM"
    AWAITING_SCOPE_CONFIRM --> ACCEPTED: CONFIRM -> version locked (hash, message ID, time), Angad emailed
    AWAITING_SCOPE_CONFIRM --> REVISING: Change request
    AWAITING_SCOPE_CONFIRM --> PROPOSAL_SENT: "Request changes" tap (asks what to change) or a question
    PROPOSAL_SENT --> REJECTED: Not interested + one-tap "Yes, close it"
    REJECTED --> AWAITING_INTAKE: Client says hi again -> fresh intake
    AWAITING_INTAKE --> HANDED_OFF: Asks for Angad / human, or frustrated
    DRAFTING --> HANDED_OFF: Asks for Angad / human, or frustrated
    AWAITING_INTAKE --> ARCHIVED: 14 silent days (reminders at 48 h and 5 days)
    PROPOSAL_SENT --> ARCHIVED: 14 silent days (reminders at 48 h and 5 days)
    AWAITING_SCOPE_CONFIRM --> ARCHIVED: 14 silent days (reminders at 48 h and 5 days)
    ARCHIVED --> PROPOSAL_SENT: Client writes again -> picks up where it was
```

"Not interested" also closes the request from `AWAITING_INTAKE`, `DRAFTING`, `REVISING` and `AWAITING_SCOPE_CONFIRM`; closing cancels queued jobs, so a proposal still being drafted is never sent. Asking for Angad (or sounding frustrated) hands off from any active step, not only the two drawn. `STOP` opts out from any step.

### The proposal agent (`app/proposal_agent.py`)

A fixed pipeline of focused AI steps with code checks between them, so timing is predictable and no guarantee can be skipped:

| Step | Who | What |
| --- | --- | --- |
| A. Ground | Code | Top 6 catalog use cases for this client (`retrieve_use_cases`) |
| B. Devise | AI (`PROPOSAL_MODEL`) | `ProposalDraft`: 2-4 use cases (catalog or new), one answer per request, deliverables, constraints. No prices shown or allowed. |
| C. Check | Code (`app/proposal_checks.py`) | Every request answered exactly once, known components only, no amounts or absolute promises, length limits. Up to 2 AI repair rounds with the exact errors. |
| E. Critic | AI (cheap model) | Checks whether each answer addresses the request, each workflow is included or explicitly deferred, and deliverables match the stated phases and prerequisites. Can request one repair. |
| D. Price | Code (`calculate_proposal_pricing`) | Build fees split into Phase 1 and later phases, fixed-fee Discovery items, monthly running costs, retainer, out-of-range note. |
| F. Render | Code (`app/proposal_service.py`) | A stored, versioned `proposals` row with an audit trail; `/proposal/{token}` page and `.pdf` (WeasyPrint). |
| G. Send | Code | Only if the client is still opted in and waiting. WhatsApp gets the PDF + buttons; SMS gets the summary and link. |

AI or network errors retry the job after 1, 3 and 9 minutes. A proposal is marked sent before delivery, so a retry never sends twice. Each request is marked **covered**, **covered with a condition** or **not feasible yet** (with an alternative).

Conversations left in a state from the earlier instant-quote flow restart at the greeting with the new intake.

The proposal opens with the recommended work, the Phase 1 build estimate, estimated monthly running costs, and the deliverables the client can check. The web page and PDF then pair each request with its answer and conditions, list use cases in phase order, and itemize the price. The proposal writer can recommend a single workflow when that meets the client's needs. Follow-up answers draw on the saved version, including its request explanations and alternatives.

### Negotiation and closing (`app/negotiation.py`)

Buttons and exact words (Accept, Request changes, Not interested, CONFIRM) are handled in code with no AI call. Typed replies go to one AI classification (`classify_proposal_reply`) that returns accept, reject, question, change or unclear, plus the changes, new requests and requests to drop.

- **Change request.** Changes are numbered C1, C2, ...; new requests continue the R numbering. A `revise_proposal` job reruns the same pipeline with the previous version and the changes as extra input, and must answer each change as **done**, **partly** or **not possible** with a reason (checked in code). Version n+1 keeps the same reference, gets a "What changed in version n" table, and replaces the old link (the old page says it was replaced). After 5 versions, or if a revision fails by the deadline, Angad takes over.
- **Question.** Answered from the proposal itself. The answer is checked for invented amounts and promises; if it fails the check, or the proposal doesn't say, the client is told Angad will answer and Angad is emailed (the conversation stays automatic).
- **Accept.** The client sees the Phase 1 deliverables and replies `CONFIRM`. That stores an `acceptances` row for the exact version (its content hash, the confirming message ID and the time), moves to `ACCEPTED` and emails Angad to kick off and send the contract. If the proposal changed after the offer, the scope is offered again; a hash mismatch is never locked.
- **Not interested.** One tap to confirm, then `REJECTED`: queued jobs are cancelled, the proposal is marked rejected, and `can_send()` in `app/rules.py` (the single check every automatic message passes through) blocks anything further. Messaging "hi" later starts a fresh intake.

### Follow-ups and archive (`app/followups.py`)

While the agent waits on the client (`AWAITING_INTAKE`, `PROPOSAL_SENT`, `AWAITING_SCOPE_CONFIRM`), silence is counted from when it became their turn: their last message, form or file, or the latest proposal.

| Quiet for | What happens |
| --- | --- |
| 48 hours | Reminder 1: the intake link, the proposal link with Accept / Request changes / Not interested, or "reply CONFIRM" |
| 5 days | Reminder 2, marked as the last check-in (never within 24 hours of reminder 1) |
| 14 days | `ARCHIVED` with no message; `can_send()` blocks everything. If the client writes again, the conversation picks up where it was (an archived proposal can still be accepted). |

- Any message from the client resets the clock and the count. Opted-out, closed, handed-off and accepted conversations are never reminded.
- The worker thread runs the check every hour (`FOLLOWUP_SWEEP_MINUTES`), so no separate cron service is needed. `POST /jobs/followups` runs it on demand (`{"dry_run": true}` only reports what is due). Each action is claimed with a conditional database update, so two runs at once never send twice.
- WhatsApp allows free text only within 24 hours of the client's last message, so reminders go out as the approved template named in `WHATSAPP_REMINDER_TEMPLATE`. Without one, WhatsApp reminders are skipped and logged (archiving still happens). SMS reminders need no template, and the web chat shows them in its history.

### Admin view and timing

- `GET /admin/proposals` lists the latest 200 proposals: version, status, business, masked phone, conversation step, requests, Phase 1 price, running costs, **minutes from intake to proposal**, when the scope was locked, and a link. Tiles on top count conversations by step and show the median time to the first proposal and how many missed 30 minutes. Add `?format=json` for the same data.
- The browser asks for a password: any user name, with `ADMIN_API_KEY` as the password. While `ADMIN_API_KEY` is empty the page does not exist (404).
- Every proposal stores `minutes_to_send` in its audit trail, and a proposal sent after 30 minutes logs a `proposal_late` warning.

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
| **3. Negotiation & closing** | Change requests produce a revised proposal (v2, v3, ...) through the same pipeline. **Accept** shows the Phase 1 deliverables and asks the client to reply `CONFIRM`, which locks that version (hash, message ID, time) and emails Angad. **Not interested** (confirmed with one tap) moves to `REJECTED`, and a single `can_send()` check blocks every later message. Questions about the proposal are answered automatically | Done |
| **4. Follow-ups & hardening** | Reminders to quiet clients at 48 h and 5 days (a Meta template outside the 24-hour window), silent archive after 14 days, an hourly check inside the worker (plus `POST /jobs/followups`), read-only `/admin/proposals`, and proposal timing against the 30-minute promise | Done (the live-AI eval run waits for the OpenAI key) |

**Needed from the owner before go-live:**
- an OpenAI API key, plus a stronger `PROPOSAL_MODEL`;
- a Meta WhatsApp app with its 4 secrets in the Azure app settings;
- a Meta utility template for reminders (one body variable, for example "Hi from Angad AI Services. {{1}} Reply STOP to opt out.") approved and named in `WHATSAPP_REMINDER_TEMPLATE`;
- the `SMTP_*` settings and `OWNER_EMAIL`;
- `PORTFOLIO_URL`, `JOBS_API_KEY` and `ADMIN_API_KEY`;
- then a live-AI eval run: `MOCK_LLM=false python evals/run_evals.py`.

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
- **Background jobs (`app/worker.py`, `app/proposal_agent.py`):** file reading and proposal drafting run outside the webhook, with retries and a deadline fallback that hands the client to Angad. The same thread runs periodic tasks such as the follow-up check.
- **Proposals (`app/proposal_service.py`, `app/web_forms.py`):** `GET /proposal/{token}` (web page) and `GET /proposal/{token}.pdf`. Links are unguessable tokens marked `noindex`; unsent or discarded proposals return 404. Older versions stay readable with a notice linking to the newest one; accepted and closed proposals say so.
- **Negotiation (`app/negotiation.py`):** questions, revisions, scope confirmation and closing, as described above. WhatsApp shows the next options as reply buttons (Accept / Request changes / Not interested, CONFIRM, Yes, close it / No, keep it open).
- **Web chat (`/chat`, `POST /dev/chat-history`):** a browser stand-in for WhatsApp. It restores the conversation after a reload and, while it waits for the client's details or the proposal, checks every 5 seconds, so the form confirmation, the proposal and each revision appear without typing. The agent's reply buttons appear as chips. Chat IDs are 32 random digits, and only simulated conversations can be read.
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
│   ├── migrations/                # Alembic migrations (0001 baseline, 0002 jobs, 0003 intake_documents, 0004 proposals, 0005 versions + acceptances, 0006 follow-ups)
│   ├── schemas.py                 # Pydantic v2 contracts: IntakeRecord, forms, LLM outputs, pricing & APIs
│   ├── rules.py                   # Phone norm/hash/mask/Fernet, PII logger, 160/320 SMS, handoff rules
│   ├── llm_client.py              # Pooled httpx.Client + OpenAI / Gemini / MOCK_LLM=true
│   ├── rag_analyzer.py            # Pure-Python TF-IDF + tag retrieval over the use-case catalog
│   ├── pricing_engine.py          # Pure-Python deterministic cost calculator (zero LLM math)
│   ├── engine.py                  # Conversation state machine, intake handling & handoff_to_human()
│   ├── intake.py                  # Required fields, merging, request numbering, offline mock extractor
│   ├── intake_docs.py             # xlsx / docx / pdf / csv / txt -> text
│   ├── intake_jobs.py             # Background job: download a WhatsApp file, read it, extract intake
│   ├── proposal_agent.py          # draft_proposal / revise_proposal jobs: the A-G pipeline and deadline fallback
│   ├── negotiation.py             # Replies to a proposal: questions, revisions, Accept -> CONFIRM lock, closing
│   ├── followups.py               # Reminders to quiet clients, silent archive after 14 days
│   ├── admin.py                   # Read-only /admin/proposals (HTTP Basic, ADMIN_API_KEY)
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
│   ├── test_followups.py          # Reminder schedule, archive & resume, WhatsApp 24 h window/template, admin page, timing
│   ├── test_negotiation.py        # Revisions, version limit, questions, scope lock, closing & reopening, kill switch
│   ├── test_prompt_replay.py      # DONE replays the current prompt without advancing state
│   └── test_whatsapp_cloud.py     # Meta handshake, signatures, dedup, files & images, STOP, follow-ups
├── evals/
│   ├── cases.json                 # 33 automated end-to-end scenarios
│   ├── run_evals.py               # Deterministic + optional LLM-as-a-judge runner
│   └── REPORT.md                  # Auto-generated scorecard
├── Dockerfile                     # python:3.12-slim container, deployed to Azure Container Apps
├── .github/workflows/deploy-azure.yml  # tests -> image on ghcr.io -> Azure Container Apps
├── scripts/azure_setup.sh         # one-time Azure setup (run it yourself; generates the secrets)
├── docker-compose.yml             # Local PostgreSQL 16
└── pyproject.toml
```

---

## Quickstart & Verification

### Try the conversation on your phone

Open the live web chat (`https://<your-app>.azurewebsites.net/chat`) and send `Hello`. Open the form link and submit it, or tap **Send sample business details** to type them in chat instead. Either way the agent confirms your proposal is on its way, or lists the fields it still needs. A few seconds later the proposal link appears in the chat by itself (the page checks every 5 seconds while the proposal is being prepared, and reloading keeps the conversation). On WhatsApp you can also send the filled-in template file back.

Locally, everything above works offline with `MOCK_LLM=true`. Without an AI key, a simple offline stand-in writes the proposal text, so the wording is generic.

### WhatsApp setup (Meta Cloud API, free test number)

WhatsApp is the primary phone channel. Meta's free test number can send the agent's own LLM-written replies to phone numbers you register as test recipients. These are free-form replies within the 24-hour customer service window that opens when the user messages first. Meta's current pricing includes 1,000 free service messages per month per business number.

1. At [developers.facebook.com](https://developers.facebook.com/apps), create an app with the **Connect with customers through WhatsApp** use case (or add the WhatsApp product).
2. Open **WhatsApp → API Setup**. Copy the **Phone number ID** and generate an access token. Temporary tokens expire quickly, so for a lasting demo create a System User token with `whatsapp_business_messaging` and `whatsapp_business_management`. Add and verify your own phone number as a test recipient.
3. Copy **App settings → Basic → App secret**.
4. Give the app those values. For the Container App pilot, run `bash scripts/whatsapp_setup.sh` in your own terminal: it asks for the phone number ID, the access token and the app secret (the last two hidden), stores them as Container App secrets and sets `WHATSAPP_ACCESS_TOKEN`, `WHATSAPP_PHONE_NUMBER_ID`, `WHATSAPP_APP_SECRET` and optionally `WHATSAPP_DISPLAY_NUMBER`. `WHATSAPP_VERIFY_TOKEN` already exists from the first deployment. Re-run the script whenever the token changes. On any other host, set the same variables plus a random `WHATSAPP_VERIFY_TOKEN` yourself.
5. Open **WhatsApp → Configuration** (or **Use cases → Customize → Configuration**). Set **Callback URL** to `https://<your-app-host>/webhooks/whatsapp` (the script prints it) and **Verify token** to the same `WHATSAPP_VERIFY_TOKEN`. Click **Verify and save**, then subscribe to the `messages` field.
6. From your phone, send `Hello` to the test number on WhatsApp.

If replies don't arrive, check the app's log stream (`az containerapp logs show -g angad-ai -n angad-ai-web --follow`, or `az webapp log tail -g angad-ai -n <your-app>` on App Service) for `whatsapp_send_failed`. `meta_error_code=131030` means the recipient isn't in the test number's allowed list. `190` means the access token expired. A `whatsapp_signature_invalid` event means `WHATSAPP_APP_SECRET` is wrong. [Meta: Get started](https://developers.facebook.com/docs/whatsapp/cloud-api/get-started) · [Meta: Webhooks](https://developers.facebook.com/docs/whatsapp/cloud-api/guides/set-up-webhooks)

### Twilio (optional)

For SMS, the sender must support custom two-way messaging. On the Twilio Free Units trial, both SMS and WhatsApp restrict outbound messages to Twilio templates and exclude inline TwiML replies. The trial can forward a real inbound text to the app and show a successful webhook while the handset receives no agent reply. [Twilio SMS trial](https://www.twilio.com/docs/usage/trials/try-out-sms#receive-and-reply-to-sms-messages) · [Twilio WhatsApp trial](https://www.twilio.com/docs/usage/trials/try-out-whatsapp#receive-and-reply-to-whatsapp-messages)

On an upgraded account, use an active SMS-capable number. If the existing number is active there, start with it. In its messaging configuration, set **A message comes in** to **Webhook**, select **HTTP POST**, and save `https://<your-app>.azurewebsites.net/webhooks/twilio`. For WhatsApp, configure the same incoming webhook on the WhatsApp-enabled sender or supported development Sandbox and start the conversation from the handset. After sending `Hello`, check the inbound entry and the matching outbound reply in **Monitor → Logs → Messaging**. A failed or undelivered reply has delivery details that can identify the next fix. [Twilio Messaging Logs](https://www.twilio.com/docs/messaging/features/messaging-logs) · [WhatsApp Sandbox](https://www.twilio.com/docs/whatsapp/sandbox)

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

# 4. Run 33-case evaluation harness -> writes evals/REPORT.md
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
| `PUBLIC_BASE_URL` | External HTTPS origin (e.g., `https://<your-app>.azurewebsites.net`) for the intake form and template links & Twilio signature rebuild. |
| `MOCK_LLM` / `LLM_PROVIDER` | `true` for offline deterministic mode; `false` with `openai`, `azure_openai` or `gemini`. |
| `AZURE_OPENAI_ENDPOINT` / `AZURE_OPENAI_API_KEY` / `AZURE_OPENAI_API_VERSION` | Azure OpenAI resource (`https://<resource>.openai.azure.com`), its key, and the API version (default `2024-10-21`). With `azure_openai`, `OPENAI_MODEL` / `PROPOSAL_MODEL` / `PROPOSAL_CRITIC_MODEL` are deployment names. |
| `VERIFY_TWILIO_SIGNATURE` | On by default: unsigned Twilio requests are rejected, and with no `TWILIO_AUTH_TOKEN` the Twilio webhook rejects everything. Set `false` only to test the Twilio webhook locally. |
| `WHATSAPP_ACCESS_TOKEN` / `WHATSAPP_PHONE_NUMBER_ID` | Meta Cloud API credentials for sending WhatsApp replies via `graph.facebook.com/{WHATSAPP_GRAPH_API_VERSION}`. |
| `WHATSAPP_VERIFY_TOKEN` / `WHATSAPP_APP_SECRET` | Webhook verification handshake and `X-Hub-Signature-256` validation. All four Meta values are required, or `/webhooks/whatsapp` returns `503`. |
| `WHATSAPP_DISPLAY_NUMBER` | Optional E.164 test number; adds a WhatsApp button to `/chat`. |
| `TWILIO_ACCOUNT_SID` | Enables automatic post-form replies with the auth token and signature verification. The signed inbound `To` supplies the SMS or WhatsApp sender. |
| `PHONE_HASH_SALT` / `PHONE_ENCRYPTION_KEY` | PIPEDA hashing salt and Fernet key for encrypted phone storage (never logged). |
| `JOBS_API_KEY` | Required as `X-Api-Key` on `/jobs/*` when set. Set it in production. |
| `DEMO_CHAT_ENABLED` / `DEV_API_KEY` | `/dev/simulate` and `/dev/chat-history` are open while the demo chat is enabled (default). Set `DEMO_CHAT_ENABLED=false` to require `DEV_API_KEY`. |
| `CHAT_MESSAGES_PER_10MIN` / `CHAT_NEW_CHATS_PER_DAY` | Limits on the public chat that protect the AI credit: messages per visitor (IP) in 10 minutes (default 20) and new chats per day across the site (default 30). Over the limit = HTTP 429 and a polite message. `0` turns a limit off; requests with `DEV_API_KEY` skip both. Counts are in memory and reset on restart. |
| `CHAT_DEBUG` | `true` shows the developer view of `/chat` (workflow step, consent, `llm=` per reply, sample-details button). Default `false`: clients see plain status labels and friendly errors. |
| `WORKER_ENABLED` / `WORKER_POLL_SECONDS` | Background job worker thread inside the app (default on, polls every 5 s). |
| `FOLLOWUP_FIRST_HOURS` / `FOLLOWUP_SECOND_HOURS` / `ARCHIVE_AFTER_HOURS` / `FOLLOWUP_SWEEP_MINUTES` | Reminder schedule (48 h, 120 h), silent archive (336 h = 14 days) and how often the worker checks (60 min; 0 = only `POST /jobs/followups`). |
| `WHATSAPP_REMINDER_TEMPLATE` / `WHATSAPP_TEMPLATE_LANGUAGE` | Approved Meta utility template for reminders outside the 24-hour window (one body variable). Empty = WhatsApp reminders are skipped. |
| `ADMIN_API_KEY` | Password for `/admin/proposals` (any user name). The page returns 404 while empty. |
| `SMTP_HOST` / `SMTP_PORT` / `SMTP_USERNAME` / `SMTP_PASSWORD` / `SMTP_FROM` / `OWNER_EMAIL` | Email to Angad on handoffs (including proposal fallbacks with the client's intake summary), forwarded client questions and accepted scopes. Off until `SMTP_HOST` and `OWNER_EMAIL` are set. |
| `PORTFOLIO_URL` / `PROPOSAL_DEADLINE_MIN` | Portfolio link in proposals (left out when empty); minutes before falling back to Angad (default 25). |
| `PROPOSAL_MODEL` / `PROPOSAL_CRITIC_MODEL` | Model that writes proposals (a stronger one than the chat model is recommended) and the critic model. Empty = `OPENAI_MODEL` / `GEMINI_MODEL`. |
| `PROPOSAL_LLM_TIMEOUT_SECONDS` | Time limit for one proposal-writing AI call (default 120). |

### Database migrations and background jobs

The app applies [Alembic](https://alembic.sqlalchemy.org/) migrations from `app/migrations/` on startup, so deploys need no separate migrate step. A database created before Alembic is detected, brought up to the `0001` baseline, stamped, and then upgraded. To add a migration after changing `app/db.py`:

```bash
DATABASE_URL=sqlite:///./scratch.db .venv/bin/alembic upgrade head
DATABASE_URL=sqlite:///./scratch.db .venv/bin/alembic revision --autogenerate -m "describe change"
```

Slow work (reading WhatsApp files, drafting and revising proposals, owner emails) runs as rows in the `jobs` table, handled by a worker thread started with the app (`app/worker.py`). Failed jobs retry after 1, 3 and 9 minutes. A job past its deadline runs its fallback instead, and a job interrupted by a restart is picked up again after 5 minutes. The worker also runs the follow-up check every `FOLLOWUP_SWEEP_MINUTES`.

### Deploying to Azure

The pilot runs in the **Azure for Students** subscription, in resource group `angad-ai`. Container App `angad-ai-web` uses one Consumption replica so the in-process proposal worker can keep running. It listens on port 8000 and checks `/health` against PostgreSQL. Credentials are Container Apps secrets referenced from the revision's environment variables. The pilot runs the real AI (`MOCK_LLM=false`); set it to `true` on a new revision for a free smoke test.

**Automatic deploys.** On every merge to `main` the workflow runs the tests and evals, pushes the image to GHCR, creates a new revision of `angad-ai-web` (named `run-<run number>-<attempt>`) with that exact image (pinned by digest), waits until that revision is healthy and takes all traffic, and checks `/health`. Only the image changes; environment variables, secrets and scale stay as they are. Database migrations run on startup.

GitHub signs in to Azure without a stored password: a user-assigned managed identity, `angad-ai-github-deploy` in `angad-ai`, trusts this repo's `production` environment through OIDC and has Contributor on that resource group only. Set it up once (after `az login` and `gh auth login`):

```bash
bash scripts/github_deploy_setup.sh
```

The script refuses any subscription other than Azure for Students. It sets the secrets `AZURE_CLIENT_ID`, `AZURE_TENANT_ID` and `AZURE_SUBSCRIPTION_ID` and the variables `AZURE_RESOURCE_GROUP`, `AZURE_CONTAINERAPP_URL` and `AZURE_CONTAINERAPP_NAME`. The deploy job is skipped while `AZURE_CONTAINERAPP_NAME` is unset. To deploy without a merge: `gh workflow run deploy-azure.yml`. To roll back, activate the previous revision under **Container App → Revisions** in the portal.

#### App Service deployment

While the product is being built and tested, it runs on the Azure for Students subscription: hosting and the database are paid from its credit, and no card is on file, so nothing can be charged. When the credit or the 12 months run out, the resources stop until the subscription is upgraded. **Before real clients use it, move to a paid plan** (Azure pay-as-you-go, or Railway Hobby): the student offer is meant for learning and non-commercial use.

The AI runs on **OpenAI with your own API key** (prepaid credit). Azure OpenAI is supported too (`AI_PROVIDER=azure_openai` when running the setup script), but only on a subscription with real model quota: Azure for Students allows about 1,000 tokens per minute, less than a single proposal needs.

| Piece | Service | Approx. monthly cost |
| --- | --- | --- |
| App (Docker image, Always On so the job worker never sleeps) | Azure App Service, Linux B1, Canada Central | ~$13 from the student credit |
| Database | Azure PostgreSQL Flexible Server, Burstable B1ms, 32 GB, Canada Central | ~$13-16 from the credit (may be free for 12 months) |
| AI | OpenAI: `gpt-4o-mini` for chat, `gpt-4o` for proposals (in tests `gpt-4o-mini` marked third-party integrations as fully covered and proposed overlapping use cases) | pay per use from your OpenAI credit: about 5-10 cents per proposal on `gpt-4o`, under 1 cent for chat turns |

**One-time setup** (about 15 minutes):
1. Merge to `main` once so GitHub Actions builds the first image (`ghcr.io/sodhi-007/relayquote-sms-agent:<commit>`). The deploy step is skipped until Azure exists.
2. Make the image public: GitHub → your profile → **Packages** → `relayquote-sms-agent` → **Package settings** → **Change visibility** → Public. It contains only the code that is already public; no secrets.
3. In your own Terminal (not through an assistant, because it shows two secrets once), run:
   ```bash
   az login
   bash scripts/azure_setup.sh
   ```
   It creates the resource group `angad-ai`, the database, the App Service and all app settings. It asks for your OpenAI API key (hidden while you type), the alert email and the Gmail App Password (both optional), generates every other password and key itself, and connects GitHub deploys (publish profile secret plus `AZURE_WEBAPP_NAME` / `AZURE_WEBAPP_URL` variables). Re-running it keeps existing resources and secrets.
   If B1 quota is unavailable in Canada Central, check App Service quotas for **Azure for Students** in the portal. If Canada East has B1 quota, re-run with `APP_LOCATION=canadaeast bash scripts/azure_setup.sh`. This changes the location of the new App Service plan and keeps the existing database in Canada Central. If the first run created PostgreSQL but stopped before configuring the web app, the script reuses the matching credentials from `~/.angad-ai/postgres.txt` or asks for the database password privately.
4. Open `https://<your-app>.azurewebsites.net/health` (the first start takes a few minutes). Then turn on the real AI:
   `az webapp config appsettings set -g angad-ai -n <your-app> --settings MOCK_LLM=false`

**After that, every merge to `main` also deploys to App Service**: tests and evals run, the image is built and pushed, App Service switches to it, and the health check must pass. Database migrations run on startup.

Useful commands: `az webapp log tail -g angad-ai -n <your-app>` (live logs), `az webapp restart -g angad-ai -n <your-app>`, and the app settings under **App Service → Settings → Environment variables** in the portal. To use Azure OpenAI instead of OpenAI (on a subscription with quota), run `AI_PROVIDER=azure_openai bash scripts/azure_setup.sh`; if a model deployment fails for quota reasons, add another region, e.g. `AI_LOCATION=eastus`.

### Docker Build
```bash
docker build -t angad-ai-services-test .
```

The image includes pango and DejaVu fonts, which WeasyPrint needs to render proposal PDFs. On macOS, run `brew install pango` for local PDF rendering; without it the `.pdf` link returns 503 and WhatsApp gets the proposal link instead of the PDF.

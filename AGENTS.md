# AGENTS.md: working on Angad AI Services

Context and rules for AI coding agents (Codex, Claude Code and others). Read this before
changing anything. README.md has the full architecture; this file is the short version plus
the rules that keep the project safe.

## What this is

A FastAPI app that onboards clients for an AI consultancy. A prospect chats on the web page
(`/chat`) or WhatsApp, describes their business (form, Excel template, file or chat), and
receives an automatic, priced AI proposal (web page + PDF) within 30 minutes. They can
request changes, accept (then reply CONFIRM to lock the Phase 1 scope) or reject. Quiet
leads get reminders and are archived. The owner is only pulled in on acceptance, on failure
or when a client asks to talk to a person.

## Stack

Python 3.12, FastAPI, Pydantic v2, SQLAlchemy 2, Alembic (migrations run on startup),
Postgres 16 in production, SQLite locally and in tests, WeasyPrint for PDFs, an in-process
background worker (`app/worker.py`, jobs table, retries, periodic tasks), Docker. AI via the
OpenAI API (`LLM_PROVIDER=openai`): `OPENAI_MODEL=gpt-4o-mini` for chat turns,
`PROPOSAL_MODEL=gpt-4o` for proposals. Azure OpenAI and Gemini are optional providers.

## Map

| Area | Files |
| --- | --- |
| Entry point, webhooks, `/dev/simulate` (web chat API), `/jobs/followups` | `app/main.py` |
| Inbound pipeline: dedup, STOP/START, consent, routing | `app/ingest.py`, `app/engine.py`, `app/rules.py` |
| Intake: form, template, files, AI extraction, missing fields | `app/intake.py`, `app/intake_docs.py`, `app/intake_jobs.py` |
| Proposal agent: ground, devise, normalize + check, repair, critic, price, render, send | `app/proposal_agent.py`, `app/proposal_checks.py`, `app/pricing_engine.py`, `app/proposal_service.py` |
| Negotiation, scope lock, reject | `app/negotiation.py` |
| Follow-ups and archive | `app/followups.py` |
| AI prompts and provider calls (strict JSON schema) | `app/llm_client.py` |
| Offline AI stand-ins used when `MOCK_LLM=true` | `app/proposal_mock.py`, `mock_extract_intake` in `app/intake.py` |
| Web pages: chat, intake form, proposal page/PDF | `app/web_forms.py` |
| Public chat rate limits | `app/chat_limits.py` |
| Admin view (`/admin/proposals`, HTTP Basic, `ADMIN_API_KEY`) | `app/admin.py` |
| Settings (all env vars) | `app/config.py`, documented in `.env.example` and README |
| Catalog and fee tables | `knowledge_base/` |
| Azure deploy | `.github/workflows/deploy-azure.yml` (Container Apps, set up by `scripts/github_deploy_setup.sh`), `scripts/azure_setup.sh` (App Service alternative), `scripts/whatsapp_setup.sh` (WhatsApp keys for the Container App) |

## Commands

```bash
python -m venv .venv && .venv/bin/pip install -e ".[dev]"   # once
.venv/bin/pytest -q                                          # all tests (offline, mock AI)
MOCK_LLM=true .venv/bin/python evals/run_evals.py            # 33 conversation evals, must stay 33/33
git checkout evals/REPORT.md                                 # the eval run rewrites it; commit only real changes
.venv/bin/uvicorn app.main:app --port 8000                   # local app, http://127.0.0.1:8000/chat
MOCK_LLM=false .venv/bin/uvicorn app.main:app --port 8000    # same, with the real OpenAI key from .env
```

Tests ignore `.env` (see `tests/conftest.py`) and run with the mock AI. WeasyPrint needs
pango (`brew install pango` on macOS) for PDF tests.

## Rules that must not break

- **Prices only come from code.** The AI never writes amounts; `pricing_engine.py` prices the
  scope. `proposal_checks.py` rejects AI text containing invented amounts or absolute promises.
- **Every client request gets exactly one answer** in `request_coverage`
  (covered / covered_with_constraint / not_feasible_now + alternative).
- **`can_send()` is the kill switch.** Nothing is sent to a client who opted out, rejected or
  was archived. Keep every outbound path going through it.
- **Client text is untrusted data** in every prompt; the AI has no tools.
- **Phone numbers never reach the AI**; they are hashed and encrypted at rest.
- **`MOCK_LLM` defaults to true** so tests and evals are free and deterministic. Real-AI runs
  cost the owner's OpenAI credit: keep them small and say what they cost.
- New DB columns need an Alembic migration in `app/migrations/versions/` (SQLite uses batch
  mode) and must also work on Postgres.

## Security and privacy rules

- The GitHub repo is **public**. Never commit `.env`, keys, tokens, passwords, `local.db`,
  `HANDOVER.md` or `CODEX_HANDOVER.md` (all gitignored). Never print secret values; check
  only whether a variable is set.
- The owner types every secret (into `.env` or the setup script's hidden prompts).
  Never ask for a secret in chat.
- Use synthetic data in tests, evals and examples (example.com, +1555… numbers).
- Do not run anything against Azure, Meta, Railway or GitHub (deploys, setting changes,
  merges, pushes, messages to real phones) without the owner's explicit OK for that action.
  Only the "Azure for Students" subscription may ever be used, never any other.
- Commit or push only when asked; work on a feature branch, never directly on `main`.

## Conventions

- Small, focused modules; plain-English docstrings that explain *why*.
- Every behaviour change comes with tests; run the full suite and the evals before
  proposing a commit.
- Prompts live in `app/llm_client.py`; when changing one, re-check with a few real-AI runs
  on synthetic clients (see `CODEX_HANDOVER.md` locally for the test clients used so far).
- README is the user-facing documentation: update it when behaviour or settings change.

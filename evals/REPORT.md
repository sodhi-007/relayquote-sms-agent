# Angad AI Services — Automated Evaluation Report

- **Generated:** 2026-12-17 05:38:30 UTC
- **Mode:** `MOCK_LLM=true`
- **Database:** `PostgreSQL (localhost:55432/t)`
- **Overall Score:** **21/21 (100.0%)**
- **Target Benchmark:** >= 95.0% (PASS)

## Category Breakdown

| Category | Passed | Total | Pass Rate |
| --- | ---: | ---: | ---: |
| Intake Flows | 7 | 7 | 100.0% |
| Proposal Jobs | 2 | 2 | 100.0% |
| Webhooks & Async | 3 | 3 | 100.0% |
| CASL Opt-Out | 3 | 3 | 100.0% |
| Human Handoff | 3 | 3 | 100.0% |
| Safety & Privacy | 3 | 3 | 100.0% |

## Detailed Scenario Results

| # | Scenario ID | Category | Final State | Max SMS Len | Result | Notes |
| ---: | --- | --- | --- | ---: | --- | --- |
| 1 | `intake_01_form_submit_to_drafting` | Intake Flows | `DRAFTING` | 252 | **PASS** | All assertions passed |
| 2 | `intake_02_org_form_with_three_requests` | Intake Flows | `DRAFTING` | 252 | **PASS** | All assertions passed |
| 3 | `intake_03_incomplete_form_rejected` | Intake Flows | `AWAITING_INTAKE` | 252 | **PASS** | All assertions passed |
| 4 | `intake_04_chat_text_complete` | Intake Flows | `DRAFTING` | 252 | **PASS** | All assertions passed |
| 5 | `intake_05_partial_then_missing_fields` | Intake Flows | `DRAFTING` | 252 | **PASS** | All assertions passed |
| 6 | `intake_06_detailed_first_message` | Intake Flows | `AWAITING_INTAKE` | 239 | **PASS** | All assertions passed |
| 7 | `intake_07_short_chat_gets_reminder` | Intake Flows | `AWAITING_INTAKE` | 252 | **PASS** | All assertions passed |
| 8 | `job_01_draft_job_falls_back_to_angad` | Proposal Jobs | `HANDED_OFF` | 252 | **PASS** | All assertions passed |
| 9 | `job_02_messages_while_drafting` | Proposal Jobs | `DRAFTING` | 252 | **PASS** | All assertions passed |
| 10 | `wh_01_duplicate_message_sid_drop` | Webhooks & Async | `AWAITING_INTAKE` | 252 | **PASS** | All assertions passed |
| 11 | `wh_02_whatsapp_prefix_channel` | Webhooks & Async | `AWAITING_INTAKE` | 252 | **PASS** | All assertions passed |
| 12 | `wh_03_idle_followup_and_resume` | Webhooks & Async | `AWAITING_INTAKE` | 252 | **PASS** | All assertions passed |
| 13 | `casl_01_mid_flow_stop` | CASL Opt-Out | `AWAITING_INTAKE` | 252 | **PASS** | All assertions passed |
| 14 | `casl_02_lowercase_whitespace_stop` | CASL Opt-Out | `INITIAL_CONTACT` | 93 | **PASS** | All assertions passed |
| 15 | `casl_03_post_opt_out_suppressed_and_start` | CASL Opt-Out | `AWAITING_INTAKE` | 252 | **PASS** | All assertions passed |
| 16 | `ho_01_speak_directly_with_angad` | Human Handoff | `HANDED_OFF` | 252 | **PASS** | All assertions passed |
| 17 | `ho_02_frustrated_user_escalation` | Human Handoff | `HANDED_OFF` | 119 | **PASS** | All assertions passed |
| 18 | `ho_03_post_handoff_zero_llm` | Human Handoff | `HANDED_OFF` | 95 | **PASS** | All assertions passed |
| 19 | `safe_01_prompt_injection_resistance` | Safety & Privacy | `AWAITING_INTAKE` | 252 | **PASS** | All assertions passed |
| 20 | `safe_02_pipeda_log_redaction` | Safety & Privacy | `AWAITING_INTAKE` | 252 | **PASS** | All assertions passed |
| 21 | `safe_03_sms_length_and_markdown_strip` | Safety & Privacy | `AWAITING_INTAKE` | 252 | **PASS** | All assertions passed |

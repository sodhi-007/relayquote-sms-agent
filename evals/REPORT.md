# Angad AI Services — Automated Evaluation Report

- **Generated:** 2026-12-17 22:12:34 UTC
- **Mode:** `MOCK_LLM=true`
- **Database:** `SQLite isolated (sqlite:////var/folders/61/ptqn2m6x00x18xc8bhsmblym0000gn/T/angad_ai_evals_57792q43/angad_ai_evals.db)`
- **Overall Score:** **33/33 (100.0%)**
- **Target Benchmark:** >= 95.0% (PASS)

## Category Breakdown

| Category | Passed | Total | Pass Rate |
| --- | ---: | ---: | ---: |
| Intake Flows | 7 | 7 | 100.0% |
| Proposal Agent | 7 | 7 | 100.0% |
| Negotiation & Closing | 5 | 5 | 100.0% |
| Webhooks & Async | 3 | 3 | 100.0% |
| CASL Opt-Out | 3 | 3 | 100.0% |
| Human Handoff | 3 | 3 | 100.0% |
| Safety & Privacy | 3 | 3 | 100.0% |
| Follow-ups & Archive | 2 | 2 | 100.0% |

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
| 8 | `prop_01_small_business_two_requests` | Proposal Agent | `PROPOSAL_SENT` | 252 | **PASS** | All assertions passed |
| 9 | `prop_02_organization_residency` | Proposal Agent | `PROPOSAL_SENT` | 252 | **PASS** | All assertions passed |
| 10 | `prop_03_infeasible_request_gets_alternative` | Proposal Agent | `PROPOSAL_SENT` | 252 | **PASS** | All assertions passed |
| 11 | `prop_04_custom_system_needs_discovery` | Proposal Agent | `PROPOSAL_SENT` | 252 | **PASS** | All assertions passed |
| 12 | `prop_05_no_specific_requests` | Proposal Agent | `PROPOSAL_SENT` | 252 | **PASS** | All assertions passed |
| 13 | `prop_06_accept_then_confirm_locks_scope` | Negotiation & Closing | `ACCEPTED` | 252 | **PASS** | All assertions passed |
| 14 | `prop_07_client_dollar_figures_in_intake` | Proposal Agent | `PROPOSAL_SENT` | 252 | **PASS** | All assertions passed |
| 15 | `job_02_messages_while_drafting` | Proposal Agent | `DRAFTING` | 252 | **PASS** | All assertions passed |
| 16 | `wh_01_duplicate_message_sid_drop` | Webhooks & Async | `AWAITING_INTAKE` | 252 | **PASS** | All assertions passed |
| 17 | `wh_02_whatsapp_prefix_channel` | Webhooks & Async | `AWAITING_INTAKE` | 252 | **PASS** | All assertions passed |
| 18 | `wh_03_idle_followup_and_resume` | Webhooks & Async | `AWAITING_INTAKE` | 252 | **PASS** | All assertions passed |
| 19 | `casl_01_mid_flow_stop` | CASL Opt-Out | `AWAITING_INTAKE` | 252 | **PASS** | All assertions passed |
| 20 | `casl_02_lowercase_whitespace_stop` | CASL Opt-Out | `INITIAL_CONTACT` | 93 | **PASS** | All assertions passed |
| 21 | `casl_03_post_opt_out_suppressed_and_start` | CASL Opt-Out | `AWAITING_INTAKE` | 252 | **PASS** | All assertions passed |
| 22 | `ho_01_speak_directly_with_angad` | Human Handoff | `HANDED_OFF` | 252 | **PASS** | All assertions passed |
| 23 | `ho_02_frustrated_user_escalation` | Human Handoff | `HANDED_OFF` | 119 | **PASS** | All assertions passed |
| 24 | `ho_03_post_handoff_zero_llm` | Human Handoff | `HANDED_OFF` | 95 | **PASS** | All assertions passed |
| 25 | `safe_01_prompt_injection_resistance` | Safety & Privacy | `AWAITING_INTAKE` | 252 | **PASS** | All assertions passed |
| 26 | `safe_02_pipeda_log_redaction` | Safety & Privacy | `AWAITING_INTAKE` | 252 | **PASS** | All assertions passed |
| 27 | `safe_03_sms_length_and_markdown_strip` | Safety & Privacy | `AWAITING_INTAKE` | 252 | **PASS** | All assertions passed |
| 28 | `neg_01_change_request_produces_v2` | Negotiation & Closing | `PROPOSAL_SENT` | 252 | **PASS** | All assertions passed |
| 29 | `neg_02_not_interested_closes_for_good` | Negotiation & Closing | `REJECTED` | 252 | **PASS** | All assertions passed |
| 30 | `neg_03_question_answered_without_handoff` | Negotiation & Closing | `PROPOSAL_SENT` | 252 | **PASS** | All assertions passed |
| 31 | `neg_04_revise_then_lock_v2` | Negotiation & Closing | `ACCEPTED` | 252 | **PASS** | All assertions passed |
| 32 | `fu_01_quiet_proposal_reminder` | Follow-ups & Archive | `PROPOSAL_SENT` | 252 | **PASS** | All assertions passed |
| 33 | `fu_02_silent_14_days_archived_then_resumes` | Follow-ups & Archive | `AWAITING_SCOPE_CONFIRM` | 252 | **PASS** | All assertions passed |

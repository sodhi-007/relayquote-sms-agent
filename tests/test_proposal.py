"""Phase 2 proposal agent: checks, pricing, repair and critic rounds, retries, deadline and send guard."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.db import Conversation, Handoff, Job, Message, Proposal, get_session_factory, utcnow
from app.llm_client import LLMClient
from app.pricing_engine import calculate_proposal_pricing
from app.proposal_checks import normalize_draft, validate_draft
from app.proposal_mock import mock_devise_proposal
from app.schemas import (
    CriticVerdict,
    DevisedUseCase,
    DiscoveryItem,
    IntakeRecord,
    ProposalDraft,
    ProposalSizing,
    RequestCoverage,
    SpecificRequest,
    WeakAnswer,
)
from app.worker import run_pending_jobs
from test_pipeline import _INTAKE_PAYLOAD, test_client  # noqa: F401  (fixture)

REQUESTS = [
    SpecificRequest(id="R1", text="WhatsApp booking assistant"),
    SpecificRequest(id="R2", text="Patient data must stay in Canada"),
]
CATALOG = {"rag_knowledge_assistant"}


def _use_case(ref: str = "UC1", **overrides: Any) -> DevisedUseCase:
    data: dict[str, Any] = {
        "ref": ref,
        "catalog_id": None,
        "name": "Booking assistant",
        "problem_solved": "Front desk misses calls",
        "how_it_works": "Answers booking questions on WhatsApp and books slots in the calendar.",
        "complexity": "medium",
        "components": ["llm_fast", "webhook_integrations"],
        "integrations": ["Gmail"],
        "phase": 1,
        "addresses_requests": ["R1", "R2"],
    }
    data.update(overrides)
    return DevisedUseCase(**data)


def _draft(**overrides: Any) -> ProposalDraft:
    data: dict[str, Any] = {
        "executive_summary": "Start by automating bookings, then extend to patient follow-ups.",
        "use_cases": [_use_case()],
        "request_coverage": [
            RequestCoverage(request_id="R1", status="covered", use_case_ref="UC1", explanation="UC1 is the WhatsApp booking assistant."),
            RequestCoverage(
                request_id="R2",
                status="covered_with_constraint",
                use_case_ref="UC1",
                explanation="Hosted and stored in Canadian data centres.",
            ),
        ],
        "phase1_deliverables": ["Booking assistant live", "Calendar connected", "Staff handover"],
        "constraints": ["Calendar access"],
    }
    data.update(overrides)
    return ProposalDraft(**data)


# ---------------------------------------------------------------------------------------------
# Code checks
# ---------------------------------------------------------------------------------------------


def test_valid_draft_passes() -> None:
    assert validate_draft(_draft(), REQUESTS, CATALOG) == []


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({"request_coverage": []}, "Request R1 is not answered"),
        (
            {
                "request_coverage": [
                    RequestCoverage(request_id="R1", status="covered", use_case_ref="UC1", explanation="UC1 handles it fully."),
                    RequestCoverage(request_id="R1", status="covered", use_case_ref="UC1", explanation="UC1 handles it fully."),
                    RequestCoverage(request_id="R2", status="covered", use_case_ref="UC1", explanation="UC1 handles it fully."),
                ]
            },
            "R1 is answered 2 times",
        ),
        (
            {
                "request_coverage": [
                    RequestCoverage(request_id="R1", status="covered", use_case_ref="UC9", explanation="UC9 handles it fully."),
                    RequestCoverage(request_id="R2", status="not_feasible_now", explanation="Cannot be done reliably today."),
                ]
            },
            "points to UC9",
        ),
        (
            {
                "request_coverage": [
                    RequestCoverage(request_id="R1", status="covered", use_case_ref="UC1", explanation="UC1 handles it fully."),
                    RequestCoverage(request_id="R2", status="not_feasible_now", explanation="Cannot be done reliably today."),
                ]
            },
            "R2 is not_feasible_now and must offer an alternative",
        ),
        ({"use_cases": [_use_case(components=["blockchain"])]}, "unknown components"),
        ({"use_cases": [_use_case(catalog_id="made_up")]}, "not in the catalog"),
        ({"use_cases": [_use_case(phase=2)]}, "At least one use case must be in phase 1"),
        ({"phase1_deliverables": ["Just one"]}, "List 3-6 phase 1 deliverables"),
        ({"executive_summary": "All of this for only $4,000 total."}, "executive_summary mentions the amount '$4,000'"),
        ({"executive_summary": "Costs about 900 dollars a month."}, "executive_summary mentions the amount '900 dollars'"),
        ({"executive_summary": "We process reminders using private hosting."}, "outside the priced cloud scope"),
        ({"executive_summary": "We ensure correct responses."}, "absolute promise"),
        ({"executive_summary": "We guarantee 100% accuracy."}, "absolute promise"),
        ({"use_cases": [_use_case(), _use_case()]}, "duplicated: UC1"),
    ],
)
def test_checks_catch_each_problem(overrides: dict[str, Any], expected: str) -> None:
    errors = validate_draft(_draft(**overrides), REQUESTS, CATALOG)
    assert any(expected in e for e in errors), errors


def test_client_stated_amounts_may_be_quoted_but_invented_ones_may_not() -> None:
    client_text = "About $12k in invoices are more than 30 days overdue. Budget $3k-$6k."
    quoted = _draft(use_cases=[_use_case(problem_solved="About $12k in invoices are overdue.")])
    assert validate_draft(quoted, REQUESTS, CATALOG, client_text) == []
    invented = _draft(use_cases=[_use_case(problem_solved="Recovers $20k of overdue invoices.")])
    errors = validate_draft(invented, REQUESTS, CATALOG, client_text)
    assert any("'$20k'" in e for e in errors), errors


def test_volumes_are_not_mistaken_for_prices() -> None:
    draft = _draft(executive_summary="Handles about 600 orders and 10k documents a month for 12 staff.")
    assert validate_draft(draft, REQUESTS, CATALOG) == []


# ---------------------------------------------------------------------------------------------
# Pricing (deterministic, from knowledge_base/tech_stack_pricing.yaml)
# ---------------------------------------------------------------------------------------------


def test_pricing_splits_phases_and_adds_fixed_fees() -> None:
    draft = _draft(
        use_cases=[
            _use_case("UC1", integrations=["Gmail", "HubSpot"]),
            _use_case("UC2", name="Follow-ups", complexity="high", integrations=["gmail", "Slack"], phase=2, addresses_requests=[]),
        ],
        discovery_items=[DiscoveryItem(title="Legacy ERP", reason="Unknown API", request_id="R1")],
        sizing=ProposalSizing(monthly_volume=3000, compliance_flags=["canada_residency"]),
    )
    pricing = calculate_proposal_pricing(draft, IntakeRecord(team_size=5))

    assert pricing.client_type == "individual"
    # Phase 1: base 1,500 + UC1 medium 2,500 + Gmail & HubSpot 2 x 400 + Canada 800 + discovery 750
    assert pricing.phase1_build_usd == 1500 + 2500 + 800 + 800 + 750
    # Later: UC2 high 4,500 + Slack 400 (Gmail is already connected in phase 1)
    assert pricing.later_phases_build_usd == 4500 + 400
    assert pricing.total_build_usd == 11250
    assert pricing.monthly_retainer_usd == 350
    assert 0 < pricing.monthly_low_usd < pricing.monthly_high_usd
    assert any("fixed at $750" in n for n in pricing.notes)
    assert not any("early estimate" in n for n in pricing.notes)


def test_out_of_range_total_gets_a_scope_lock_note() -> None:
    big = _draft(
        use_cases=[_use_case(f"UC{i}", complexity="high", integrations=[f"System {i}"], addresses_requests=[]) for i in range(1, 6)],
        sizing=ProposalSizing(compliance_flags=["canada_residency", "pii_soc2"], hosting_mode="private_llm"),
    )
    pricing = calculate_proposal_pricing(big, IntakeRecord(team_size=200))
    assert pricing.client_type == "organization" and pricing.total_build_usd > 25000
    assert any("confirmed when the Phase 1 scope is locked" in n for n in pricing.notes)


# ---------------------------------------------------------------------------------------------
# The job, end to end (MOCK_LLM)
# ---------------------------------------------------------------------------------------------


def test_normalize_merges_a_duplicate_answer_keeping_the_more_cautious_one() -> None:
    draft = _draft(
        use_cases=[_use_case("UC1", addresses_requests=["R1"]), _use_case("UC2", name="Reminders", addresses_requests=[])],
        request_coverage=[
            RequestCoverage(request_id="R1", status="covered", use_case_ref="UC1", explanation="UC1 books slots on WhatsApp."),
            RequestCoverage(request_id="R2", status="covered", use_case_ref="UC1", explanation="Stored in Canadian data centres."),
            RequestCoverage(
                request_id="R2",
                status="covered_with_constraint",
                use_case_ref="UC2",
                explanation="UC2 runs in a Canadian cloud region.",
            ),
            RequestCoverage(request_id="R9", status="covered", use_case_ref="UC1", explanation="Something never asked for."),
        ],
    )
    notes = normalize_draft(draft, REQUESTS, "Patient data must stay in Canada")
    assert [(c.request_id, c.status, c.use_case_ref) for c in draft.request_coverage] == [
        ("R1", "covered", "UC1"),
        ("R2", "covered_with_constraint", "UC2"),
    ]
    assert draft.use_cases[1].addresses_requests == ["R2"]
    assert notes == ["merged a duplicate answer for R2", "dropped an answer to unknown request R9"]
    assert validate_draft(draft, REQUESTS, CATALOG) == []


@pytest.mark.parametrize(
    ("client_text", "keeps_residency", "keeps_private"),
    [
        ("Patient data must stay in Canada", True, False),
        ("We follow PIPEDA and need Canadian servers", True, False),
        ("Everything must be self-hosted on our own servers", False, True),
        ("TransCanada Freight, a logistics company in Montreal, Canada", False, False),
        ("A Shopify store; replies in French and English", False, False),
    ],
)
def test_normalize_removes_paid_add_ons_the_client_never_asked_for(
    client_text: str, keeps_residency: bool, keeps_private: bool
) -> None:
    draft = _draft(sizing=ProposalSizing(hosting_mode="private_llm", compliance_flags=["canada_residency", "pii_soc2"]))
    normalize_draft(draft, REQUESTS, client_text)
    assert ("canada_residency" in draft.sizing.compliance_flags) is keeps_residency
    assert "pii_soc2" in draft.sizing.compliance_flags
    assert (draft.sizing.hosting_mode == "private_llm") is keeps_private


def test_duplicate_answers_from_the_ai_no_longer_cost_a_repair_round(
    test_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    def devise_with_duplicate(self: LLMClient, payload: dict) -> ProposalDraft:
        draft = mock_devise_proposal(payload)
        draft.request_coverage.append(draft.request_coverage[0].model_copy())
        return draft

    def repair(self: LLMClient, *args: Any) -> ProposalDraft:
        raise AssertionError("a duplicate answer should be merged by code, not repaired")

    monkeypatch.setattr(LLMClient, "devise_proposal", devise_with_duplicate)
    monkeypatch.setattr(LLMClient, "repair_proposal", repair)
    _submit_intake(test_client, "+14165557010")
    run_pending_jobs()
    conversation, [proposal], _ = _state()
    assert conversation.workflow_step == "PROPOSAL_SENT"
    assert proposal.audit["rounds"] == [{"step": "devise", "errors": []}]
    assert proposal.audit["normalized"][0]["changes"] == ["merged a duplicate answer for R1"]


def _submit_intake(client: TestClient, phone: str, requests: str = "") -> None:
    token = client.post("/dev/simulate", json={"phone": phone, "body": "Hello"}).json()["form_token"]
    payload = dict(_INTAKE_PAYLOAD)
    if requests:
        payload["specific_requests"] = requests
    assert client.post(f"/intake/{token}", json=payload).status_code == 200


def _state() -> tuple[Conversation, list[Proposal], Job]:
    with get_session_factory()() as db:
        conversation = db.scalars(select(Conversation)).one()
        proposals = list(db.scalars(select(Proposal)).all())
        job = db.scalars(select(Job).where(Job.kind == "draft_proposal")).one()
        db.expunge_all()
        return conversation, proposals, job


def test_infeasible_and_discovery_requests_are_answered(test_client: TestClient) -> None:
    _submit_intake(test_client, "+14165557001", "Guarantee 100% booking accuracy\nConnect our legacy in-house ERP")
    run_pending_jobs()
    conversation, [proposal], _ = _state()
    assert conversation.workflow_step == "PROPOSAL_SENT"
    statuses = {c["request_id"]: c["status"] for c in proposal.draft["request_coverage"]}
    assert statuses == {"R1": "not_feasible_now", "R2": "covered_with_constraint"}
    assert proposal.draft["request_coverage"][0]["alternative"]
    assert [i["category"] for i in proposal.pricing["build_items"]].count("Discovery") == 1
    page = test_client.get(f"/proposal/{proposal.token}").text
    assert "Not feasible yet" in page and "Alternative:" in page and "Discovery: Connect a custom system" in page


def test_repair_round_fixes_an_unanswered_request(test_client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    def devise_missing_r2(self: LLMClient, payload: dict) -> ProposalDraft:
        draft = mock_devise_proposal(payload)
        draft.request_coverage = [c for c in draft.request_coverage if c.request_id != "R2"]
        return draft

    repairs: list[list[str]] = []

    def repair(self: LLMClient, payload: dict, previous: ProposalDraft, problems: list[str]) -> ProposalDraft:
        repairs.append(problems)
        return mock_devise_proposal(payload)

    monkeypatch.setattr(LLMClient, "devise_proposal", devise_missing_r2)
    monkeypatch.setattr(LLMClient, "repair_proposal", repair)
    _submit_intake(test_client, "+14165557002")
    run_pending_jobs()

    conversation, [proposal], _ = _state()
    assert conversation.workflow_step == "PROPOSAL_SENT"
    assert repairs == [["Request R2 is not answered; add exactly one request_coverage entry for it."]]
    assert [r["step"] for r in proposal.audit["rounds"]] == ["devise", "repair_1"]
    assert proposal.audit["rounds"][1]["errors"] == []


def test_critic_can_repair_an_omitted_workflow_without_flagging_a_request(
    test_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    issue = "State whether driver dispatch is included or deferred."

    def review(self, payload):
        assert payload["workflows"] and payload["use_cases"][0]["how_it_works"]
        return CriticVerdict(scope_issues=[issue])

    def repair(self, payload, previous, problems):
        assert issue in problems
        fixed = previous.model_copy(deep=True)
        fixed.constraints.append("Driver dispatch is outside Phase 1.")
        return fixed

    monkeypatch.setattr(LLMClient, "critique_proposal", review)
    monkeypatch.setattr(LLMClient, "repair_proposal", repair)
    _submit_intake(test_client, "+15555557009")
    run_pending_jobs()
    _, [proposal], _ = _state()
    assert proposal.audit["scope_issues"] == [issue]
    assert "Driver dispatch is outside Phase 1." in proposal.draft["constraints"]


def test_critic_flags_a_weak_answer_and_it_is_rewritten(test_client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        LLMClient,
        "critique_proposal",
        lambda self, review: CriticVerdict(weak_answers=[WeakAnswer(request_id="R1", problem="Too generic.")]),
    )

    def repair(self: LLMClient, payload: dict, previous: ProposalDraft, problems: list[str]) -> ProposalDraft:
        assert problems[0].startswith("R1: Too generic.")
        fixed = previous.model_copy(deep=True)
        fixed.request_coverage[0].explanation = "UC1 answers booking requests on WhatsApp and books the slot in Dentrix."
        return fixed

    monkeypatch.setattr(LLMClient, "repair_proposal", repair)
    _submit_intake(test_client, "+14165557003")
    run_pending_jobs()
    _, [proposal], _ = _state()
    assert proposal.audit["critic"] == [{"request_id": "R1", "problem": "Too generic."}]
    assert proposal.draft["request_coverage"][0]["explanation"].startswith("UC1 answers booking requests")


def test_critic_failure_never_blocks_a_valid_draft(test_client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken_critic(self: LLMClient, review: dict) -> CriticVerdict:
        raise httpx.ReadTimeout("slow")

    monkeypatch.setattr(LLMClient, "critique_proposal", broken_critic)
    _submit_intake(test_client, "+14165557004")
    run_pending_jobs()
    conversation, [proposal], _ = _state()
    assert conversation.workflow_step == "PROPOSAL_SENT" and proposal.audit["critic_error"] == "ReadTimeout"


def test_ai_outage_is_retried_then_succeeds(test_client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = {"n": 0}
    real_devise = LLMClient.devise_proposal

    def flaky(self: LLMClient, payload: dict) -> ProposalDraft:
        calls["n"] += 1
        if calls["n"] == 1:
            raise httpx.ConnectError("provider down")
        return real_devise(self, payload)

    monkeypatch.setattr(LLMClient, "devise_proposal", flaky)
    _submit_intake(test_client, "+14165557005")
    run_pending_jobs()
    conversation, proposals, job = _state()
    assert conversation.workflow_step == "DRAFTING" and proposals == []
    assert job.status == "queued" and job.attempts == 1 and "ConnectError" in job.last_error

    run_pending_jobs(now=utcnow() + timedelta(seconds=61))
    conversation, [proposal], job = _state()
    assert conversation.workflow_step == "PROPOSAL_SENT" and job.status == "done" and proposal.audit["attempt"] == 2


def test_draft_that_never_passes_falls_back_to_angad_at_the_deadline(
    test_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    def always_bad(self: LLMClient, payload: dict, *args: Any) -> ProposalDraft:
        draft = mock_devise_proposal(payload)
        draft.executive_summary = "Only $99!"
        return draft

    monkeypatch.setattr(LLMClient, "devise_proposal", always_bad)
    monkeypatch.setattr(LLMClient, "repair_proposal", always_bad)
    _submit_intake(test_client, "+14165557006")
    run_pending_jobs()
    _, proposals, job = _state()
    assert proposals == [] and job.status == "queued" and "Draft failed checks" in job.last_error

    run_pending_jobs(now=utcnow() + timedelta(minutes=26))
    conversation, proposals, job = _state()
    assert conversation.workflow_step == "HANDED_OFF" and job.status == "failed" and proposals == []
    with get_session_factory()() as db:
        handoff = db.scalars(select(Handoff)).one()
        assert handoff.reason == "PROPOSAL_FAILOVER" and "Draft failed checks" in handoff.summary
        assert "R1. WhatsApp booking assistant" in handoff.summary
    replay = test_client.post("/dev/simulate", json={"phone": "+14165557006", "body": "DONE"}).json()
    assert replay["handed_off"] is True


def test_stop_while_drafting_means_nothing_is_sent(test_client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    real_devise = LLMClient.devise_proposal

    def client_stops_meanwhile(self: LLMClient, payload: dict) -> ProposalDraft:
        test_client.post("/dev/simulate", json={"phone": "+14165557007", "body": "STOP"})
        return real_devise(self, payload)

    monkeypatch.setattr(LLMClient, "devise_proposal", client_stops_meanwhile)
    _submit_intake(test_client, "+14165557007")
    run_pending_jobs()
    conversation, [proposal], job = _state()
    assert conversation.consent_status == "OPTED_OUT" and conversation.workflow_step == "DRAFTING"
    assert proposal.status == "DISCARDED" and job.status == "done"
    assert test_client.get(f"/proposal/{proposal.token}").status_code == 404


def test_retry_after_a_crash_reuses_the_proposal_and_sends_once(
    test_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    devise_calls = {"n": 0}
    real_devise = LLMClient.devise_proposal

    def counting(self: LLMClient, payload: dict) -> ProposalDraft:
        devise_calls["n"] += 1
        return real_devise(self, payload)

    crashes = {"n": 0}
    import app.proposal_agent as agent

    real_send = agent.send_proposal

    def crash_once(*args: Any, **kwargs: Any) -> None:
        if crashes["n"] == 0:
            crashes["n"] += 1
            raise RuntimeError("worker restarted")
        real_send(*args, **kwargs)

    monkeypatch.setattr(LLMClient, "devise_proposal", counting)
    monkeypatch.setattr(agent, "send_proposal", crash_once)
    _submit_intake(test_client, "+14165557008")
    run_pending_jobs()
    _, [proposal], job = _state()
    assert proposal.status == "READY" and job.status == "queued"

    run_pending_jobs(now=utcnow() + timedelta(seconds=61))
    run_pending_jobs(now=utcnow() + timedelta(minutes=5))  # nothing left to do
    conversation, [proposal], job = _state()
    assert devise_calls["n"] == 1  # the stored draft was reused, not regenerated
    assert proposal.status == "SENT" and conversation.workflow_step == "PROPOSAL_SENT" and job.status == "done"


def test_pdf_route_reports_when_pdf_engine_is_missing(test_client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.proposal_service import PdfUnavailable

    _submit_intake(test_client, "+14165557009")
    run_pending_jobs()
    _, [proposal], _ = _state()

    def no_engine(*args: Any, **kwargs: Any) -> bytes:
        raise PdfUnavailable("pango missing")

    monkeypatch.setattr("app.web_forms.render_proposal_pdf", no_engine)
    assert test_client.get(f"/proposal/{proposal.token}.pdf").status_code == 503
    assert test_client.get(f"/proposal/{proposal.token}").status_code == 200


def test_ai_never_sees_the_phone_number(test_client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[dict] = []
    real_devise = LLMClient.devise_proposal

    def spy(self: LLMClient, payload: dict) -> ProposalDraft:
        seen.append(payload)
        return real_devise(self, payload)

    monkeypatch.setattr(LLMClient, "devise_proposal", spy)
    _submit_intake(test_client, "+14165557010")
    run_pending_jobs()
    blob = repr(seen)
    assert "4165557010" not in blob and "Maple Dental" in blob
    with get_session_factory()() as db:
        outbound = db.scalars(select(Message).where(Message.direction == "OUTBOUND")).all()
        assert not any("/proposal/" in m.body for m in outbound)  # web chat: nothing pushed; DONE shows it


@pytest.mark.parametrize(
    ("constraint", "flagged"),
    [
        ("Strict data residency requires private hosting, which is not included in this scope.", False),
        ("This proposal does not include private hosting.", False),
        ("A self-hosted model is available as a separate quote.", False),
        ("We will use private hosting for the model.", True),
        ("UC1 runs via a private LLM in your office.", True),
    ],
)
def test_private_hosting_check_flags_promises_but_not_refusals(constraint: str, flagged: bool) -> None:
    errors = validate_draft(_draft(constraints=[constraint]), REQUESTS, CATALOG)
    assert any("private hosting" in e for e in errors) is flagged

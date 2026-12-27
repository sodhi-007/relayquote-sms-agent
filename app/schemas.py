"""Pydantic v2 contracts for Angad AI Services intake, RAG analysis, pricing, web forms, and APIs."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field

ClientType = Literal["individual", "organization"]
ComplexityTier = Literal["low", "medium", "high"]
VolumeBucket = Literal["low", "medium", "high", "enterprise"]
HostingMode = Literal["cloud", "private_llm"]


class UseCaseRecord(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: str
    name: str
    summary: str
    audience: list[ClientType] = Field(default_factory=lambda: ["individual", "organization"])
    tags: list[str] = Field(default_factory=list)
    complexity: ComplexityTier = "medium"
    components: list[str] = Field(default_factory=list)


class SizingParameters(BaseModel):
    """Normalized sizing inputs consumed by the pure-Python pricing engine."""

    model_config = ConfigDict(extra="ignore")

    monthly_volume: int = Field(default=2000, ge=100, le=5_000_000)
    volume_bucket: VolumeBucket = "low"
    integrations_count: int = Field(default=2, ge=0, le=30)
    hosting_mode: HostingMode = "cloud"
    compliance_flags: list[str] = Field(default_factory=list)
    timeline: str = "30 days"
    budget_band: str = ""
    kb_size: str = "small"


RequestSource = Literal["form", "document", "message"]
IntakeSource = Literal["form", "whatsapp_file", "text"]


class SpecificRequest(BaseModel):
    """One specific thing the client asked for. Every request must be answered in the proposal."""

    model_config = ConfigDict(extra="ignore")

    id: str  # R1, R2, ...
    text: str = Field(min_length=1, max_length=400)
    source: RequestSource = "form"


class IntakeRecord(BaseModel):
    """The client's business details, from the form, a returned template file, or chat text."""

    model_config = ConfigDict(extra="ignore")

    business_name: str = ""
    business_description: str = ""
    workflows: str = ""
    pain_points: str = ""
    team_size: Optional[int] = Field(default=None, ge=1, le=1_000_000)
    systems_used: list[str] = Field(default_factory=list)
    monthly_volume: str = ""
    compliance: str = ""
    timeline: str = ""
    budget: str = ""
    specific_requests: list[SpecificRequest] = Field(default_factory=list)


class ExtractedIntake(BaseModel):
    """What the AI extracts from a document or message. Empty strings / nulls mean "not stated"."""

    model_config = ConfigDict(extra="ignore")

    business_name: str = ""
    business_description: str = ""
    workflows: str = ""
    pain_points: str = ""
    team_size: Optional[int] = None
    systems_used: list[str] = Field(default_factory=list)
    monthly_volume: str = ""
    compliance: str = ""
    timeline: str = ""
    budget: str = ""
    specific_requests: list[str] = Field(default_factory=list)


class IntakeFormInput(BaseModel):
    """The /intake/{token} web form. Required fields match REQUIRED_INTAKE_FIELDS."""

    model_config = ConfigDict(extra="ignore")

    business_name: str = Field(default="", max_length=160)
    business_description: str = Field(min_length=10, max_length=2000)
    workflows: str = Field(min_length=5, max_length=2000)
    pain_points: str = Field(min_length=5, max_length=2000)
    team_size: int = Field(ge=1, le=1_000_000)
    systems_used: str = Field(min_length=2, max_length=600)
    monthly_volume: str = Field(default="", max_length=200)
    compliance: str = Field(default="", max_length=400)
    timeline: str = Field(default="", max_length=200)
    budget: str = Field(default="", max_length=200)
    specific_requests: str = Field(default="", max_length=3000)


class InboundMedia(BaseModel):
    """A file or photo sent in chat (WhatsApp). Downloaded later by a background job."""

    kind: Literal["document", "image"]
    media_id: str = Field(min_length=1, max_length=200)
    mime_type: str = Field(default="", max_length=200)
    filename: str = Field(default="", max_length=240)


class PricingLineItem(BaseModel):
    category: str
    item: str
    detail: str
    amount_usd: int


# ---------------------------------------------------------------------------------------------
# Proposal agent (Phase 2). The AI writes a ProposalDraft; code checks it and prices it.
# Field limits are enforced by app/proposal_checks.py (with a repair round), not by the schema,
# so a slightly long answer can be fixed instead of discarding the whole draft.
# ---------------------------------------------------------------------------------------------

CoverageStatus = Literal["covered", "covered_with_constraint", "not_feasible_now"]
ComplianceFlag = Literal["canada_residency", "pii_soc2"]


class DevisedUseCase(BaseModel):
    model_config = ConfigDict(extra="ignore")

    ref: str  # UC1, UC2, ...
    catalog_id: Optional[str] = None  # null for a use case not in the catalog
    name: str
    problem_solved: str  # must point at a pain point from the intake
    how_it_works: str
    complexity: ComplexityTier
    components: list[str] = Field(default_factory=list)  # only the known components
    integrations: list[str] = Field(default_factory=list)  # client systems involved
    phase: Literal[1, 2] = 1
    addresses_requests: list[str] = Field(default_factory=list)  # R ids


class RequestCoverage(BaseModel):
    model_config = ConfigDict(extra="ignore")

    request_id: str
    status: CoverageStatus
    use_case_ref: Optional[str] = None
    explanation: str
    alternative: str = ""  # required when status is not_feasible_now


class DiscoveryItem(BaseModel):
    model_config = ConfigDict(extra="ignore")

    title: str
    reason: str
    request_id: Optional[str] = None


class ProposalSizing(BaseModel):
    model_config = ConfigDict(extra="ignore")

    monthly_volume: int = Field(default=2000, ge=0)
    hosting_mode: HostingMode = "cloud"
    compliance_flags: list[ComplianceFlag] = Field(default_factory=list)


class RevisionNote(BaseModel):
    """How a revised proposal handled one requested change (C1, C2, ...)."""

    change_id: str
    outcome: Literal["done", "partly", "not_possible"]
    explanation: str


class ProposalDraft(BaseModel):
    model_config = ConfigDict(extra="ignore")

    executive_summary: str
    use_cases: list[DevisedUseCase]
    request_coverage: list[RequestCoverage] = Field(default_factory=list)
    discovery_items: list[DiscoveryItem] = Field(default_factory=list)
    constraints: list[str] = Field(default_factory=list)
    assumptions: list[str] = Field(default_factory=list)
    phase1_deliverables: list[str] = Field(default_factory=list)
    sizing: ProposalSizing = Field(default_factory=ProposalSizing)
    # Revisions only: exactly one note per change the client asked for.
    revision_notes: list[RevisionNote] = Field(default_factory=list)


ReplyIntentKind = Literal["change", "question", "accept", "reject", "unclear"]


class ProposalReplyIntent(BaseModel):
    """What a client's free-text reply to a sent proposal means (the AI only classifies)."""

    model_config = ConfigDict(extra="ignore")

    kind: ReplyIntentKind
    changes: list[str] = Field(default_factory=list)  # each change to existing scope, one sentence
    new_requests: list[str] = Field(default_factory=list)  # new things the client now asks for
    drop_requests: list[str] = Field(default_factory=list)  # R ids the client no longer wants
    answer: str = ""  # for a question: answered only from the proposal; "" if it does not say


class WeakAnswer(BaseModel):
    request_id: str
    problem: str


class CriticVerdict(BaseModel):
    """Second opinion on whether each request's answer really addresses it."""

    weak_answers: list[WeakAnswer] = Field(default_factory=list)
    scope_issues: list[str] = Field(default_factory=list)


class ProposalLineItem(PricingLineItem):
    phase: Literal[1, 2] = 1


class ProposalPricing(BaseModel):
    currency: str = "USD"
    client_type: ClientType
    build_items: list[ProposalLineItem]
    phase1_build_usd: int
    later_phases_build_usd: int
    total_build_usd: int
    monthly_items: list[PricingLineItem]
    monthly_low_usd: int
    monthly_high_usd: int
    monthly_retainer_usd: int
    notes: list[str] = Field(default_factory=list)


class QuoteCalculation(BaseModel):
    currency: str = "USD"
    client_type: ClientType
    selected_use_cases: list[UseCaseRecord]
    additional_use_cases: list[UseCaseRecord]
    sizing_params: SizingParameters
    tech_stack_breakdown: list[PricingLineItem]
    service_fee_breakdown: list[PricingLineItem]
    monthly_tech_low_usd: int
    monthly_tech_high_usd: int
    monthly_tech_est_usd: int
    onetime_build_usd: int
    monthly_retainer_usd: int


class QuoteDetailResponse(BaseModel):
    quote_ref: str
    token: str
    client_type: ClientType
    currency: str = "USD"
    selected_use_cases: list[dict[str, Any]]
    additional_use_cases: list[dict[str, Any]]
    additional_use_cases_heading: str
    sizing_params: dict[str, Any]
    tech_stack_breakdown: list[dict[str, Any]]
    service_fee_breakdown: list[dict[str, Any]]
    monthly_tech_low_usd: int
    monthly_tech_high_usd: int
    monthly_tech_est_usd: int
    onetime_build_usd: int
    monthly_retainer_usd: int
    created_at: str


class SimulateRequest(BaseModel):
    phone: str = Field(min_length=3, max_length=40)
    body: str = Field(max_length=4000)  # one chat message; long documents go through the form
    message_sid: Optional[str] = Field(default=None, max_length=128)
    tenant_id: Optional[str] = Field(default=None, max_length=128)


class ChatHistoryRequest(BaseModel):
    phone: str = Field(min_length=3, max_length=40)
    tenant_id: Optional[str] = Field(default=None, max_length=128)


class ChatHistoryItem(BaseModel):
    role: Literal["user", "agent", "proposal"]
    text: str
    at: datetime


class ChatHistoryResponse(BaseModel):
    workflow_step: str
    consent_status: str
    items: list[ChatHistoryItem] = Field(default_factory=list)
    # The latest automatic message (e.g. the confirmation after the web form). The web chat has
    # no phone route, so it is not stored as a message; the page shows it when it changes.
    pending_prompt: Optional[str] = None


class ReplyButton(BaseModel):
    """A quick reply: a WhatsApp reply button, or a chip in the web chat. A tap sends ``title``."""

    id: str
    title: str = Field(max_length=20)


class SimulateResponse(BaseModel):
    conversation_id: str
    tenant_id: str
    reply: str
    reply_buttons: list[ReplyButton] = Field(default_factory=list)
    workflow_step: str
    consent_status: str
    client_type: Optional[str] = None
    form_token: Optional[str] = None
    form_url: Optional[str] = None
    quote_token: Optional[str] = None
    quote_url: Optional[str] = None
    quote_ref: Optional[str] = None
    collected_fields: dict[str, Any] = Field(default_factory=dict)
    handed_off: bool = False
    handoff_reason: Optional[str] = None
    deduplicated: bool = False
    llm_called: bool = False


class FollowupRequest(BaseModel):
    """Run the follow-up sweep now (it also runs from the worker every FOLLOWUP_SWEEP_MINUTES)."""

    tenant_id: Optional[str] = Field(default=None, max_length=128)
    dry_run: bool = False  # report what is due without sending or archiving


class FollowupItem(BaseModel):
    conversation_id: str
    tenant_id: str
    phone_masked: str
    workflow_step: str  # the step before this action
    action: Literal["reminder_1", "reminder_2", "archived"]
    nudge_text: str = ""
    delivered: bool = False
    channel: str = ""  # whatsapp_text | whatsapp_template | sms | web, or why it was not sent


class FollowupResponse(BaseModel):
    count: int
    reminders: int
    archived: int
    dry_run: bool = False
    nudges: list[FollowupItem]

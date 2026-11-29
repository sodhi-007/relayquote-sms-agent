"""Pydantic v2 contracts for Angad AI Services intake, RAG analysis, pricing, web forms, and APIs."""

from __future__ import annotations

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


class IndividualRequirementsInput(BaseModel):
    model_config = ConfigDict(extra="ignore")

    name: str = Field(min_length=1, max_length=120)
    role: str = Field(min_length=1, max_length=120)
    team_size: int = Field(default=1, ge=1, le=10)
    bottlenecks: str = Field(min_length=2, max_length=2000)
    daily_tools: list[str] = Field(default_factory=list)
    other_tools: str = Field(default="", max_length=500)
    goal_30_day: str = Field(min_length=2, max_length=1000)
    monthly_volume: str = Field(default="1000", max_length=120)
    timeline: str = Field(default="30 days", max_length=120)
    budget_band: str = Field(default="$2k-$5k", max_length=120)


class OrgRequirementsInput(BaseModel):
    model_config = ConfigDict(extra="ignore")

    company_name: str = Field(min_length=1, max_length=160)
    industry: str = Field(min_length=1, max_length=120)
    total_headcount: int = Field(default=25, ge=11, le=1_000_000)
    expected_ai_users: int = Field(default=15, ge=11, le=1_000_000)
    target_departments: list[str] = Field(default_factory=list)
    workflow_notes: str = Field(min_length=2, max_length=2500)
    existing_tech_stack: str = Field(min_length=2, max_length=1500)
    compliance_needs: list[str] = Field(default_factory=list)
    hosting_preference: HostingMode = "cloud"
    monthly_volume: str = Field(default="15000", max_length=120)
    kb_size: str = Field(default="medium", max_length=120)
    kpis_timeline: str = Field(default="60 days", max_length=1000)


class ClientClassificationResult(BaseModel):
    model_config = ConfigDict(extra="ignore")

    client_type: Optional[ClientType] = None
    team_size: Optional[int] = None
    human_requested: bool = False
    frustrated: bool = False


class RequirementsAnalysisResult(BaseModel):
    model_config = ConfigDict(extra="ignore")

    selected_use_case_ids: list[str] = Field(default_factory=list)
    additional_use_case_ids: list[str] = Field(default_factory=list)
    clarifying_questions: list[str] = Field(default_factory=list)
    sizing: SizingParameters = Field(default_factory=SizingParameters)
    summary: str = ""


class ClarifyingPlanResult(BaseModel):
    model_config = ConfigDict(extra="ignore")

    clarifying_questions: list[str] = Field(default_factory=list)
    focus_notes: str = ""


class ClarificationTurnResult(BaseModel):
    model_config = ConfigDict(extra="ignore")

    monthly_volume: Optional[int] = None
    integrations_count: Optional[int] = None
    hosting_mode: Optional[HostingMode] = None
    compliance_flags: list[str] = Field(default_factory=list)
    timeline: Optional[str] = None
    ready_to_quote: bool = False
    next_question: Optional[str] = None
    human_requested: bool = False
    frustrated: bool = False


class PricingLineItem(BaseModel):
    category: str
    item: str
    detail: str
    amount_usd: int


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
    body: str
    message_sid: Optional[str] = Field(default=None, max_length=128)
    tenant_id: Optional[str] = Field(default=None, max_length=128)


class SimulateResponse(BaseModel):
    conversation_id: str
    tenant_id: str
    reply: str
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
    idle_hours: float = Field(default=24.0, ge=0.0)
    tenant_id: Optional[str] = Field(default=None, max_length=128)


class FollowupItem(BaseModel):
    conversation_id: str
    tenant_id: str
    phone_masked: str
    workflow_step: str
    nudge_text: str


class FollowupResponse(BaseModel):
    count: int
    nudges: list[FollowupItem]

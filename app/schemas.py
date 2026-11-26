"""Pydantic v2 contracts for LLM structured extraction, BMS submission, and FastAPI endpoints."""

from __future__ import annotations

from typing import Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field


class ExtractedQuoteFields(BaseModel):
    """Candidate fields extracted by the LLM before pure-Python underwriting validation."""

    model_config = ConfigDict(extra="ignore")

    postal_code: Optional[str] = Field(
        default=None, description="Candidate Canadian/Ontario postal code (e.g., M5V 2T6)."
    )
    driver_age: Optional[int] = Field(
        default=None, description="Candidate primary driver age as an integer."
    )
    licence_class: Optional[str] = Field(
        default=None, description="Candidate Ontario licence class (G1, G2, or G)."
    )
    vehicle_year: Optional[int] = Field(
        default=None, description="Candidate 4-digit vehicle model year."
    )
    vehicle_make_model: Optional[str] = Field(
        default=None, description="Candidate vehicle make and model (e.g., Honda Civic)."
    )
    at_fault_claims_5yr: Optional[int] = Field(
        default=None, description="Candidate number of at-fault claims in the last 5 years."
    )


class LLMExtractionResult(BaseModel):
    """Strict structured output contract returned by OpenAI, Gemini, or MOCK_LLM."""

    model_config = ConfigDict(extra="ignore")

    extracted_fields: ExtractedQuoteFields = Field(default_factory=ExtractedQuoteFields)
    advice_requested: bool = Field(
        default=False,
        description="True if customer asks for coverage advice, limits, deductibles, or policy interpretation.",
    )
    human_requested: bool = Field(
        default=False,
        description="True if customer asks to speak with a human or licensed broker.",
    )
    frustrated: bool = Field(
        default=False,
        description="True if customer expresses clear frustration or anger.",
    )
    handoff_reason: Optional[str] = Field(default=None)
    suggested_reply: Optional[str] = Field(default=None)


class ValidatedQuotePayload(BaseModel):
    """Strictly validated 6-field Ontario auto pre-quote payload submitted to the BMS."""

    postal_code: str = Field(min_length=6, max_length=7)
    driver_age: int = Field(ge=16, le=100)
    licence_class: Literal["G1", "G2", "G"]
    vehicle_year: int = Field(ge=1985, le=2027)
    vehicle_make_model: str = Field(min_length=2, max_length=60)
    at_fault_claims_5yr: int = Field(ge=0, le=10)


class SimulateRequest(BaseModel):
    phone: str = Field(min_length=3, max_length=32)
    body: str
    message_sid: Optional[str] = Field(default=None, max_length=128)
    tenant_id: Optional[str] = Field(default=None, max_length=128)


class SimulateResponse(BaseModel):
    conversation_id: str
    tenant_id: str
    reply: str
    workflow_step: str
    consent_status: str
    collected_fields: dict[str, Any]
    missing_fields: list[str]
    handed_off: bool
    handoff_reason: Optional[str] = None
    bms_quote_id: Optional[str] = None
    deduplicated: bool = False
    llm_called: bool = False


class FollowupRequest(BaseModel):
    idle_hours: float = Field(default=24.0, ge=0.0)
    tenant_id: Optional[str] = Field(default=None, max_length=128)


class FollowupItem(BaseModel):
    conversation_id: str
    tenant_id: str
    phone_masked: str
    missing_fields: list[str]
    nudge_text: str


class FollowupResponse(BaseModel):
    count: int
    nudges: list[FollowupItem]


class MockBMSQuoteRequest(BaseModel):
    conversation_id: str
    tenant_id: str
    fields: ValidatedQuotePayload


class MockBMSQuoteResponse(BaseModel):
    bms_quote_id: str
    idempotency_key: str
    status: str
    deduplicated: bool

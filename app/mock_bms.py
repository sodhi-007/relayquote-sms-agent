"""Station 5: Idempotent Mock Legacy BMS Router (POST /mock-bms/quotes)."""

from __future__ import annotations

import uuid
from typing import Optional

from fastapi import APIRouter, Depends, Header, HTTPException
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.db import BMSSubmission, get_db
from app.rules import get_logger
from app.schemas import MockBMSQuoteRequest, MockBMSQuoteResponse

logger = get_logger("relayquote.mock_bms")
router = APIRouter(prefix="/mock-bms", tags=["mock-bms"])


def submit_bms_quote(
    db: Session,
    idempotency_key: str,
    payload: MockBMSQuoteRequest,
) -> MockBMSQuoteResponse:
    """Persist a BMS quote submission idempotently keyed by Idempotency-Key."""
    existing = db.scalar(
        select(BMSSubmission).where(BMSSubmission.idempotency_key == idempotency_key)
    )
    if existing is not None:
        logger.info(
            "Returning existing BMS quote for duplicate Idempotency-Key",
            extra={
                "conversation_id": str(existing.conversation_id),
                "tenant_id": existing.tenant_id,
                "workflow_step": "QUOTED",
                "llm_called": False,
                "event": "bms_idempotent_replay",
            },
        )
        return MockBMSQuoteResponse(
            bms_quote_id=existing.bms_quote_id,
            idempotency_key=existing.idempotency_key,
            status="SUBMITTED",
            deduplicated=True,
        )

    bms_quote_id = f"RQ-ON-{uuid.uuid4().hex[:8].upper()}"
    record = BMSSubmission(
        tenant_id=payload.tenant_id,
        idempotency_key=idempotency_key,
        conversation_id=uuid.UUID(payload.conversation_id),
        payload=payload.fields.model_dump(),
        bms_quote_id=bms_quote_id,
    )
    db.add(record)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        winner = db.scalar(
            select(BMSSubmission).where(BMSSubmission.idempotency_key == idempotency_key)
        )
        if winner is None:
            raise
        return MockBMSQuoteResponse(
            bms_quote_id=winner.bms_quote_id,
            idempotency_key=winner.idempotency_key,
            status="SUBMITTED",
            deduplicated=True,
        )

    logger.info(
        "Submitted validated pre-quote to mock BMS",
        extra={
            "conversation_id": payload.conversation_id,
            "tenant_id": payload.tenant_id,
            "workflow_step": "QUOTED",
            "llm_called": False,
            "event": "bms_quote_created",
        },
    )
    return MockBMSQuoteResponse(
        bms_quote_id=bms_quote_id,
        idempotency_key=idempotency_key,
        status="SUBMITTED",
        deduplicated=False,
    )


@router.post("/quotes", response_model=MockBMSQuoteResponse)
def create_mock_bms_quote(
    payload: MockBMSQuoteRequest,
    idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
    db: Session = Depends(get_db),
) -> MockBMSQuoteResponse:
    """FR-6.1 / FR-6.3: Idempotent mock legacy BMS endpoint requiring Idempotency-Key header."""
    if not idempotency_key or not idempotency_key.strip():
        raise HTTPException(
            status_code=400,
            detail="Missing required Idempotency-Key HTTP header.",
        )
    return submit_bms_quote(db, idempotency_key.strip(), payload)

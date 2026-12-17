"""Durable PostgreSQL 16 / SQLite State Layer (SQLAlchemy 2.0, multi-tenant)."""

from __future__ import annotations

import uuid
from collections.abc import Generator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from alembic import command as alembic_command
from alembic.config import Config as AlembicConfig
from sqlalchemy import (
    JSON,
    Boolean,
    Connection,
    DateTime,
    Engine,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    create_engine,
    inspect,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import (
    DeclarativeBase,
    Mapped,
    Session,
    mapped_column,
    relationship,
    sessionmaker,
)

from app.config import get_settings, normalize_database_url

DEFAULT_TENANT_ID = "angad-ai-services"


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


JSONBType = JSON().with_variant(JSONB(), "postgresql")


class Base(DeclarativeBase):
    pass


class Conversation(Base):
    __tablename__ = "conversations"
    __table_args__ = (
        UniqueConstraint("tenant_id", "phone_hash", name="uq_conversations_tenant_phone"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[str] = mapped_column(
        String(128), nullable=False, default=DEFAULT_TENANT_ID, index=True
    )
    phone_hash: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    phone_masked: Mapped[str] = mapped_column(String(32), nullable=False, default="***")
    phone_encrypted: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    twilio_from_encrypted: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    consent_status: Mapped[str] = mapped_column(String(32), nullable=False, default="OPTED_IN")
    consent_updated_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    workflow_step: Mapped[str] = mapped_column(
        String(32), nullable=False, default="INITIAL_CONTACT"
    )
    client_type: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    form_token: Mapped[Optional[str]] = mapped_column(
        String(64), nullable=True, unique=True, index=True
    )
    quote_token: Mapped[Optional[str]] = mapped_column(
        String(64), nullable=True, unique=True, index=True
    )
    collected_fields: Mapped[dict[str, Any]] = mapped_column(
        JSONBType, nullable=False, default=dict
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow
    )
    # Follow-ups: when it became the client's turn (their last message, form or file, or our
    # latest proposal), and how many reminders were sent since. Silence is measured from here.
    waiting_since: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    followup_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")

    messages: Mapped[list["Message"]] = relationship(
        back_populates="conversation",
        cascade="all, delete-orphan",
        order_by="Message.created_at",
    )
    handoffs: Mapped[list["Handoff"]] = relationship(
        back_populates="conversation",
        cascade="all, delete-orphan",
        order_by="Handoff.created_at",
    )
    requirements_submissions: Mapped[list["RequirementsSubmission"]] = relationship(
        back_populates="conversation",
        cascade="all, delete-orphan",
        order_by="RequirementsSubmission.submitted_at",
    )
    quotes: Mapped[list["Quote"]] = relationship(
        back_populates="conversation",
        cascade="all, delete-orphan",
        order_by="Quote.created_at",
    )


class Message(Base):
    __tablename__ = "messages"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[str] = mapped_column(
        String(128), nullable=False, default=DEFAULT_TENANT_ID, index=True
    )
    conversation_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("conversations.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    message_sid: Mapped[str] = mapped_column(String(128), nullable=False, unique=True, index=True)
    direction: Mapped[str] = mapped_column(String(16), nullable=False)  # INBOUND | OUTBOUND
    body: Mapped[str] = mapped_column(Text, nullable=False)
    llm_called: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )

    conversation: Mapped[Conversation] = relationship(back_populates="messages")


class Handoff(Base):
    __tablename__ = "handoffs"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[str] = mapped_column(
        String(128), nullable=False, default=DEFAULT_TENANT_ID, index=True
    )
    conversation_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("conversations.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    reason: Mapped[str] = mapped_column(String(64), nullable=False)
    summary: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )

    conversation: Mapped[Conversation] = relationship(back_populates="handoffs")


class RequirementsSubmission(Base):
    __tablename__ = "requirements_submissions"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[str] = mapped_column(
        String(128), nullable=False, default=DEFAULT_TENANT_ID, index=True
    )
    conversation_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("conversations.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    token: Mapped[str] = mapped_column(String(64), nullable=False, unique=True, index=True)
    client_type: Mapped[str] = mapped_column(String(32), nullable=False)  # individual | organization
    payload: Mapped[dict[str, Any]] = mapped_column(JSONBType, nullable=False, default=dict)
    rag_matches: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONBType, nullable=False, default=list
    )
    analysis: Mapped[dict[str, Any]] = mapped_column(JSONBType, nullable=False, default=dict)
    submitted_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )

    conversation: Mapped[Conversation] = relationship(back_populates="requirements_submissions")


class Quote(Base):
    __tablename__ = "quotes"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[str] = mapped_column(
        String(128), nullable=False, default=DEFAULT_TENANT_ID, index=True
    )
    conversation_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("conversations.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    token: Mapped[str] = mapped_column(String(64), nullable=False, unique=True, index=True)
    quote_ref: Mapped[str] = mapped_column(String(32), nullable=False, unique=True, index=True)
    client_type: Mapped[str] = mapped_column(String(32), nullable=False)
    selected_use_cases: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONBType, nullable=False, default=list
    )
    additional_use_cases: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONBType, nullable=False, default=list
    )
    sizing_params: Mapped[dict[str, Any]] = mapped_column(JSONBType, nullable=False, default=dict)
    tech_stack_breakdown: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONBType, nullable=False, default=list
    )
    service_fee_breakdown: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONBType, nullable=False, default=list
    )
    monthly_tech_low_usd: Mapped[int] = mapped_column(Integer, nullable=False)
    monthly_tech_high_usd: Mapped[int] = mapped_column(Integer, nullable=False)
    monthly_tech_est_usd: Mapped[int] = mapped_column(Integer, nullable=False)
    onetime_build_usd: Mapped[int] = mapped_column(Integer, nullable=False)
    monthly_retainer_usd: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )

    conversation: Mapped[Conversation] = relationship(back_populates="quotes")


class Job(Base):
    """Durable background job (proposal drafting, owner emails). Claimed by app.worker."""

    __tablename__ = "jobs"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[str] = mapped_column(
        String(128), nullable=False, default=DEFAULT_TENANT_ID, index=True
    )
    conversation_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("conversations.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    kind: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="queued"
    )  # queued | running | done | failed
    payload: Mapped[dict[str, Any]] = mapped_column(JSONBType, nullable=False, default=dict)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=4)
    run_after: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )
    deadline_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    locked_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow
    )

    __table_args__ = (Index("ix_jobs_status_run_after", "status", "run_after"),)



class IntakeDocument(Base):
    """One intake submission (form, WhatsApp file or chat text) and the merged record after it.

    Raw file bytes are never stored: only the extracted text (capped) and the structured record.
    """

    __tablename__ = "intake_documents"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[str] = mapped_column(
        String(128), nullable=False, default=DEFAULT_TENANT_ID, index=True
    )
    conversation_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("conversations.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    source: Mapped[str] = mapped_column(String(32), nullable=False)  # form | whatsapp_file | text
    mime_type: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    sha256: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    extracted_text: Mapped[str] = mapped_column(Text, nullable=False, default="")
    intake_record: Mapped[dict[str, Any]] = mapped_column(JSONBType, nullable=False, default=dict)
    missing_fields: Mapped[list[str]] = mapped_column(JSONBType, nullable=False, default=list)
    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )


class Proposal(Base):
    """One proposal version sent (or about to be sent) to a client.

    Sent versions are never edited: a revision is a new row with the next version number.
    ``audit`` keeps the check results, repair rounds, critic notes and timings so every
    automatically sent proposal can be reviewed later.
    """

    __tablename__ = "proposals"
    __table_args__ = (
        UniqueConstraint("conversation_id", "version", name="uq_proposals_conversation_version"),
        # Every version of one client's proposal shares its reference (AAS-P-XXXXXX v1, v2, ...).
        UniqueConstraint("ref", "version", name="uq_proposals_ref_version"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[str] = mapped_column(
        String(128), nullable=False, default=DEFAULT_TENANT_ID, index=True
    )
    conversation_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("conversations.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    # The job that produced it: a retried job finds its proposal instead of making a second one.
    job_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        Uuid(as_uuid=True), nullable=True, unique=True
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    # READY -> SENT, or DISCARDED if the client opted out / walked away while it was drafted.
    # A sent version later becomes SUPERSEDED (a newer version was sent), ACCEPTED (the client
    # confirmed its Phase 1 scope) or REJECTED (the client closed the request).
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="READY")
    token: Mapped[str] = mapped_column(String(64), nullable=False, unique=True, index=True)
    ref: Mapped[str] = mapped_column(String(32), nullable=False)
    business_name: Mapped[str] = mapped_column(String(160), nullable=False, default="")
    requests: Mapped[list[dict[str, Any]]] = mapped_column(JSONBType, nullable=False, default=list)
    draft: Mapped[dict[str, Any]] = mapped_column(JSONBType, nullable=False, default=dict)
    pricing: Mapped[dict[str, Any]] = mapped_column(JSONBType, nullable=False, default=dict)
    audit: Mapped[dict[str, Any]] = mapped_column(JSONBType, nullable=False, default=dict)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    whatsapp_message_id: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )
    sent_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)


class Acceptance(Base):
    """The written scope lock: which exact proposal version the client confirmed, and how.

    ``content_hash`` is the proposal's hash at the moment of confirmation, and
    ``confirm_message_sid`` the client's CONFIRM message, so the agreed scope can be proven later.
    """

    __tablename__ = "acceptances"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[str] = mapped_column(
        String(128), nullable=False, default=DEFAULT_TENANT_ID, index=True
    )
    conversation_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("conversations.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    proposal_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("proposals.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    confirm_message_sid: Mapped[str] = mapped_column(String(128), nullable=False)
    confirmed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )


_engine: Optional[Engine] = None
_session_factory: Optional[sessionmaker[Session]] = None


def create_db_engine(database_url: str) -> Engine:
    normalized_url = normalize_database_url(database_url)
    connect_args: dict[str, Any] = {}
    if normalized_url.startswith("sqlite"):
        connect_args["check_same_thread"] = False
    return create_engine(
        normalized_url, future=True, pool_pre_ping=True, connect_args=connect_args
    )


def configure_database(database_url: Optional[str] = None) -> Engine:
    global _engine, _session_factory
    url = normalize_database_url(database_url or get_settings().database_url)
    if _engine is not None:
        _engine.dispose()
    _engine = create_db_engine(url)
    _session_factory = sessionmaker(bind=_engine, autoflush=False, autocommit=False, future=True)
    return _engine


def get_engine() -> Engine:
    global _engine
    if _engine is None:
        configure_database()
    assert _engine is not None
    return _engine


def get_session_factory() -> sessionmaker[Session]:
    global _session_factory
    if _session_factory is None:
        configure_database()
    assert _session_factory is not None
    return _session_factory


BASELINE_REVISION = "0001"
_MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"


def _alembic_config(connection: Connection) -> AlembicConfig:
    cfg = AlembicConfig()
    cfg.set_main_option("script_location", str(_MIGRATIONS_DIR))
    cfg.attributes["connection"] = connection
    return cfg


def _ensure_conversation_columns(engine: Engine) -> None:
    """Bring a pre-Alembic conversations table (live Railway Postgres) up to the 0001 baseline."""
    inspector = inspect(engine)
    if not inspector.has_table("conversations"):
        return
    existing = {col["name"] for col in inspector.get_columns("conversations")}
    additions = [
        ("phone_encrypted", "TEXT"),
        ("twilio_from_encrypted", "TEXT"),
        ("client_type", "VARCHAR(32)"),
        ("form_token", "VARCHAR(64)"),
        ("quote_token", "VARCHAR(64)"),
    ]
    with engine.begin() as conn:
        for col_name, col_type in additions:
            if col_name not in existing:
                conn.execute(text(f"ALTER TABLE conversations ADD COLUMN {col_name} {col_type}"))


def init_db() -> None:
    """Apply Alembic migrations. A database created before Alembic is stamped at the baseline first."""
    engine = get_engine()
    inspector = inspect(engine)
    if not inspector.has_table("alembic_version") and inspector.has_table("conversations"):
        _ensure_conversation_columns(engine)
        with engine.begin() as conn:
            alembic_command.stamp(_alembic_config(conn), BASELINE_REVISION)
    with engine.begin() as conn:
        alembic_command.upgrade(_alembic_config(conn), "head")


def get_db() -> Generator[Session, None, None]:
    session = get_session_factory()()
    try:
        yield session
    finally:
        session.close()

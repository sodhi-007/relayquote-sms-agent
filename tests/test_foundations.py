"""Phase 0 foundations: migrations, background jobs, owner email, endpoint keys."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect, select, text

from app.config import clear_settings_cache
from app.db import Base, Conversation, Job, configure_database, get_session_factory, init_db, utcnow
from app.worker import (
    RETRY_DELAYS_SECONDS,
    enqueue_job,
    register_handler,
    run_pending_jobs,
)
from test_pipeline import test_client  # noqa: F401  (fixture)

CALLS: list[str] = []
HEAD = sorted(p.name.split("_")[0] for p in (Path(__file__).parent.parent / "app" / "migrations" / "versions").glob("0*.py"))[-1]


def _ok(_db, job: Job) -> None:
    CALLS.append(f"ok:{job.payload.get('n')}")


def _boom(_db, job: Job) -> None:
    CALLS.append("boom")
    raise RuntimeError("provider down for +14165550199")


def _gave_up(_db, job: Job) -> None:
    CALLS.append(f"gave_up:{job.last_error}")


register_handler("test_ok", _ok)
register_handler("test_boom", _boom, on_give_up=_gave_up)


@pytest.fixture()
def db_session(test_client: TestClient):  # noqa: F811
    CALLS.clear()
    with get_session_factory()() as db:
        yield db


def _job(db, job_id) -> Job:
    db.expire_all()
    job = db.get(Job, job_id)
    assert job is not None
    return job


# --- migrations -------------------------------------------------------------------------------


def test_fresh_database_is_migrated_to_head(tmp_path: Path) -> None:
    url = f"sqlite:///{tmp_path / 'fresh.db'}"
    configure_database(url)
    init_db()
    init_db()  # idempotent
    insp = inspect(create_engine(url))
    assert {"conversations", "messages", "jobs", "intake_documents", "alembic_version"} <= set(insp.get_table_names())
    with create_engine(url).connect() as conn:
        assert conn.scalar(text("SELECT version_num FROM alembic_version")) == HEAD


def test_pre_alembic_database_is_stamped_then_upgraded(tmp_path: Path) -> None:
    """The live Railway database was built with create_all() and has no alembic_version table."""
    url = f"sqlite:///{tmp_path / 'legacy.db'}"
    legacy_engine = create_engine(url)
    baseline = {"conversations", "messages", "handoffs", "requirements_submissions", "quotes"}
    legacy_tables = [t for name, t in Base.metadata.tables.items() if name in baseline]
    Base.metadata.create_all(legacy_engine, tables=legacy_tables)
    with legacy_engine.begin() as conn:
        # Columns added by later migrations did not exist in the live database yet.
        for column in ("waiting_since", "followup_count"):
            conn.execute(text(f"ALTER TABLE conversations DROP COLUMN {column}"))
        conn.execute(text("INSERT INTO conversations (id, tenant_id, phone_hash, phone_masked, consent_status, "
                          "workflow_step, collected_fields, created_at, updated_at) VALUES "
                          "('0123456789abcdef0123456789abcdef', 't', 'h', '***', 'OPTED_IN', 'CLASSIFYING', '{}', "
                          "'2026-11-30 00:00:00', '2026-11-30 00:00:00')"))

    configure_database(url)
    init_db()

    insp = inspect(create_engine(url))
    assert "jobs" in insp.get_table_names()
    with create_engine(url).connect() as conn:
        assert conn.scalar(text("SELECT version_num FROM alembic_version")) == HEAD
        assert conn.scalar(text("SELECT count(*) FROM conversations")) == 1  # data kept


# --- background jobs --------------------------------------------------------------------------


def test_job_runs_after_commit(db_session) -> None:
    job = enqueue_job(db_session, "test_ok", {"n": 1})
    db_session.commit()
    assert run_pending_jobs() == 1
    assert CALLS == ["ok:1"]
    assert _job(db_session, job.id).status == "done"
    assert run_pending_jobs() == 0  # nothing runs twice


def test_unknown_job_kind_is_rejected(db_session) -> None:
    with pytest.raises(ValueError):
        enqueue_job(db_session, "no_such_kind")


def test_failed_job_retries_with_backoff_then_gives_up(db_session) -> None:
    job = enqueue_job(db_session, "test_boom", max_attempts=3)
    db_session.commit()
    now = utcnow()

    run_pending_jobs(now=now)
    first = _job(db_session, job.id)
    assert first.status == "queued" and first.attempts == 1
    assert "[REDACTED_PHONE]" in (first.last_error or "")  # error text is scrubbed
    retry_at = first.run_after

    assert run_pending_jobs(now=now + timedelta(seconds=30)) == 0  # not due yet
    run_pending_jobs(now=now + timedelta(seconds=RETRY_DELAYS_SECONDS[0] + 1))
    assert _job(db_session, job.id).attempts == 2
    run_pending_jobs(now=now + timedelta(hours=1))

    final = _job(db_session, job.id)
    assert final.status == "failed" and final.attempts == 3
    assert CALLS[:3] == ["boom", "boom", "boom"]
    assert CALLS[-1].startswith("gave_up:")
    assert retry_at is not None


def test_deadline_stops_retries_and_triggers_fallback(db_session) -> None:
    job = enqueue_job(db_session, "test_boom", deadline_minutes=25, max_attempts=10)
    db_session.commit()
    now = utcnow()
    run_pending_jobs(now=now)  # fails, retry scheduled
    run_pending_jobs(now=now + timedelta(minutes=26))  # past the deadline: fallback, no new attempt

    final = _job(db_session, job.id)
    assert final.status == "failed" and final.attempts == 2
    assert CALLS.count("boom") == 1
    assert CALLS[-1].startswith("gave_up:")


def test_stale_running_job_is_requeued(db_session) -> None:
    job = enqueue_job(db_session, "test_ok", {"n": 7})
    db_session.commit()
    stuck = _job(db_session, job.id)
    stuck.status = "running"
    stuck.locked_at = utcnow() - timedelta(minutes=10)
    db_session.commit()

    assert run_pending_jobs() == 1
    assert CALLS == ["ok:7"]
    assert _job(db_session, job.id).status == "done"


# --- owner email ------------------------------------------------------------------------------


def test_handoff_queues_owner_email_when_smtp_configured(
    test_client: TestClient, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    monkeypatch.setenv("SMTP_HOST", "smtp.example.com")
    monkeypatch.setenv("OWNER_EMAIL", "owner@example.com")
    monkeypatch.setenv("SMTP_USERNAME", "bot@example.com")
    monkeypatch.setenv("SMTP_PASSWORD", "app-password")
    clear_settings_cache()
    smtp = MagicMock()
    monkeypatch.setattr("app.notify.smtplib.SMTP", smtp)

    resp = test_client.post("/dev/simulate", json={"phone": "+14165550777", "body": "Can I speak with Angad?"})
    assert resp.status_code == 200 and resp.json()["workflow_step"] == "HANDED_OFF"

    with get_session_factory()() as db:
        jobs = db.scalars(select(Job).where(Job.kind == "notify_owner")).all()
        assert len(jobs) == 1 and jobs[0].conversation_id is not None
        assert "+14165550777" not in str(jobs[0].payload)  # only the masked phone

    assert run_pending_jobs() == 1
    server = smtp.return_value
    server.starttls.assert_called_once()
    server.login.assert_called_once_with("bot@example.com", "app-password")
    sent = server.send_message.call_args.args[0]
    assert sent["To"] == "owner@example.com"
    assert sent["Subject"].startswith("[Angad AI Services] Client handoff")


def test_handoff_without_smtp_queues_nothing(test_client: TestClient) -> None:  # noqa: F811
    resp = test_client.post("/dev/simulate", json={"phone": "+14165550778", "body": "Let me talk to a human"})
    assert resp.json()["workflow_step"] == "HANDED_OFF"
    with get_session_factory()() as db:
        assert db.scalars(select(Job)).all() == []


# --- endpoint keys ----------------------------------------------------------------------------


def test_jobs_endpoint_requires_key_when_configured(
    test_client: TestClient, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    assert test_client.post("/jobs/followups", json={"idle_hours": 0}).status_code == 200  # local dev
    monkeypatch.setenv("JOBS_API_KEY", "jobs-secret")
    clear_settings_cache()
    assert test_client.post("/jobs/followups", json={"idle_hours": 0}).status_code == 401
    bad = test_client.post("/jobs/followups", json={"idle_hours": 0}, headers={"X-Api-Key": "nope"})
    assert bad.status_code == 401
    good = test_client.post("/jobs/followups", json={"idle_hours": 0}, headers={"X-Api-Key": "jobs-secret"})
    assert good.status_code == 200


def test_simulator_closed_when_demo_chat_disabled(
    test_client: TestClient, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    body = {"phone": "+14165550779", "body": "Hello"}
    assert test_client.post("/dev/simulate", json=body).status_code == 200  # demo chat on by default
    monkeypatch.setenv("DEMO_CHAT_ENABLED", "false")
    clear_settings_cache()
    assert test_client.post("/dev/simulate", json=body).status_code == 401  # no DEV_API_KEY: closed
    monkeypatch.setenv("DEV_API_KEY", "dev-secret")
    clear_settings_cache()
    assert test_client.post("/dev/simulate", json=body, headers={"X-Api-Key": "dev-secret"}).status_code == 200
    history = {"phone": body["phone"]}
    monkeypatch.delenv("DEV_API_KEY")
    clear_settings_cache()
    assert test_client.post("/dev/chat-history", json=history).status_code == 401
    monkeypatch.setenv("DEV_API_KEY", "dev-secret")
    clear_settings_cache()
    ok = test_client.post("/dev/chat-history", json=history, headers={"X-Api-Key": "dev-secret"})
    assert ok.status_code == 200 and [i["text"] for i in ok.json()["items"]][0] == "Hello"


def test_chat_history_never_reads_a_real_conversation(test_client: TestClient) -> None:  # noqa: F811
    from app.db import get_session_factory
    from app.ingest import process_inbound_sms

    real_phone = "+14165550790"
    with get_session_factory()() as db:
        process_inbound_sms(db=db, phone=real_phone, body="Hello", message_sid="SMreal-history-1")
    empty = test_client.post("/dev/chat-history", json={"phone": real_phone}).json()
    assert empty["workflow_step"] == "INITIAL_CONTACT" and empty["items"] == [] and empty["pending_prompt"] is None


def test_worker_thread_starts_and_stops_with_app(
    test_client: TestClient, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    from app import worker
    from app.main import app

    monkeypatch.setenv("WORKER_ENABLED", "true")
    monkeypatch.setenv("WORKER_POLL_SECONDS", "0.05")
    clear_settings_cache()
    with TestClient(app):
        assert worker._thread is not None and worker._thread.is_alive()
    assert worker._thread is None
    with get_session_factory()() as db:
        assert db.scalar(select(Conversation).limit(1)) is None

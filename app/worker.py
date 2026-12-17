"""Durable background jobs.

Request handlers enqueue a Job row inside their own transaction and return immediately (Meta and
Twilio need a fast webhook reply). A worker thread started with the app claims due jobs and runs
the handler registered for the job's kind.

Failure policy:
- An exception is retried after 1, 3, then 9 minutes, up to ``max_attempts`` attempts.
- A job past its ``deadline_at`` is never run again; its ``on_give_up`` handler runs instead
  (e.g. tell the client Angad will follow up personally).
- A job left ``running`` for over 5 minutes (process restarted mid-job) goes back in the queue,
  so handlers must be idempotent: check what they already did before doing it again.
"""

from __future__ import annotations

import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Callable, Optional

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.db import DEFAULT_TENANT_ID, Conversation, Job, ensure_utc, get_session_factory, utcnow
from app.rules import get_logger, redact_pii

logger = get_logger("angad_ai.worker")

RETRY_DELAYS_SECONDS: tuple[int, ...] = (60, 180, 540)
STALE_AFTER_SECONDS = 300

JobFn = Callable[[Session, Job], None]


@dataclass(frozen=True)
class JobHandler:
    run: JobFn
    on_give_up: Optional[JobFn] = None


_HANDLERS: dict[str, JobHandler] = {}


def register_handler(kind: str, run: JobFn, on_give_up: Optional[JobFn] = None) -> None:
    _HANDLERS[kind] = JobHandler(run=run, on_give_up=on_give_up)


def enqueue_job(
    db: Session,
    kind: str,
    payload: Optional[dict[str, Any]] = None,
    *,
    conversation: Optional[Conversation] = None,
    tenant_id: Optional[str] = None,
    deadline_minutes: Optional[float] = None,
    max_attempts: int = 4,
) -> Job:
    """Add a job to the caller's session. It runs once the caller commits."""
    if kind not in _HANDLERS:
        raise ValueError(f"No job handler registered for kind {kind!r}")
    now = utcnow()
    job = Job(
        id=uuid.uuid4(),
        tenant_id=tenant_id or (conversation.tenant_id if conversation else DEFAULT_TENANT_ID),
        conversation_id=conversation.id if conversation else None,
        kind=kind,
        status="queued",
        payload=dict(payload or {}),
        attempts=0,
        max_attempts=max_attempts,
        run_after=now,
        deadline_at=now + timedelta(minutes=deadline_minutes) if deadline_minutes else None,
    )
    db.add(job)
    return job


def _error_text(exc: BaseException) -> str:
    return redact_pii(f"{type(exc).__name__}: {exc}")[:500]


def _log(event: str, job: Job, **extra: Any) -> None:
    logger.info(
        event,
        extra={"event": event, "job_kind": job.kind, "job_id": str(job.id), "llm_called": False, **extra},
    )


def requeue_stale_jobs(db: Session, now: Optional[datetime] = None) -> int:
    cutoff = (now or utcnow()) - timedelta(seconds=STALE_AFTER_SECONDS)
    result = db.execute(
        update(Job)
        .where(Job.status == "running", Job.locked_at < cutoff)
        .values(status="queued", locked_at=None)
    )
    db.commit()
    return result.rowcount or 0


def claim_next_job(db: Session, now: Optional[datetime] = None) -> Optional[uuid.UUID]:
    """Atomically mark the next due job as running. SKIP LOCKED keeps parallel workers apart."""
    now = now or utcnow()
    stmt = (
        select(Job)
        .where(Job.status == "queued", Job.run_after <= now)
        .order_by(Job.run_after)
        .limit(1)
        .with_for_update(skip_locked=True)
    )
    job = db.scalars(stmt).first()
    if job is None:
        db.rollback()
        return None
    job.status = "running"
    job.locked_at = now
    job.attempts += 1
    db.commit()
    return job.id


def _give_up(db: Session, job: Job, handler: Optional[JobHandler], reason: str) -> None:
    job.status = "failed"
    job.locked_at = None
    job.last_error = (job.last_error or reason)[:500]
    db.commit()
    _log("job_gave_up", job, detail=reason)
    if handler and handler.on_give_up:
        try:
            handler.on_give_up(db, job)
            db.commit()
        except Exception as exc:  # never let a fallback crash the worker
            db.rollback()
            logger.error(
                "job_give_up_handler_failed",
                extra={"event": "job_give_up_handler_failed", "job_kind": job.kind, "detail": _error_text(exc)},
            )


def run_job(job_id: uuid.UUID, now: Optional[datetime] = None) -> str:
    """Run one claimed job and return its resulting status."""
    with get_session_factory()() as db:
        job = db.get(Job, job_id)
        if job is None:
            return "missing"
        now = now or utcnow()
        handler = _HANDLERS.get(job.kind)
        if handler is None:
            _give_up(db, job, None, f"no handler for {job.kind}")
            return job.status
        if job.deadline_at is not None and ensure_utc(job.deadline_at) <= now:
            _give_up(db, job, handler, "deadline passed")
            return job.status

        try:
            handler.run(db, job)
        except Exception as exc:
            db.rollback()
            job = db.get(Job, job_id)
            assert job is not None
            job.last_error = _error_text(exc)
            if job.attempts >= job.max_attempts:
                _give_up(db, job, handler, "attempts exhausted")
                return job.status
            delay = RETRY_DELAYS_SECONDS[min(job.attempts - 1, len(RETRY_DELAYS_SECONDS) - 1)]
            next_run = now + timedelta(seconds=delay)
            if job.deadline_at is not None:
                next_run = min(next_run, ensure_utc(job.deadline_at))
            job.status = "queued"
            job.locked_at = None
            job.run_after = next_run
            db.commit()
            _log("job_retry_scheduled", job, detail=job.last_error, attempt=job.attempts)
            return job.status

        job.status = "done"
        job.locked_at = None
        db.commit()
        _log("job_done", job, attempt=job.attempts)
        return job.status


def run_pending_jobs(limit: int = 100, now: Optional[datetime] = None) -> int:
    """Run every job that is due now. Used by the worker loop, and directly by tests."""
    processed = 0
    while processed < limit:
        with get_session_factory()() as db:
            requeue_stale_jobs(db, now)
            job_id = claim_next_job(db, now)
        if job_id is None:
            break
        run_job(job_id, now)
        processed += 1
    return processed


_stop_event = threading.Event()
_thread: Optional[threading.Thread] = None
# Periodic tasks run by the worker thread: name -> [every_seconds, task, last run (monotonic)].
_PERIODIC: dict[str, list[Any]] = {}


def register_periodic(name: str, every_seconds: float, task: Callable[[], Any]) -> None:
    """Run ``task`` from the worker thread every ``every_seconds`` (first run on the first loop)."""
    if every_seconds > 0:
        _PERIODIC[name] = [every_seconds, task, None]


def run_due_periodic(now: Optional[float] = None) -> list[str]:
    ran: list[str] = []
    clock = time.monotonic() if now is None else now
    for name, entry in _PERIODIC.items():
        every, task, last = entry
        if last is not None and clock - last < every:
            continue
        entry[2] = clock
        try:
            task()
            ran.append(name)
        except Exception as exc:  # one failing task must not stop the worker
            logger.error("periodic_task_error", extra={"event": "periodic_task_error", "detail": f"{name}: {_error_text(exc)}"})
    return ran


def _loop(poll_seconds: float) -> None:
    while not _stop_event.is_set():
        try:
            run_pending_jobs()
        except Exception as exc:  # database blip: log and keep polling
            logger.error("worker_loop_error", extra={"event": "worker_loop_error", "detail": _error_text(exc)})
        run_due_periodic()
        _stop_event.wait(poll_seconds)


def start_worker(poll_seconds: float = 5.0) -> None:
    global _thread
    if _thread is not None and _thread.is_alive():
        return
    _stop_event.clear()
    _thread = threading.Thread(target=_loop, args=(poll_seconds,), name="job-worker", daemon=True)
    _thread.start()
    logger.info("worker_started", extra={"event": "worker_started", "llm_called": False})


def stop_worker(timeout: float = 10.0) -> None:
    global _thread
    _stop_event.set()
    if _thread is not None:
        _thread.join(timeout)
    _thread = None

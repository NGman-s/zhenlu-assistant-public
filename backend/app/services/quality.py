"""Revision-bound local checks, optional model checks and explicit clinician decisions."""
from __future__ import annotations

import hashlib
import json
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth import current_actor_id
from app.errors import ApiError
from app.models import ConsultationSession, ProcessingJob, new_id, utcnow
from app.providers.quality import review, review_context
from app.providers.qwen_client import DraftProviderError
from app.review_models import QualityReport
from app.serializers import iso_utc
from app.services.advice_state import lock_session
from app.services.follow_up import previous_record
from app.services.job_state import recover_expired
from app.services.quality_rules import check_fields
from app.services.session_service import ensure_editable, get_session_or_404


def _current(db: Session, session: ConsultationSession, expected: int | None = None):
    draft = session.draft
    if not draft or not session.transcript:
        raise ApiError(409, "draft_required", "请先生成病历草稿。")
    if expected is not None and draft.revision != expected:
        raise ApiError(409, "revision_conflict", "草稿已更新，请刷新后核对最新版本。")
    query = select(QualityReport).where(
        QualityReport.session_id == session.id, QualityReport.draft_id == draft.id,
        QualityReport.revision == draft.revision,
    )
    if session.confirmed_version:
        # A patient can be linked after signing. Keep the report the doctor actually reviewed.
        return db.scalar(query.order_by(QualityReport.created_at.desc()).limit(1)), None
    previous = previous_record(db, session)
    prior_id = previous["record_id"] if previous else ""
    return db.scalar(query.where(QualityReport.prior_record_id == prior_id)), previous


def _result(db: Session, session: ConsultationSession, report: QualityReport | None, *, unavailable=False) -> dict:
    job = db.get(ProcessingJob, report.job_id) if report and report.job_id else None
    issues = report.issues if report else []
    return {
        "session_id": session.id, "draft_revision": session.draft.revision,
        "report_id": report.id if report else None,
        "checked_at": iso_utc(report.created_at) if report else None,
        "model_status": job.status if job else ("unavailable" if unavailable else "not_requested"),
        "issues": issues, "pending": sum(i["resolution"] is None for i in issues),
    }


def get_report(db: Session, sid: str) -> dict:
    session = get_session_or_404(db, sid, snapshot=True)
    report, _ = _current(db, session)
    return _result(db, session, report)


def run_check(db: Session, app, sid: str, expected: int | None, use_model: bool, retry_failed: bool) -> dict:
    recover_expired(db, sid)
    session = lock_session(db, sid)
    ensure_editable(session)
    report, previous = _current(db, session, expected)
    if report is None:
        report = QualityReport(id=new_id(), draft_id=session.draft.id, revision=session.draft.revision,
                               session_id=sid, prior_record_id=previous["record_id"] if previous else "",
                               issues=check_fields(session, previous))
        db.add(report)
    prior_job = db.get(ProcessingJob, report.job_id) if report.job_id else None
    if not use_model or (prior_job and (prior_job.status in ("running", "succeeded") or not retry_failed)):
        db.commit()
        return _result(db, session, report)

    provider = app.state.draft_provider
    client = getattr(provider, "client", None)
    if not client or getattr(provider, "unavailable", False):
        db.commit()
        return _result(db, session, report, unavailable=True)
    if db.scalar(select(ProcessingJob.id).where(ProcessingJob.active_session_id == sid)):
        db.commit()
        raise ApiError(409, "operation_in_progress", "本地检查已保存。请等待当前任务结束后再请求模型辅助检查。")

    context = review_context(session)
    encoded = json.dumps(context, sort_keys=True, ensure_ascii=False)
    if len(encoded) > 150_000:
        db.commit()
        raise ApiError(413, "quality_context_too_large", "本地检查已保存，当前内容超出辅助检查范围。")
    now = utcnow()
    job = ProcessingJob(
        id=new_id(), session_id=sid, active_session_id=sid, operation="quality",
        dispatch_mode="quality", status="running", provider=provider.name,
        input_hash=hashlib.sha256(encoded.encode()).hexdigest(), base_revision=report.revision,
        started_at=now, lease_expires_at=now + timedelta(seconds=app.state.settings.qwen_timeout_seconds + 30),
    )
    report.job_id = job.id
    db.add(job)
    db.commit()  # publish local findings and release the write lock before calling the model

    error = None
    try:
        findings, metrics = review(client, context)
    except DraftProviderError as exc:
        metrics, error = exc.metadata, exc.code
    except Exception:
        metrics, error = {}, "quality_provider_failed"

    session = lock_session(db, sid)
    now = utcnow()
    job.metrics = metrics
    latest, _ = _current(db, session)
    if job.status != "running" or job.active_session_id != sid or job.lease_expires_at <= now:
        db.commit()
        recover_expired(db, sid)
        raise ApiError(409, "job_expired", "辅助检查已失效，未发布迟到结果。")
    stale = latest is None or latest.id != report.id or latest.job_id != job.id or session.confirmed_version
    job.active_session_id, job.finished_at = None, now
    if stale or error:
        job.status = "failed"
        job.error_code = "revision_conflict" if stale else error
        job.error_message = "草稿已更新，未发布辅助结果。" if stale else "辅助检查失败，仍可查看本地检查。"
        job.error_status = 409 if stale else 502
    else:
        # Reloaded after taking the lock, so decisions made during inference survive.
        report.issues = [*report.issues, *findings]
        job.status = "succeeded"
        job.result = {"report_id": report.id, "draft_revision": report.revision}
    db.commit()
    if stale:
        raise ApiError(409, "revision_conflict", job.error_message)
    return _result(db, session, report)


def resolve(db: Session, sid: str, issue_id: str, expected: int, status: str, note: str) -> dict:
    session = lock_session(db, sid)
    ensure_editable(session)
    report, _ = _current(db, session, expected)
    issue = next((i for i in report.issues if i["id"] == issue_id), None) if report else None
    if issue is None:
        raise ApiError(404, "quality_issue_not_found", "当前版本没有该检查项。")
    decision = {"status": status, "note": note.strip(), "actor_id": current_actor_id()}
    existing = issue["resolution"]
    if existing:
        if any(existing[k] != v for k, v in decision.items()):
            raise ApiError(409, "quality_issue_resolved", "该项已处理，请刷新查看。")
    else:
        decision["at"] = iso_utc(utcnow())
        report.issues = [{**i, "resolution": decision} if i["id"] == issue_id else i for i in report.issues]
    db.commit()
    return _result(db, session, report)

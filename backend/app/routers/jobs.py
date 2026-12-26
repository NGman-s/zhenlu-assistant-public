from __future__ import annotations

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy import select
from sqlalchemy.orm import Session, load_only

from app.database import get_db
from app.errors import ApiError
from app.models import AdvisorRun, ProcessingJob
from app.schemas import JobCreate
from app.services.jobs import get_job, job_dict, submit_job
from app.services.reliability import retry_allowed
from app.services.session_service import require_session
from app.services.usage import reported_usage

router = APIRouter(prefix="/sessions", tags=["处理任务"])


@router.post("/{session_id}/jobs", status_code=202)
def create_job(session_id: str, payload: JobCreate, request: Request, db: Session = Depends(get_db)) -> dict:
    return job_dict(submit_job(db, request.app, session_id, payload.operation, payload.operation_payload(), payload.request_id, background=True))


@router.get("/{session_id}/jobs")
def list_jobs(session_id: str, limit: int = Query(default=50, ge=1, le=200), offset: int = Query(default=0, ge=0), db: Session = Depends(get_db)) -> dict:
    require_session(db, session_id)
    jobs = db.scalars(select(ProcessingJob).where(ProcessingJob.session_id == session_id).order_by(ProcessingJob.created_at.desc(), ProcessingJob.id).offset(offset).limit(limit))
    return {"items": [job_dict(job) for job in jobs]}


@router.get("/{session_id}/jobs/{job_id}")
def job_detail(session_id: str, job_id: str, db: Session = Depends(get_db)) -> dict:
    return job_dict(get_job(db, session_id, job_id))


@router.post("/{session_id}/jobs/{job_id}/retry", status_code=202)
def retry(session_id: str, job_id: str, request: Request, db: Session = Depends(get_db)) -> dict:
    if not request.app.state.settings.job_worker_enabled:
        raise ApiError(409, "worker_disabled", "后台执行器未启用，请在工作台重新发起。")
    source = get_job(db, session_id, job_id)
    if not retry_allowed(source.operation, source.status, source.error_code):
        raise ApiError(409, "not_retryable", "当前任务不支持直接重试，请先核对原因及问诊资料。")
    # One immutable successor per failure. Further retries target that successor.
    result = submit_job(db, request.app, session_id, source.operation, source.payload,
                        f"retry/{source.id}", background=True, expected_hash=source.input_hash)
    return job_dict(result)


@router.get("/{session_id}/usage")
def session_usage(session_id: str, db: Session = Depends(get_db)) -> dict:
    require_session(db, session_id)
    jobs = db.scalars(select(ProcessingJob).options(load_only(ProcessingJob.status, ProcessingJob.metrics))
                      .where(ProcessingJob.session_id == session_id)).all()
    advice_runs = db.scalars(select(AdvisorRun).options(load_only(AdvisorRun.status, AdvisorRun.metrics))
                             .where(AdvisorRun.session_id == session_id)).all()
    tokens = {"prompt_tokens": 0, "completion_tokens": 0, "cached_tokens": 0, "reasoning_tokens": 0}
    known_cost = 0.0
    unknown_cost_jobs = 0
    unknown_cost_advice = 0
    asr_seconds = 0
    statuses: dict[str, int] = {}
    advice_statuses: dict[str, int] = {}
    for job in [*jobs, *advice_runs]:
        counts = advice_statuses if isinstance(job, AdvisorRun) else statuses
        counts[job.status] = counts.get(job.status, 0) + 1
        usage = reported_usage(job.metrics)
        for key, value in usage.tokens.items():
            tokens[key] += value
        known_cost += usage.cost or 0
        if usage.incomplete:
            if isinstance(job, AdvisorRun):
                unknown_cost_advice += 1
            else:
                unknown_cost_jobs += 1
        asr_seconds += usage.asr_seconds or 0
    return {"job_count": len(jobs), "jobs_by_status": statuses, "reported_tokens": tokens,
            "advisor_run_count": len(advice_runs), "advisor_runs_by_status": advice_statuses,
            "reported_asr_seconds": asr_seconds, "known_estimated_cost_cny": round(known_cost, 8),
            "jobs_with_unknown_or_partial_cost": unknown_cost_jobs,
            "advisor_runs_with_unknown_or_partial_cost": unknown_cost_advice,
            "notice": "包含普通任务与实时助手（包括失败、过期及取消结果）的已报告用量；估算不等于账单，失败和重试可能产生尚未报告的费用。"}

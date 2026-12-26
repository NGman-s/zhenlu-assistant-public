from __future__ import annotations

from datetime import date, datetime, time, timedelta

from sqlalchemy import case, func, or_, select
from sqlalchemy.orm import Session, joinedload, raiseload

from app.auth import current_actor_id
from app.constants import DraftStatus, SessionStatus
from app.database import begin_read_snapshot
from app.errors import ApiError
from app.models import AudioFile, ConsultationSession, Patient, RecordDraft, Transcript
from app.schemas import SessionCreate
from app.services.job_state import recover_expired
from app.services.creation import reserve_creation


def create_session(db: Session, payload: SessionCreate, request_key: str | None = None) -> ConsultationSession:
    session_id, replay = reserve_creation(db, "session", request_key, payload)
    if replay:
        return get_session_or_404(db, session_id)
    patient = None
    if payload.patient_id:
        patient = db.get(Patient, payload.patient_id)
        if patient is None or patient.owner_id != current_actor_id():
            raise ApiError(404, "patient_not_found", "患者档案不存在。")
        if ((payload.patient_name and payload.patient_name != patient.patient_name)
                or (payload.patient_ref and payload.patient_ref != patient.patient_ref)):
            raise ApiError(409, "patient_identity_conflict", "提交的身份信息与已选患者不一致。")
    session = ConsultationSession(
        id=session_id,
        owner_id=current_actor_id(),
        patient_id=payload.patient_id,
        patient_name=patient.patient_name if patient else payload.patient_name,
        patient_ref=patient.patient_ref if patient else payload.patient_ref,
        status=SessionStatus.AWAITING_AUDIO,
    )
    db.add(session)
    db.commit()
    return get_session_or_404(db, session.id)


def require_session(db: Session, session_id: str) -> None:
    """Check the parent for subresource reads without loading the medical record."""
    recover_expired(db, session_id)
    if db.scalar(select(ConsultationSession.id).where(ConsultationSession.id == session_id)) is None:
        raise ApiError(404, "session_not_found", "会话不存在，请刷新会话列表后重试。")


def get_session_or_404(db: Session, session_id: str, *, options=(), snapshot: bool = False) -> ConsultationSession:
    recover_expired(db, session_id)
    if snapshot:
        begin_read_snapshot(db)
    session = db.get(ConsultationSession, session_id, options=options)
    if session is None:
        raise ApiError(404, "session_not_found", "会话不存在，请刷新会话列表后重试。")
    return session


def get_session_with_transcript_version(db: Session, session_id: str) -> ConsultationSession:
    """Status and item visibility need the transcript version, not its contents."""
    return get_session_or_404(db, session_id, snapshot=True, options=(
        raiseload("*"),
        joinedload(ConsultationSession.transcript).load_only(Transcript.state, Transcript.revision),
    ))


def list_sessions(db: Session, *, query: str = "", status: str = "all", limit: int | None = None,
                  offset: int = 0, order: str = "desc", updated_from: date | None = None,
                  updated_to: date | None = None, timezone_hours: int = 8) -> tuple[list[ConsultationSession], dict]:
    if updated_from and updated_to and updated_from > updated_to:
        raise ApiError(422, "invalid_date_range", "开始日期不能晚于结束日期。")
    if any(d and d.year in (1, 9999) for d in (updated_from, updated_to)):
        raise ApiError(422, "invalid_date_range", "日期超出支持范围。")
    recover_expired(db)
    visit = ConsultationSession
    conditions = [visit.owner_id == current_actor_id()]
    if term := query.strip():
        conditions.append(or_(*(column.icontains(term, autoescape=True)
                                for column in (visit.patient_name, visit.patient_ref, visit.id))))
    zone = timedelta(hours=timezone_hours)
    if updated_from:
        conditions.append(visit.updated_at >= datetime.combine(updated_from, time.min) - zone)
    if updated_to:
        conditions.append(visit.updated_at < datetime.combine(updated_to, time.min) + timedelta(days=1) - zone)
    confirmed = or_(visit.status == SessionStatus.CONFIRMED, visit.confirmed_version > 0)
    metadata = {}
    if limit is not None or offset or query or updated_from or updated_to or status != "all":
        begin_read_snapshot(db)
        total, done = db.execute(select(func.count(), func.count(case((confirmed, 1)))).select_from(visit)
                                 .where(*conditions)).one()
        counts = {"all": total, "confirmed": done, "pending": total - done}
        metadata = {"counts": counts, "total": counts[status], "offset": offset, "limit": limit}
    if status != "all":
        conditions.append(confirmed if status == "confirmed" else ~confirmed)
    sort = (visit.updated_at, visit.created_at, visit.id)
    # All three relationships are one-to-one. Never fetch segments or draft fields for a list.
    statement = select(ConsultationSession).options(
        raiseload("*"),
        joinedload(ConsultationSession.audio_file).load_only(AudioFile.id),
        joinedload(ConsultationSession.transcript).load_only(Transcript.id, Transcript.provider),
        joinedload(ConsultationSession.draft).load_only(RecordDraft.id),
    ).where(*conditions).order_by(*(col.asc() if order == "asc" else col.desc() for col in sort))
    if limit is not None or offset:
        statement = statement.limit(limit).offset(offset)
    return list(db.scalars(statement)), metadata


def ensure_editable(session: ConsultationSession) -> None:
    if session.status == SessionStatus.CONFIRMED:
        raise ApiError(
            409,
            "session_confirmed",
            "该会话已确认，记录已锁定，不能继续修改或重新生成。",
        )
    if session.draft is not None and session.draft.status == DraftStatus.CONFIRMED:
        raise ApiError(
            409,
            "session_confirmed",
            "该会话已确认，记录已锁定，不能继续修改或重新生成。",
        )

"""First display acknowledgements. Use server time so browser clock drift cannot bias latency."""
from datetime import timedelta
from typing import Annotated

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.database import get_db
from app.errors import ApiError
from app.models import AdvisorRun, ConsultationSession, TranscriptSegment, utcnow
from app.telemetry import TimingEvent

router = APIRouter(prefix="/sessions", tags=["实时性能评测"])
ResourceId = Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]


class DisplayReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid")
    segment_ids: list[ResourceId] = Field(default_factory=list, max_length=100)
    run_id: ResourceId | None = None


@router.post("/{session_id}/live/display")
def acknowledge(session_id: str, payload: DisplayReceipt, db: Session = Depends(get_db)) -> dict:
    now = utcnow()
    if not payload.segment_ids and not payload.run_id:
        raise ApiError(422, "empty_receipt", "请提供句子编号或建议编号。")
    # Serialize multiple tabs, without reordering the visit list.
    locked = db.execute(update(ConsultationSession).where(ConsultationSession.id == session_id)
                        .values(updated_at=ConsultationSession.updated_at))
    if locked.rowcount != 1:
        raise ApiError(404, "session_not_found", "会话不存在。")
    since = now - timedelta(minutes=10)
    events = select(TimingEvent).where(TimingEvent.session_id == session_id)
    saved = events.where(TimingEvent.event == "segment_saved", TimingEvent.at.between(since, now))
    pending = []
    if payload.segment_ids:
        seen = set(db.scalars(events.with_only_columns(TimingEvent.segment_id).where(
            TimingEvent.event == "transcript_visible", TimingEvent.segment_id.in_(payload.segment_ids))))
        for row in db.scalars(saved.where(TimingEvent.segment_id.in_(payload.segment_ids))):
            if row.segment_id not in seen:
                pending.append(TimingEvent(session_id=session_id, transcript_id=row.transcript_id,
                                           revision=row.revision, segment_id=row.segment_id,
                                           event="transcript_visible", at=now))
    if payload.run_id and not db.scalar(events.with_only_columns(TimingEvent.id).where(
            TimingEvent.event == "advice_visible", TimingEvent.run_id == payload.run_id)):
        run = db.execute(select(AdvisorRun.id, AdvisorRun.transcript_id, AdvisorRun.transcript_revision,
                                AdvisorRun.suggestions).where(
            AdvisorRun.session_id == session_id, AdvisorRun.id == payload.run_id,
            AdvisorRun.status == "succeeded", AdvisorRun.finished_at.between(since, now))).one_or_none()
        if run and run.suggestions:
            row = db.scalar(saved.join(TranscriptSegment, TranscriptSegment.id == TimingEvent.segment_id)
                            .where(TimingEvent.transcript_id == run.transcript_id,
                                   TimingEvent.revision <= run.transcript_revision)
                            .order_by(TimingEvent.revision.desc(), TranscriptSegment.seq.desc()).limit(1))
            if row:
                pending.append(TimingEvent(session_id=session_id, transcript_id=row.transcript_id,
                                           revision=run.transcript_revision, segment_id=row.segment_id,
                                           event="advice_visible", at=now, run_id=run.id))
    db.add_all(pending)
    db.commit()
    return {"accepted": len(pending)}

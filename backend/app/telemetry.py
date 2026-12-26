"""Durable, text-free timestamps for evaluating incremental transcription."""
from datetime import UTC, datetime

from sqlalchemy import DateTime, ForeignKey, Index, String, UniqueConstraint, text
from sqlalchemy.orm import Mapped, Session, mapped_column

from app.models import Base, Transcript, new_id, utcnow


class TimingEvent(Base):
    __tablename__ = "timing_events"
    __table_args__ = (
        # Several advice runs can use the same last sentence and revision.
        Index("uq_sentence_timing", "event", "segment_id", unique=True,
              sqlite_where=text("run_id IS NULL"), postgresql_where=text("run_id IS NULL")),
        UniqueConstraint("event", "run_id"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    session_id: Mapped[str] = mapped_column(ForeignKey("consultation_sessions.id", ondelete="CASCADE"), index=True)
    transcript_id: Mapped[str] = mapped_column(String(32), index=True)
    revision: Mapped[int]
    segment_id: Mapped[str] = mapped_column(String(32))
    event: Mapped[str] = mapped_column(String(32))
    at: Mapped[datetime] = mapped_column(DateTime)
    run_id: Mapped[str | None] = mapped_column(String(32))


def record_sentence(db: Session, transcript: Transcript, segment_id: str, received: datetime,
                    speech_end: datetime | None = None) -> None:
    """Record the write timestamp in the same transaction, before commit."""
    stamps = {"segment_received": received, "segment_saved": utcnow()}
    if speech_end is not None:
        try:
            ended = speech_end.astimezone(UTC).replace(tzinfo=None)
        except (OverflowError, ValueError):
            # An unrepresentable client timestamp must not discard the sentence.
            pass
        else:
            if ended <= received:
                stamps["speech_end"] = ended
    for event, at in stamps.items():
        db.add(TimingEvent(session_id=transcript.session_id, transcript_id=transcript.id,
                           revision=transcript.revision, segment_id=segment_id, event=event, at=at))

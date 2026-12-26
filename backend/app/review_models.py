"""Immutable draft events and review results are separate from the medical record."""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import JSON, DateTime, ForeignKey, Integer, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.models import Base, new_id, utcnow


class DraftEvent(Base):
    __tablename__ = "draft_history"
    __table_args__ = (UniqueConstraint("draft_id", "revision", "status"),)

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    session_id: Mapped[str] = mapped_column(ForeignKey("consultation_sessions.id", ondelete="CASCADE"), index=True)
    draft_id: Mapped[str] = mapped_column(ForeignKey("record_drafts.id", ondelete="CASCADE"))
    revision: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(20))
    confirmed_version: Mapped[int | None] = mapped_column(Integer)
    action: Mapped[str] = mapped_column(String(20))
    actor_id: Mapped[str | None] = mapped_column(String(32))
    provider: Mapped[str] = mapped_column(String(160))
    fields: Mapped[list[dict]] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class QualityReport(Base):
    __tablename__ = "quality_reports"
    __table_args__ = (UniqueConstraint("draft_id", "revision", "prior_record_id"),)

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    session_id: Mapped[str] = mapped_column(ForeignKey("consultation_sessions.id", ondelete="CASCADE"), index=True)
    draft_id: Mapped[str] = mapped_column(ForeignKey("record_drafts.id", ondelete="CASCADE"))
    revision: Mapped[int] = mapped_column(Integer)
    # Empty string means no previous record, including for uniqueness on SQLite.
    prior_record_id: Mapped[str] = mapped_column(String(32))
    issues: Mapped[list[dict]] = mapped_column(JSON)
    job_id: Mapped[str | None] = mapped_column(String(32))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

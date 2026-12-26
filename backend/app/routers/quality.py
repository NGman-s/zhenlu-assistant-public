from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy.orm import Session

from app.database import get_db
from app.services import draft_history, quality

router = APIRouter(prefix="/sessions", tags=["病历质控与版本"])


class QualityCheck(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    expected_revision: int | None = Field(default=None, ge=1)
    use_model: bool = False
    retry_failed: bool = False

    @model_validator(mode="after")
    def check_version(self):
        if self.use_model and self.expected_revision is None:
            raise ValueError("模型检查必须提供草稿版本号。")
        if self.retry_failed and not self.use_model:
            raise ValueError("仅模型检查支持失败重试。")
        return self


class IssueDecision(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    expected_revision: int = Field(ge=1)
    status: Literal["reviewed", "dismissed"] = "reviewed"
    note: str = Field(default="", max_length=500)


@router.post("/{session_id}/quality/check")
def check(session_id: str, request: Request, payload: QualityCheck = QualityCheck(),
          db: Session = Depends(get_db)) -> dict:
    return quality.run_check(db, request.app, session_id, payload.expected_revision, payload.use_model, payload.retry_failed)


@router.get("/{session_id}/quality/report")
def report(session_id: str, db: Session = Depends(get_db)) -> dict:
    return quality.get_report(db, session_id)


@router.post("/{session_id}/quality/issues/{issue_id}/resolve")
def resolve(session_id: str, issue_id: str, payload: IssueDecision, db: Session = Depends(get_db)) -> dict:
    return quality.resolve(db, session_id, issue_id, payload.expected_revision, payload.status, payload.note)


@router.get("/{session_id}/draft/history")
def history(session_id: str, limit: int = Query(default=20, ge=1, le=100),
            offset: int = Query(default=0, ge=0), db: Session = Depends(get_db)) -> dict:
    return draft_history.list_history(db, session_id, offset, limit)


@router.get("/{session_id}/draft/history/compare")
def compare(session_id: str, before_id: str, after_id: str, db: Session = Depends(get_db)) -> dict:
    return draft_history.compare_versions(db, session_id, before_id, after_id)

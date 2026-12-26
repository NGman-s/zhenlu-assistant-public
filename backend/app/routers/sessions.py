from __future__ import annotations

from datetime import date
from typing import Literal

from fastapi import APIRouter, Depends, Query, Request, status
from sqlalchemy.orm import Session

from app.database import get_db
from app.routers.assistant import IdempotencyKey
from app.schemas import SessionCreate, SessionDetailOut, SessionListOut
from app.serializers import session_detail_dict, session_summary_dict
from app.services.session_service import create_session, get_session_or_404, list_sessions

router = APIRouter(prefix="/sessions", tags=["会话"])


@router.post("", response_model=SessionDetailOut, status_code=status.HTTP_201_CREATED)
def create(request: Request, payload: SessionCreate, idempotency_key: IdempotencyKey = None, db: Session = Depends(get_db)) -> dict:
    session = create_session(db, payload, idempotency_key)
    request.state.created_session_id = session.id
    return session_detail_dict(session)


@router.get("", response_model=SessionListOut, response_model_exclude_unset=True)
def list_all(request: Request, query: str = Query("", max_length=120),
             status: Literal["all", "pending", "confirmed"] = "all",
             updated_from: date | None = None, updated_to: date | None = None,
             order: Literal["asc", "desc"] = "desc", limit: int | None = Query(None, ge=1, le=200),
             offset: int = Query(0, ge=0, le=2**31 - 1), db: Session = Depends(get_db)) -> dict:
    sessions, metadata = list_sessions(db, query=query, status=status, limit=limit, offset=offset,
                                       order=order, updated_from=updated_from, updated_to=updated_to,
                                       timezone_hours=request.app.state.settings.timezone_offset_hours)
    return {"items": [session_summary_dict(session) for session in sessions], **metadata}


@router.get("/{session_id}", response_model=SessionDetailOut)
def detail(session_id: str, db: Session = Depends(get_db)) -> dict:
    session = get_session_or_404(db, session_id, snapshot=True)
    return session_detail_dict(session)

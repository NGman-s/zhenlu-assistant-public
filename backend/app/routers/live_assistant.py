from __future__ import annotations

import asyncio

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import Response, StreamingResponse
from sqlalchemy import select
from sqlalchemy.orm import Session, joinedload, raiseload
from starlette.concurrency import run_in_threadpool

from app.auth import live_access_valid
from app.database import get_db
from app.errors import ApiError
from app.follow_up_schemas import AdviceHistoryOut, AdviceStatusOut, LiveSnapshotOut
from app.models import AdvisorRun, AdvisorState, ConsultationSession, StructuredDialogue, TranscriptSegment
from app.schemas import LiveAssistantControl
from app.serializers import SnapshotSegment, transcript_dict
from app.services.live_assistant import advice_status, control_advisor, live_speaker_roles, run_snapshot
from app.services.live_roles import pending_positions
from app.services.job_state import recover_expired
from app.services.session_service import get_session_or_404, get_session_with_transcript_version, require_session
from app.services.follow_up import list_items

router = APIRouter(prefix="/sessions", tags=["实时临床助手"])


def _status(db: Session, session_id: str, app) -> dict:
    settings = app.state.settings
    session = get_session_with_transcript_version(db, session_id)
    return advice_status(db, session, available=settings.live_assistant_enabled,
                         worker_enabled=settings.job_worker_enabled)


@router.get("/{session_id}/assistant/advice", response_model=AdviceStatusOut)
def latest(session_id: str, request: Request, db: Session = Depends(get_db)) -> dict:
    return _status(db, session_id, request.app)


@router.put("/{session_id}/assistant/advice/settings", response_model=AdviceStatusOut)
def configure(session_id: str, payload: LiveAssistantControl, request: Request, db: Session = Depends(get_db)) -> dict:
    control_advisor(db, session_id, enabled=payload.enabled)
    return _status(db, session_id, request.app)


@router.post("/{session_id}/assistant/advice/refresh", status_code=202, response_model=AdviceStatusOut)
def refresh(session_id: str, request: Request, db: Session = Depends(get_db)) -> dict:
    if not request.app.state.settings.live_assistant_enabled:
        raise ApiError(409, "live_assistant_disabled", "服务配置尚未启用实时助手。")
    if not request.app.state.settings.job_worker_enabled:
        raise ApiError(409, "live_assistant_worker_disabled", "后台任务执行器尚未启用。")
    control_advisor(db, session_id)
    return _status(db, session_id, request.app)


@router.get("/{session_id}/assistant/advice/history", response_model=AdviceHistoryOut)
def history(session_id: str, limit: int = Query(default=20, ge=1, le=100), offset: int = Query(default=0, ge=0), db: Session = Depends(get_db)) -> dict:
    require_session(db, session_id)
    runs = db.scalars(select(AdvisorRun).where(AdvisorRun.session_id == session_id).order_by(AdvisorRun.started_at.desc(), AdvisorRun.id).offset(offset).limit(limit))
    return {"items": [run_snapshot(run) for run in runs]}


def _snapshot_data(db: Session, session_id: str, settings) -> dict:
    session = get_session_or_404(db, session_id, snapshot=True, options=(
        raiseload("*"),
        joinedload(ConsultationSession.transcript).raiseload("*"),
        joinedload(ConsultationSession.dialogue).load_only(StructuredDialogue.id),
    ))
    assistant = advice_status(db, session, available=settings.live_assistant_enabled,
                              worker_enabled=settings.job_worker_enabled)
    show_inferred = assistant["available"] and assistant["enabled"] and settings.dialogue_provider == "qwen"
    t = session.transcript
    # Snapshots are read-only. Don't allocate and track an ORM object for every
    # sentence on every update. Keep role and transcript reads on the same snapshot.
    rows = []
    if t:
        seg = TranscriptSegment
        statement = select(seg.id, seg.seq, seg.speaker, seg.text, seg.start_ms, seg.end_ms, seg.live_role)
        rows = [SnapshotSegment(*row) for row in db.execute(statement.where(seg.transcript_id == t.id).order_by(seg.seq))]
    role_status = "idle"
    if (show_inferred and assistant["worker_enabled"] and t and not t.is_mock and not session.dialogue
            and not session.confirmed_version and t.state != "interrupted"):
        state = db.get(AdvisorState, session_id)
        if state and state.roles_pending_since:
            role_status = "pending"
        elif pending_positions(t, rows=rows):
            role_status = "needs_analysis"
    return {
        "transcript": transcript_dict(t, rows=rows) if t else None,
        "speaker_roles": live_speaker_roles(session, show_inferred=show_inferred, rows=rows),
        "speaker_role_status": role_status,
        "assistant": assistant,
        "items": list_items(db, session, advisor_enabled=settings.live_assistant_enabled),
    }


def event_snapshot(app, session_id: str) -> dict:
    with app.state.db.session_factory() as db:
        return _snapshot_data(db, session_id, app.state.settings)


def _poll_event(app, session_id: str, previous: object | None = None) -> tuple[object | None, str | None]:
    with app.state.db.session_factory() as db:
        token = app.state.db.change_token(db)
        # Time alone can expire a running job even if the database has been idle.
        if token is not None and token is previous and not recover_expired(db, session_id):
            return token, None
        data = _snapshot_data(db, session_id, app.state.settings)
    return token, LiveSnapshotOut.model_validate(data).model_dump_json()


@router.get("/{session_id}/live/snapshot", response_model=LiveSnapshotOut)
def snapshot(session_id: str, request: Request) -> Response:
    result = LiveSnapshotOut.model_validate(event_snapshot(request.app, session_id))
    return Response(result.model_dump_json(), media_type="application/json")


@router.get("/{session_id}/live/events", response_class=StreamingResponse,
            responses={200: {"description": "SSE snapshot 事件的 data 与 GET /live/snapshot 响应结构相同",
                             "content": {"text/event-stream": {"schema": {"type": "string"}}}}})
async def live_events(session_id: str, request: Request) -> StreamingResponse:
    # Check existence before headers; each subsequent snapshot uses a short-lived DB session.
    initial = await run_in_threadpool(_poll_event, request.app, session_id)

    async def events():
        token, data = initial
        last, idle = None, 0
        while not await request.is_disconnected():
            if (request.app.state.settings.auth_mode == "server"
                    and not await run_in_threadpool(live_access_valid, request, session_id)):
                break
            if data is not None and data != last:
                yield f"event: snapshot\ndata: {data}\n\n"
                last, idle = data, 0
            elif idle >= 15:
                yield ": heartbeat\n\n"
                idle = 0
            await asyncio.sleep(1)
            idle += 1
            token, data = await run_in_threadpool(_poll_event, request.app, session_id, token)

    return StreamingResponse(events(), media_type="text/event-stream", headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})

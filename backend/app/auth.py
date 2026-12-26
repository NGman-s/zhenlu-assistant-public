"""HTTP authentication, ownership checks and redacted audit events."""
from __future__ import annotations

import hashlib
import logging
import re
import secrets
from contextvars import ContextVar

from fastapi import Request
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from starlette.concurrency import run_in_threadpool

from app.errors import ApiError
from app.models import AuditEvent, ConsultationSession, Doctor, DoctorSession, utcnow

logger = logging.getLogger(__name__)
_actor_id: ContextVar[str | None] = ContextVar("actor_id", default=None)
SESSION_COOKIE = "zhenlu_session"
CSRF_COOKIE = "csrftoken"
_READ = frozenset(("GET", "HEAD", "OPTIONS"))
_PUBLIC = frozenset(("/api/health", "/api/auth/login"))
_AUDIT_READS = frozenset((
    "/api/sessions/{session_id}", "/api/sessions/{session_id}/audio", "/api/sessions/{session_id}/transcript",
    "/api/sessions/{session_id}/record", "/api/sessions/{session_id}/record/text", "/api/sessions/{session_id}/draft",
    "/api/sessions/{session_id}/draft/history", "/api/sessions/{session_id}/live/events",
    "/api/sessions/{session_id}/quality/report", "/api/sessions/{session_id}/draft/history/compare",
))


def redact_access_query(record: logging.LogRecord) -> bool:
    """Uvicorn supplies client, method, URL, HTTP version and status as positional args."""
    args = record.args
    if isinstance(args, tuple) and len(args) == 5 and isinstance(args[2], str):
        record.args = (*args[:2], args[2].partition("?")[0], *args[3:])
    return True


def current_actor_id() -> str | None:
    return _actor_id.get()


def require_admin(request: Request) -> None:
    if not request.state.is_admin:
        raise ApiError(403, "admin_required", "只有管理员可以查看运行信息。")


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _credentials(request: Request) -> tuple[Doctor, DoctorSession]:
    token = request.cookies.get(SESSION_COOKIE)
    if token:
        with request.app.state.db.session_factory() as db:
            row = db.execute(select(Doctor, DoctorSession).join(DoctorSession).where(
                DoctorSession.token_hash == token_hash(token), DoctorSession.expires_at > utcnow(),
                Doctor.enabled.is_(True),
            )).first()
            if row:
                return row[0], row[1]
    raise ApiError(401, "authentication_required", "请登录后继续。")


def _owns_session(request: Request, sid: str) -> bool:
    with request.app.state.db.session_factory() as db:
        return db.scalar(select(ConsultationSession.id).where(
            ConsultationSession.id == sid, ConsultationSession.owner_id == request.state.actor_id,
        )) is not None


async def authorize_resource(request: Request) -> None:
    """Check the matched route and path parameter, including streamed and binary resources."""
    if request.app.state.settings.auth_mode != "server":
        return
    path = request.scope["route"].path
    if path in _PUBLIC or not path.startswith("/api/"):
        return
    if not request.state.actor_id:
        raise ApiError(401, "authentication_required", "请登录后继续。")
    if path.startswith("/api/admin/"):
        require_admin(request)
    sid = request.path_params.get("session_id")
    if sid is not None and not await run_in_threadpool(_owns_session, request, sid):
        raise ApiError(404, "session_not_found", "会话不存在，请刷新会话列表后重试。")


def live_access_valid(request: Request, session_id: str) -> bool:
    """Stop an open SSE subscription when its original token is revoked or expires."""
    with request.app.state.db.session_factory() as db:
        return db.scalar(
            select(DoctorSession.doctor_id)
            .join(Doctor).join(ConsultationSession, ConsultationSession.owner_id == Doctor.id)
            .where(DoctorSession.token_hash == request.state.login.token_hash, Doctor.enabled.is_(True),
                   DoctorSession.expires_at > utcnow(), ConsultationSession.id == session_id)
        ) is not None


def _csrf(request: Request, login: DoctorSession | None) -> None:
    origin = request.headers.get("origin")
    if origin and origin not in (str(request.base_url).rstrip("/"), *request.app.state.settings.cors_origin_list):
        raise ApiError(403, "untrusted_origin", "请求来源不受信任。")
    if login is None:
        # Sign-in has no session token yet. Only accept JSON from a trusted origin.
        if request.headers.get("content-type", "").partition(";")[0].strip().lower() != "application/json":
            raise ApiError(415, "json_required", "登录请求须使用 JSON。")
        return
    supplied = request.headers.get("X-CSRFToken", "")
    if (not supplied or supplied != request.cookies.get(CSRF_COOKIE)
            or not secrets.compare_digest(token_hash(supplied), login.csrf_hash)):
        raise ApiError(403, "csrf_invalid", "登录校验已变化，请刷新后重试。")


def _audit(request: Request, action: str, status: int) -> None:
    sid = request.path_params.get("session_id") or getattr(request.state, "created_session_id", "")
    try:
        with request.app.state.db.session_factory() as db:
            db.add(AuditEvent(actor_id=request.state.actor_id, action=action, method=request.method,
                              session_id=sid if re.fullmatch("[a-f0-9]{32}", sid) else None,
                              status_code=status))
            db.commit()
    except SQLAlchemyError:
        # A completed medical write must not appear to have failed and prompt duplicate retries.
        logger.error("无法写入操作审计，请检查数据库。")


async def authenticate_and_audit(request: Request, call_next):
    path = request.scope["path"]
    settings = request.app.state.settings
    request.state.actor_id = None
    request.state.is_admin = settings.auth_mode == "none"
    if not path.startswith("/api/") or request.method == "OPTIONS":
        return await call_next(request)
    status = 500
    context = _actor_id.set(None)
    try:
        try:
            if settings.auth_mode == "server":
                if path not in _PUBLIC:
                    doctor, login = await run_in_threadpool(_credentials, request)
                    request.state.actor_id, request.state.is_admin = doctor.id, doctor.is_admin
                    request.state.doctor, request.state.login = doctor, login
                    _actor_id.set(doctor.id)
                    # Tabs share cookies. Do not save an open form under another tab's new login.
                    expected = request.headers.get("X-Expected-Doctor")
                    if expected is not None and expected != doctor.id:
                        raise ApiError(401, "doctor_changed", "登录账号已变化，请使用原账号恢复编辑。")
                if request.method not in _READ:
                    _csrf(request, getattr(request.state, "login", None))
        except ApiError as exc:
            response = JSONResponse({"code": exc.code, "message": exc.message}, status_code=exc.status_code)
        else:
            response = await call_next(request)
        status = response.status_code
        response.headers["Cache-Control"] = "no-store"
        return response
    finally:
        _actor_id.reset(context)
        # Never persist raw URLs, query strings, form data, credentials or clinical text.
        action = getattr(request.scope.get("route"), "path", "/api/access")
        if request.method not in _READ or action in _AUDIT_READS or status in (401, 403):
            await run_in_threadpool(_audit, request, action, status)

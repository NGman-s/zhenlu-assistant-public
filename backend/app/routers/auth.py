from __future__ import annotations

import secrets
import time
from collections import deque
from datetime import timedelta
from threading import Lock

from fastapi import APIRouter, Depends, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, SecretStr
from sqlalchemy import delete, or_, select
from sqlalchemy.orm import Session

from app.accounts import verify_password
from app.auth import CSRF_COOKIE, SESSION_COOKIE, require_admin, token_hash
from app.database import get_db
from app.errors import ApiError
from app.models import AuditEvent, Doctor, DoctorSession, utcnow
from app.serializers import iso_utc

router = APIRouter(prefix="/auth", tags=["医生账号"])
audit_router = APIRouter(prefix="/admin", tags=["操作审计"], dependencies=[Depends(require_admin)])


class LoginBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account: str = Field(min_length=1, max_length=80)
    password: SecretStr = Field(min_length=1, max_length=256)
    expected_doctor_id: str | None = Field(default=None, max_length=32)


class LoginLimits:
    """Bound password checks per client at this process, with fixed memory usage."""
    def __init__(self):
        self.attempts: deque[tuple[float, str]] = deque(maxlen=1024)
        self.lock = Lock()

    def check(self, client: str) -> None:
        with self.lock:
            now = time.monotonic()
            while self.attempts and self.attempts[0][0] <= now - 60:
                self.attempts.popleft()
            if sum(host == client for _, host in self.attempts) >= 15:
                raise ApiError(429, "login_rate_limited", "登录请求过于频繁，请在一分钟后重试。")
            self.attempts.append((now, client))


def _session_info(doctor: Doctor, login: DoctorSession) -> dict:
    return {
        "user": {"id": doctor.id, "name": doctor.name, "institution": doctor.institution,
                 "role": "doctor", "is_admin": doctor.is_admin},
        "expires_at": iso_utc(login.expires_at),
    }


@router.post("/login")
def login(request: Request, response: Response, payload: LoginBody, db: Session = Depends(get_db)) -> dict:
    settings = request.app.state.settings
    request.app.state.login_limits.check(request.client.host if request.client else "unknown")
    doctor = db.scalar(select(Doctor).where(Doctor.account == payload.account.strip().casefold()))
    db.commit()  # Release the connection during the password derivation.
    valid = verify_password(payload.password.get_secret_value(), doctor.password_hash if doctor else None)
    if not valid or not doctor or not doctor.enabled:
        raise ApiError(401, "invalid_credentials", "账号或密码不正确。")
    if payload.expected_doctor_id and payload.expected_doctor_id != doctor.id:
        raise ApiError(409, "doctor_changed", "请使用原账号恢复编辑。")

    token, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    now = utcnow()
    lifetime = settings.auth_session_minutes * 60
    old_hash = token_hash(request.cookies.get(SESSION_COOKIE, ""))
    db.execute(delete(DoctorSession).where(or_(DoctorSession.expires_at <= now, DoctorSession.token_hash == old_hash)))
    # A concurrent admin password reset or account deactivation revokes this login too.
    password_hash = doctor.password_hash
    db.refresh(doctor, with_for_update=True)
    if not doctor.enabled or doctor.password_hash != password_hash:
        raise ApiError(401, "invalid_credentials", "账号或密码不正确。")
    login = DoctorSession(token_hash=token_hash(token), csrf_hash=token_hash(csrf), doctor_id=doctor.id,
                          expires_at=now + timedelta(seconds=lifetime))
    db.add(login)
    db.commit()
    request.state.actor_id = doctor.id
    for name, value in ((SESSION_COOKIE, token), (CSRF_COOKIE, csrf)):
        response.set_cookie(name, value, max_age=lifetime, httponly=name == SESSION_COOKIE,
                            secure=settings.auth_secure_cookie, samesite="strict")
    return _session_info(doctor, login)


@router.get("/me")
def current(request: Request) -> dict:
    return _session_info(request.state.doctor, request.state.login)


@router.post("/logout", status_code=204)
def logout(request: Request, db: Session = Depends(get_db)) -> Response:
    db.execute(delete(DoctorSession).where(DoctorSession.token_hash == request.state.login.token_hash))
    db.commit()
    response = Response(status_code=204)
    for name in (SESSION_COOKIE, CSRF_COOKIE):
        response.delete_cookie(name, httponly=name == SESSION_COOKIE,
                               secure=request.app.state.settings.auth_secure_cookie, samesite="strict")
    return response


@audit_router.get("/audit")
def audit(limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0, le=2**31 - 1),
          db: Session = Depends(get_db)) -> dict:
    events = db.scalars(select(AuditEvent).order_by(AuditEvent.id.desc()).offset(offset).limit(limit))
    return {"items": [{"id": event.id, "action": event.action, "session_id": event.session_id,
                       "actor_id": event.actor_id, "method": event.method, "status_code": event.status_code,
                       "created_at": iso_utc(event.created_at)} for event in events]}

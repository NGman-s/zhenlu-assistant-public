from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import select

from app.auth import authenticate_and_audit, authorize_resource, redact_access_query
from app.models import Doctor
from app.routers import auth
from app.config import PROJECT_ROOT, Settings
from app.device_state import read_device_state
from app.database import Database
from app.errors import setup_exception_handlers
from app.providers.registry import build_asr_provider, build_draft_provider
from app.providers.assistant import build_assistant_provider
from app.providers.dialogue import RuleDialogueProvider, build_dialogue_provider
from app.providers.clinical_advisor import build_clinical_advisor
from app.services.reliability import UnavailableProvider
from app.routers import admin, quality, timing
from app.services.monitoring import HttpSamples, RequestTimer, service_health
from app.routers import assistant, audio, dialogue, drafts, follow_up, jobs, live_assistant, records, sessions, transcripts
from app.services.live_assistant import ClinicalAdvisorWorker
from app.services.live_roles import LiveRoleWorker
from app.services.advice_state import recover_advisor_runs
from app.services.job_state import recover_expired, recover_legacy_states
from app.services.jobs import JobWorker
from app.schemas import HealthOut

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        logging.getLogger("uvicorn.access").addFilter(redact_access_query)
        settings.upload_dir.mkdir(parents=True, exist_ok=True)
        degraded = []

        def configure(service, factory):
            try:
                return factory(settings)
            except ValueError:
                # Keep local workflows available, without exposing provider secrets.
                degraded.append(service)
                logger.warning("服务 %s 配置不可用，请检查配置后重启。", service)
                return UnavailableProvider(f"{service}:unavailable")

        app.state.asr_provider = configure("asr", build_asr_provider)
        app.state.draft_provider = configure("draft", build_draft_provider)
        app.state.assistant_provider = configure("assistant", build_assistant_provider)
        app.state.dialogue_provider = configure("dialogue", build_dialogue_provider)
        app.state.clinical_advisor = configure("advice", build_clinical_advisor) if settings.live_assistant_enabled else None
        overrides = {}
        if "dialogue" in degraded:
            app.state.dialogue_provider = RuleDialogueProvider()
            overrides["dialogue_provider"] = "rules"
        if "advice" in degraded:
            app.state.clinical_advisor = None
            overrides["live_assistant_enabled"] = False
        app.state.settings = settings.model_copy(update=overrides) if overrides else settings
        app.state.degraded_services = degraded
        database = Database(settings.database_url)
        database.create_all()

        app.state.db = database
        if settings.auth_mode == "none":
            with database.session_factory() as db:
                has_accounts = db.scalar(select(Doctor.id).limit(1)) is not None
            if has_accounts:
                database.dispose()
                raise RuntimeError("该数据库已启用医生账号，请使用 ZHENLU_AUTH_MODE=server 启动。")
        with database.session_factory() as db:
            recover_expired(db)
            recover_legacy_states(db)
            recover_advisor_runs(db)
        worker = JobWorker(app) if settings.job_worker_enabled else None
        if worker:
            worker.start()
        advisor_worker = ClinicalAdvisorWorker(app) if app.state.clinical_advisor and settings.job_worker_enabled else None
        if advisor_worker:
            advisor_worker.start()
        role_worker = LiveRoleWorker(app) if advisor_worker and app.state.settings.dialogue_provider == "qwen" else None
        if role_worker:
            role_worker.start()
        logger.info(
            "诊录助手启动：ASR=%s，草稿=%s，数据库=%s",
            app.state.asr_provider.name,
            app.state.draft_provider.name,
            database.engine.dialect.name,
        )
        try:
            yield
        finally:
            if role_worker:
                role_worker.stop()
            if advisor_worker:
                advisor_worker.stop()
            if worker:
                worker.stop()
            database.dispose()

    app = FastAPI(
        title=settings.app_name,
        dependencies=[Depends(authorize_resource)],
        version="0.4.0",
        description=(
            "诊录助手原型：增量音频转写、结构化病历、审核确认、会话问答及实时临床建议，"
            "支持患者档案、复诊回顾、跨次事项、持久化处理任务和失败恢复。"
        ),
        lifespan=lifespan,
    )
    app.state.settings = settings
    app.state.login_limits = auth.LoginLimits()

    @app.middleware("http")
    async def device_gate(request: Request, call_next):
        state = read_device_state(settings.device_state_file)
        # 断开后仍允许保存正在编辑的内容，其他新写操作暂停。
        saving_work = (
            request.method == "PATCH" and request.url.path.endswith("/draft")
        ) or (
            request.method == "POST" and request.url.path.endswith("/transcript/manual")
        )
        if (state["managed"] and not state["connected"]
                and request.method not in ("GET", "HEAD", "OPTIONS")
                and not request.url.path.startswith(("/api/auth/", "/api/admin/"))
                and not saving_work):
            return JSONResponse(status_code=423, content={
                "code": "device_disconnected", "message": "设备已断开，请重新连接后继续。"
            })
        return await call_next(request)

    app.middleware("http")(authenticate_and_audit)
    app.state.http_samples = HttpSamples()
    app.add_middleware(RequestTimer, samples=app.state.http_samples)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origin_list,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    setup_exception_handlers(app)

    if settings.auth_mode == "server":
        app.include_router(auth.router, prefix="/api")
    app.include_router(auth.audit_router, prefix="/api")
    app.include_router(sessions.router, prefix="/api")
    app.include_router(follow_up.router, prefix="/api")
    app.include_router(audio.router, prefix="/api")
    app.include_router(transcripts.router, prefix="/api")
    app.include_router(drafts.router, prefix="/api")
    app.include_router(records.router, prefix="/api")
    app.include_router(jobs.router, prefix="/api")
    app.include_router(assistant.router, prefix="/api")
    app.include_router(dialogue.router, prefix="/api")
    app.include_router(live_assistant.router, prefix="/api")
    app.include_router(quality.router, prefix="/api")
    app.include_router(timing.router, prefix="/api")
    app.include_router(admin.router, prefix="/api")

    @app.get("/api/health", response_model=HealthOut, tags=["系统"])
    def health(request: Request) -> dict:
        asr_provider = request.app.state.asr_provider
        draft_provider = request.app.state.draft_provider
        return {
            "status": "ok",
            "inference_mode": settings.inference_mode,
            "local_model": settings.local_model if settings.inference_mode == "local" else None,
            **service_health(app.state),
            "asr_provider": asr_provider.name,
            "asr_is_mock": asr_provider.is_mock,
            "draft_provider": draft_provider.name,
            "draft_is_mock": draft_provider.is_mock,
            "assistant_provider": request.app.state.assistant_provider.name,
            "assistant_is_mock": request.app.state.assistant_provider.is_mock,
            "job_worker_enabled": settings.job_worker_enabled,
            "dialogue_provider": request.app.state.dialogue_provider.name,
            "clinical_advisor": request.app.state.clinical_advisor.name if request.app.state.clinical_advisor else None,
            "live_assistant_enabled": app.state.settings.live_assistant_enabled,
            "live_assistant_worker_enabled": app.state.settings.live_assistant_enabled and settings.job_worker_enabled,
        }

    @app.get("/api/device/status", tags=["系统"])
    def device_status() -> dict:
        return read_device_state(settings.device_state_file)

    frontend = PROJECT_ROOT / "frontend" / "dist"
    if settings.device_state_file and (frontend / "index.html").is_file():
        app.mount("/", StaticFiles(directory=frontend, html=True), name="frontend")
    else:
        @app.get("/", include_in_schema=False)
        def root() -> dict:
            return {"name": settings.app_name, "docs": "/docs", "health": "/api/health"}

    return app


app = create_app()

"""De-identified operations dashboard. Clinical APIs retain their normal owner checks."""
import csv
from io import StringIO
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query, Request, Response
from sqlalchemy.orm import Session

from app.auth import current_actor_id, require_admin
from app.database import get_db
from app.services.monitoring import service_health, summarize, task_page, window

router = APIRouter(prefix="/admin", tags=["运行监控"], dependencies=[Depends(require_admin)])
Days = Annotated[int, Query(ge=1, le=31)]
Status = Literal["queued", "running", "succeeded", "failed", "interrupted", "cancelled", "superseded"]


@router.get("/overview")
def overview(request: Request, days: Days = 7, db: Session = Depends(get_db)) -> dict:
    state = request.app.state
    since, _ = window(days, state.settings.timezone_offset_hours)
    return {**service_health(state), **summarize(db, days, state.settings), "http": state.http_samples.summary(since),
            "worker_enabled": state.settings.job_worker_enabled}


@router.get("/statistics")
def statistics(request: Request, days: Days = 7, db: Session = Depends(get_db)) -> dict:
    data = summarize(db, days, request.app.state.settings)
    return {key: data[key] for key in ("sessions", "trend", "statuses", "operations", "timezone_hours")}


@router.get("/performance")
def performance(request: Request, days: Days = 7) -> dict:
    since, _ = window(days, request.app.state.settings.timezone_offset_hours)
    return request.app.state.http_samples.summary(since)


@router.get("/model-usage")
def model_usage(request: Request, days: Days = 7, db: Session = Depends(get_db)) -> dict:
    return summarize(db, days, request.app.state.settings)["usage"]


@router.get("/errors")
def errors(request: Request, days: Days = 7, db: Session = Depends(get_db)) -> dict:
    return {"items": summarize(db, days, request.app.state.settings)["errors"]}


@router.get("/tasks")
def tasks(request: Request, days: Days = 7, status: Status | None = None,
          limit: int = Query(20, ge=1, le=100), offset: int = Query(0, ge=0, le=2**31 - 1),
          db: Session = Depends(get_db)) -> dict:
    cfg = request.app.state.settings
    since, _ = window(days, cfg.timezone_offset_hours)
    return task_page(db, since, current_actor_id(), cfg.job_worker_enabled, status, limit, offset)


@router.get("/report.csv", response_class=Response)
def export(request: Request, days: Days = 7, db: Session = Depends(get_db)) -> Response:
    summary = overview(request, days, db)
    stream = StringIO()
    writer = csv.writer(stream)
    writer.writerow(["统计区间", "类别", "分组", "指标", "值"])
    period = f'{summary["trend"][0]["day"]} 至 {summary["trend"][-1]["day"]}'

    def rows(category, name, values):
        if name.lstrip().startswith(("=", "-", "+", "@")):
            name = "'" + name
        for key, value in values.items():
            if type(value) in (int, float):
                writer.writerow([period, category, name, key, value])

    for day in summary["trend"]:
        rows("每日", day["day"], day)
    for group in summary["usage"]["providers"]:
        rows("模型", group["provider"], group)
    for op in summary["operations"]:
        rows("任务", op["operation"], op)
        rows("排队", op["operation"], op["queue"])
        rows("执行", op["operation"], op["processing"])
    for route in summary["http"]["routes"]:
        rows("本进程 HTTP", route["route"], route)
    for item in summary["errors"]:
        rows("失败", item["operation"] + "/" + item["code"], item)
    return Response(stream.getvalue().encode("utf-8-sig"), media_type="text/csv",
                    headers={"Content-Disposition": 'attachment; filename="zhenlu-operations.csv"'})

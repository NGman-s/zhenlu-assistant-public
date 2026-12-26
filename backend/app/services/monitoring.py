"""Operational summaries. Never collect request bodies, query strings or model answers."""
from __future__ import annotations

import math
import time
from collections import Counter, defaultdict, deque
from datetime import datetime, timedelta
from threading import Lock

from sqlalchemy import func, literal, select, union_all
from sqlalchemy.orm import Session

from app.models import AdvisorRun, ConsultationSession, ProcessingJob, utcnow
from app.serializers import iso_utc
from app.services.reliability import classify_error, retry_allowed
from app.services.usage import ReportedUsage, reported_usage


def service_health(state) -> dict:
    """Use the same live loopback check for health and operations, without sending records."""
    degraded = list(state.degraded_services)
    ready = None
    if state.settings.inference_mode == "local":
        client = getattr(state.draft_provider, "client", None)
        ready = bool(client and client.local_ready())
        if not ready:
            degraded.append("local_model")
    return {"local_model_ready": ready, "degraded_services": degraded,
            "service_status": "degraded" if degraded else "ok"}


def latency(values: list[float]) -> dict:
    if not values:
        return {"samples": 0, "avg_ms": None, "p95_ms": None}
    return {"samples": len(values), "avg_ms": round(sum(values) / len(values), 2),
            "p95_ms": round(sorted(values)[math.ceil(len(values) * .95) - 1], 2)}


class HttpSamples:
    """A bounded per-process window, so polling never causes database writes."""
    def __init__(self):
        self.samples = deque(maxlen=50000)
        self.started = utcnow()
        self.lock = Lock()

    def record(self, route, status, duration):
        with self.lock:
            self.samples.append((utcnow(), route, status, duration))

    def summary(self, since: datetime) -> dict:
        with self.lock:
            rows = list(self.samples)
        latencies = defaultdict(list)
        errors = Counter()
        durations = []
        for at, route, status, duration in rows:
            if at < since:
                continue
            latencies[route].append(duration)
            durations.append(duration)
            if status >= 400:
                errors[route] += 1
        routes = [{"route": route, "errors": errors[route], **latency(values)}
                  for route, values in latencies.items()]
        return {**latency(durations), "errors": sum(errors.values()),
                "routes": sorted(routes, key=lambda row: -row["samples"]),
                "since": iso_utc(max(since, rows[0][0] if len(rows) == self.samples.maxlen else self.started)),
                "capacity": self.samples.maxlen, "at_capacity": len(rows) == self.samples.maxlen}


class RequestTimer:
    def __init__(self, app, samples: HttpSamples):
        self.app, self.samples = app, samples

    async def __call__(self, scope, receive, send):
        path = scope.get("path", "")
        if (scope["type"] != "http" or not path.startswith("/api/") or scope["method"] == "OPTIONS"
                or path.startswith(("/api/admin/", "/api/health", "/api/device/status"))
                or path.endswith("/live/display")):
            return await self.app(scope, receive, send)
        started, status = time.perf_counter(), None

        def record(code):
            route = getattr(scope.get("route"), "path", "/api/unknown")
            method = scope["method"] if scope["method"] in ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD") else "OTHER"
            self.samples.record(f"{method} {route}", code, (time.perf_counter() - started) * 1000)

        async def timed_send(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                record(status)
            await send(message)
        try:
            await self.app(scope, receive, timed_send)
        except Exception:
            if status is None:
                record(500)
            raise


def window(days: int, timezone_hours: int):
    zone = timedelta(hours=timezone_hours)
    today = (utcnow() + zone).date()
    start = today - timedelta(days=days - 1)
    return datetime.combine(start, datetime.min.time()) - zone, zone


def runs(since: datetime, *, metrics: bool):
    j, a = ProcessingJob, AdvisorRun
    jobs = select(j.id, j.session_id, j.operation, j.status, j.provider, j.created_at, j.started_at,
                  j.finished_at, j.error_code)
    advice = select(a.id, a.session_id, literal("advice"), a.status, a.provider, a.started_at,
                    a.started_at, a.finished_at, a.error_code)
    if metrics:
        jobs = jobs.add_columns(j.metrics)
        advice = advice.add_columns(a.metrics)
    return union_all(jobs.where(j.created_at >= since), advice.where(a.started_at >= since)).subquery()


def elapsed(start, finish):
    if not start or not finish:
        return None
    return max(0, round((finish - start).total_seconds() * 1000))


def task_page(db: Session, since: datetime, actor: str | None, worker: bool,
              status: str | None, limit: int, offset: int) -> dict:
    source = runs(since, metrics=False)
    filters = [source.c.status == status] if status else []
    total = db.scalar(select(func.count()).select_from(source).where(*filters))
    successor = select(ProcessingJob.status).where(
        ProcessingJob.session_id == source.c.session_id,
        ProcessingJob.request_key == literal("retry/") + source.c.id,
    ).scalar_subquery()
    rows = db.execute(select(source, ConsultationSession.owner_id, successor.label("retry_status"))
                      .join(ConsultationSession, ConsultationSession.id == source.c.session_id)
                      .where(*filters).order_by(source.c.created_at.desc(), source.c.id.desc())
                      .limit(limit).offset(offset))
    items = []
    for row in rows:
        retry = (worker and not row.retry_status and row.owner_id == actor
                 and retry_allowed(row.operation, row.status, row.error_code))
        items.append({"id": row.id, "operation": row.operation, "status": row.status,
                      "provider": row.provider, "error_code": row.error_code,
                      "error_category": classify_error(row.error_code),
                      "created_at": iso_utc(row.created_at), "elapsed_ms": elapsed(row.started_at, row.finished_at),
                      "queue_ms": elapsed(row.created_at, row.started_at) if row.operation != "advice" else None,
                      "retry_session_id": row.session_id if retry else None, "retry_status": row.retry_status})
    return {"items": items, "total": total, "offset": offset, "limit": limit}


def _usage():
    return {"tasks": 0, "failed": 0, "attempts": 0, "retries": 0, "prompt_tokens": 0,
            "completion_tokens": 0, "asr_seconds": 0, "known_cost_cny": 0.0, "unknown_cost": 0}


def _add_usage(target, reported: ReportedUsage, failed):
    target["tasks"] += 1
    target["failed"] += int(failed)
    target["attempts"] += reported.attempts
    target["retries"] += max(0, reported.attempts - 1)
    for field in ("prompt_tokens", "completion_tokens"):
        target[field] += reported.tokens.get(field, 0)
    target["asr_seconds"] += reported.asr_seconds or 0
    target["known_cost_cny"] += reported.cost or 0
    target["unknown_cost"] += int(reported.incomplete)


def summarize(db: Session, days: int, settings) -> dict:
    since, zone = window(days, settings.timezone_offset_hours)
    trend = {(since + zone + timedelta(days=i)).date(): {"sessions": 0, "tasks": 0, "failed": 0}
             for i in range(days)}
    total = db.scalar(select(func.count()).select_from(ConsultationSession))
    for created in db.scalars(select(ConsultationSession.created_at).where(ConsultationSession.created_at >= since)):
        day = (created + zone).date()
        if day in trend:
            trend[day]["sessions"] += 1

    statuses, errors = Counter(), Counter()
    operations, timings, queue = defaultdict(Counter), defaultdict(list), defaultdict(list)
    by_provider = defaultdict(_usage)
    usage = _usage()
    for row in db.execute(select(runs(since, metrics=True)).execution_options(yield_per=250)):
        day = (row.created_at + zone).date()
        if day not in trend:
            continue
        op = row.operation
        counts = operations[op]
        counts[row.status] += 1
        statuses[row.status] += 1
        failed = row.status in ("failed", "interrupted")
        trend[day]["tasks"] += 1
        trend[day]["failed"] += int(failed)
        if failed:
            errors[(op, row.error_code or row.status)] += 1
        if (ms := elapsed(row.started_at, row.finished_at)) is not None:
            timings[op].append(ms)
        if op != "advice" and (wait := elapsed(row.created_at, row.started_at)) is not None:
            queue[op].append(wait)
        if row.started_at and row.finished_at:
            metrics = reported_usage(row.metrics)
            _add_usage(by_provider[row.provider], metrics, failed)
            _add_usage(usage, metrics, failed)
    breakdown = []
    for op, counts in sorted(operations.items()):
        failed = counts["failed"] + counts["interrupted"]
        ended = counts["succeeded"] + failed
        breakdown.append({"operation": op, "tasks": sum(counts.values()), "failed": failed,
                          "succeeded": counts["succeeded"], "success_rate": (
                              round(100 * counts["succeeded"] / ended, 2) if ended else None),
                          "processing": latency(timings[op]), "queue": latency(queue[op])})
    for group in [usage, *by_provider.values()]:
        group["known_cost_cny"] = round(group["known_cost_cny"], 8)
    return {
        "days": days, "timezone_hours": settings.timezone_offset_hours, "generated_at": iso_utc(utcnow()),
        "sessions": {"all": total, "today": list(trend.values())[-1]["sessions"],
                     "period": sum(day["sessions"] for day in trend.values())},
        "trend": [{"day": d.isoformat(), **v} for d, v in trend.items()],
        "statuses": dict(statuses), "operations": breakdown,
        "errors": [{"operation": op, "code": code, "category": classify_error(code), "count": n}
                   for (op, code), n in errors.most_common()],
        "usage": {**usage, "providers": [{"provider": p, **v} for p, v in sorted(by_provider.items())]},
    }

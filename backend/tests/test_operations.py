from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from time import monotonic, sleep

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.main import create_app
from app.models import AdvisorRun, ConsultationSession, ProcessingJob, utcnow
from app.providers.qwen_client import DraftProviderError
from app.services.monitoring import HttpSamples, latency
from app.services.usage import reported_usage
from app.telemetry import TimingEvent
from tests.test_jobs import RealShapeProvider, text_session
from tests.test_workflow import create_session, start_transcript, upload_sample


def test_manual_workflow_when_providers_have_no_credentials(settings, monkeypatch, caplog):
    settings.inference_mode = "cloud"
    def missing(config):
        raise ValueError("private-config-value")

    for name in ("asr_provider", "draft_provider", "assistant_provider", "clinical_advisor", "dialogue_provider"):
        monkeypatch.setattr(f"app.main.build_{name}", missing)
    settings.live_assistant_enabled = True
    settings.dialogue_provider = "qwen"
    with TestClient(create_app(settings)) as client:
        health = client.get("/api/health").json()
        assert health["status"] == "ok" and health["service_status"] == "degraded"
        assert set(health["degraded_services"]) == {"asr", "draft", "assistant", "dialogue", "advice"}
        assert not health["live_assistant_enabled"]
        sid = text_session(client)
        base = f"/api/sessions/{sid}"
        for result in (client.post(base + "/draft"),
                       client.post(base + "/jobs", json={"operation": "generate"}),
                       client.post(base + "/assistant/questions", json={"question": "病史？"})):
            assert result.status_code == 503 and result.json()["code"] == "provider_unavailable"
        assert client.get(base + "/jobs").json()["items"] == []
        assert client.get(base).json()["transcript"]["segments"][0]["text"]
        assert client.get("/api/admin/overview").json()["degraded_services"] == health["degraded_services"]
        assert "private-config-value" not in str(health) + caplog.text


def test_list_search_date_range_filters_and_stable_order(client):
    ids = [client.post("/api/sessions", json={"patient_name": name, "patient_ref": ref}).json()["id"]
           for name, ref in (("张%甲", "AB_01"), ("张乙", "AB102"), ("张丙", "AB103"))]
    base = "/api/sessions"
    assert set(client.get(base).json()) == {"items"}
    when = datetime(2026, 12, 14, 16)  # UTC+8 midnight
    with client.app.state.db.session_factory.begin() as db:
        for i, sid in enumerate(ids):
            visit = db.get(ConsultationSession, sid)
            visit.updated_at = when + timedelta(seconds=i - 1)
            if i == 2:
                visit.confirmed_version = 1
    for q in ("%", "_", "ab_01", ids[0].upper()):
        response = client.get(base, params={"query": q}).json()
        assert [r["id"] for r in response["items"]] == [ids[0]]
    params = {"query": " 张 ", "updated_from": "2026-12-15", "updated_to": "2026-12-15", "limit": 1}
    first = client.get(base, params=params).json()
    assert first["counts"] == {"all": 2, "confirmed": 1, "pending": 1}
    assert first["total"] == 2 and first["items"][0]["id"] == ids[2]
    for extra in ({"offset": 1}, {"order": "asc"}, {"status": "pending"}):
        assert client.get(base, params=params | extra).json()["items"][0]["id"] == ids[1]
    done = client.get(base, params=params | {"status": "confirmed"}).json()
    assert done["items"][0]["id"] == ids[2] and done["total"] == 1
    assert client.get(base, params={"updated_to": "2026-12-14"}).json()["total"] == 1
    for query in ("updated_from=2026-12-15&updated_to=2026-12-14", "limit=201", "updated_to=9999-12-31"):
        assert client.get(base + "?" + query).status_code == 422


def test_overview_correlates_advice_and_jobs_without_clinical_text(client):
    sid = text_session(client)
    now = utcnow()
    with client.app.state.db.session_factory.begin() as db:
        visit = db.get(ConsultationSession, sid)
        for i, metrics in enumerate([
            {"attempts": [{"usage": {"prompt_tokens": 9}}, {"usage": {"completion_tokens": 7}}],
             "usage": {"completion_tokens": 7}, "estimated_cost_cny": .012, "cost_status": "partial"},
            {"usage": {"prompt_tokens": 8}, "estimated_cost_cny": .008, "cost_status": "estimated"},
            {"cost_status": "not_billed", "estimated_cost_cny": 0},
        ]):
            db.add(ProcessingJob(session_id=sid, operation="generate" if i < 2 else "structure",
                                 dispatch_mode="inline", status="succeeded" if i else "failed",
                                 provider="provider" if i < 2 else "rules", input_hash="hash",
                                 payload={"question": "保密内容"}, metrics=metrics,
                                 created_at=now, started_at=now + timedelta(milliseconds=10),
                                 finished_at=now + timedelta(milliseconds=20 + i * 100),
                                 error_code="draft_timeout" if i == 0 else None,
                                 error_message="保密内容" if i == 0 else None))
        db.add(AdvisorRun(session_id=sid, transcript_id=visit.transcript.id, transcript_revision=1,
                          transcript_state="final", provider="provider", status="superseded",
                          started_at=now, finished_at=now + timedelta(seconds=1),
                          input_hash="hash", metrics={"cost_status": "estimated", "usage": {"prompt_tokens": 3}},
                          suggestions=[{"message": "保密内容"}]))
        db.add(ProcessingJob(session_id=sid, operation="generate", dispatch_mode="background", status="queued",
                             provider="provider", input_hash="hash", created_at=now - timedelta(days=8)))
    client.get("/api/sessions", params={"query": "保密内容"})
    client.get(f"/api/sessions/{sid}")
    client.get("/api/sessions/missing")
    overview = client.get("/api/admin/overview").json()
    assert overview["sessions"] == {"all": 1, "today": 1, "period": 1}
    assert len(overview["trend"]) == 7 and overview["trend"][-1]["tasks"] == 4
    assert overview["statuses"] == {"succeeded": 2, "failed": 1, "superseded": 1}
    assert client.get("/api/admin/statistics?days=14").json()["statuses"]["queued"] == 1
    generate = next(op for op in overview["operations"] if op["operation"] == "generate")
    assert generate["processing"] == {"samples": 2, "avg_ms": 60, "p95_ms": 110}
    assert generate["queue"]["p95_ms"] == 10 and generate["success_rate"] == 50
    usage = overview["usage"]
    assert usage["tasks"] == 4 and usage["failed"] == 1
    assert usage["attempts"] == 4 and usage["retries"] == 1
    assert usage["prompt_tokens"] == 20 and usage["completion_tokens"] == 7
    assert usage["unknown_cost"] == 2 and usage["known_cost_cny"] == .02
    assert client.get("/api/admin/model-usage").json() == usage
    assert client.get("/api/admin/errors").json()["items"] == [
        {"operation": "generate", "code": "draft_timeout", "category": "timeout", "count": 1}]
    perf = client.get("/api/admin/performance").json()
    assert perf["errors"] == 1
    assert "GET /api/sessions/{session_id}" in {r["route"] for r in perf["routes"]}
    page = client.get("/api/admin/tasks?status=failed&limit=1").json()
    assert page["total"] == 1 and page["items"][0]["retry_session_id"] == sid
    assert client.get("/api/admin/tasks?limit=2&offset=2").json()["total"] == 4
    report = client.get("/api/admin/report.csv")
    assert report.content.startswith(b"\xef\xbb\xbf") and "provider" in report.text
    for private in (sid, "虚构测试", "保密内容", "咳嗽三天"):
        assert private not in str(overview) + report.text
    assert client.get("/api/admin/overview?days=32").status_code == 422
    assert client.get("/api/admin/tasks?status=all").status_code == 422


def test_timer_window_and_nearest_rank_percentile():
    assert latency(list(range(1, 21))) == {"samples": 20, "avg_ms": 10.5, "p95_ms": 19}
    timer = HttpSamples()
    timer.record("GET /api/test", 200, 5)
    assert timer.summary(utcnow() + timedelta(minutes=1))["p95_ms"] is None


def test_audio_provider_usage_and_unpriced_results():
    audio = reported_usage({"input_tokens": 120, "output_tokens": 32, "duration": 15})
    assert audio.tokens == {"prompt_tokens": 120, "completion_tokens": 32}
    assert audio.asr_seconds == 15 and audio.attempts == 1
    assert audio.cost is None and audio.incomplete
    rules = reported_usage({"cost_status": "not_billed"})
    assert rules.attempts == 0 and not rules.incomplete and rules.cost == 0


def test_non_streaming_transcription_records_batch_arrival_and_first_display(client):
    sid = create_session(client)
    upload_sample(client, sid, "case-01")
    transcript = start_transcript(client, sid)["transcript"]
    ids = [item["id"] for item in transcript["segments"]]
    with client.app.state.db.session_factory() as db:
        rows = db.scalars(select(TimingEvent).where(TimingEvent.event == "segment_received")).all()
        assert {r.segment_id for r in rows} == set(ids)
        assert len({r.at for r in rows}) == 1
    assert client.post(f"/api/sessions/{sid}/live/display", json={"segment_ids": ids}).json() == {"accepted": len(ids)}


def failed_job(client, code):
    class Fail(RealShapeProvider):
        def generate(self, transcript):
            raise DraftProviderError(code, "模拟提供方错误", {"attempts": [{"http_status": 500}]})

    client.app.state.draft_provider = Fail()
    sid = text_session(client)
    assert client.post(f"/api/sessions/{sid}/draft").status_code == 502
    path = f"/api/sessions/{sid}/jobs"
    job = client.get(path).json()["items"][0]
    return sid, job, path + "/" + job["id"] + "/retry"


def test_concurrent_retry_creates_a_single_successor(client):
    sid, source, url = failed_job(client, "draft_timeout")
    assert source["retryable"] and source["error_category"] == "timeout"
    calls = []

    class Recover(RealShapeProvider):
        def generate(self, transcript):
            calls.append(transcript.id)
            return super().generate(transcript)

    client.app.state.draft_provider = Recover()
    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(lambda _: client.post(url), range(3)))
    assert [r.status_code for r in results] == [202] * 3
    ids = {r.json()["id"] for r in results}
    assert len(ids) == 1
    deadline = monotonic() + 5
    while monotonic() < deadline:
        job = client.get(f"/api/sessions/{sid}/jobs/{next(iter(ids))}").json()
        if job["status"] == "succeeded":
            break
        sleep(.03)
    assert job["status"] == "succeeded" and len(calls) == 1
    failed = client.get("/api/admin/tasks?status=failed").json()["items"][0]
    assert failed["retry_session_id"] is None and failed["retry_status"] == "succeeded"
    assert client.post(url).json()["id"] == job["id"]
    assert client.post(url.replace(source["id"], job["id"])).status_code == 409


@pytest.mark.parametrize(("code", "expected"), [
    ("draft_auth_failed", "not_retryable"), ("draft_invalid_response", "not_retryable"),
    ("draft_rate_limited", "job_input_changed"),
])
def test_retry_checks_current_input_and_failure_category(client, code, expected):
    sid, job, url = failed_job(client, code)
    with client.app.state.db.session_factory.begin() as db:
        db.get(ConsultationSession, sid).transcript.segments[0].text = "模拟替换旧输入"
    response = client.post(url)
    assert response.status_code == 409 and response.json()["code"] == expected
    with client.app.state.db.session_factory() as db:
        assert db.scalars(select(ProcessingJob.id)).all() == [job["id"]]

from __future__ import annotations

import asyncio
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, select

from app.main import create_app
from app.errors import ApiError
from app.models import AdvisorState, ConsultationSession, ProcessingJob, TranscriptSegment, utcnow
from app.providers.base import AsrSegment
from app.routers.live_assistant import _poll_event, live_events
from app.schemas import TranscriptAppend
from app.services.live_transcript import append_stream, store_asr_sentence
from tests.test_fun_asr import FakeConnection, failed_event, finished_event, provider_for, result_event, wav_bytes


def new_stream(client):
    sid = client.post("/api/sessions", json={"patient_name": "虚构实时问诊"}).json()["id"]
    opened = client.post(f"/api/sessions/{sid}/transcript/stream")
    assert opened.status_code == 200, opened.text
    assert opened.json()["revision"] == 0
    return sid


def append(client, sid, *, revision=0, seq=0, text="患者：咳嗽三天。", request_id=None):
    return client.post(f"/api/sessions/{sid}/transcript/stream/segments", json={
        "request_id": request_id or f"batch-{seq}", "expected_revision": revision,
        "segments": [{"seq": seq, "text": text, "speaker": "未知"}],
    })


def test_stream_replay_order_revision_and_completion(client):
    sid = new_stream(client)
    base = f"/api/sessions/{sid}"
    assert client.post(base + "/transcript/stream").json()["revision"] == 0
    assert client.post(base + "/transcript/stream/complete", json={"expected_revision": 0}).status_code == 409
    first = append(client, sid).json()
    assert first["state"] == "streaming" and first["revision"] == 1
    assert client.get(base + "/transcript").json() == first
    assert append(client, sid).json() == first
    assert append(client, sid, text="修改旧内容").json()["code"] == "idempotency_conflict"
    assert append(client, sid, seq=1).json()["code"] == "transcript_revision_conflict"
    assert append(client, sid, revision=1, seq=3).json()["code"] == "segment_sequence_conflict"
    assert client.post(base + "/draft").json()["code"] == "transcript_not_final"
    assert client.post(base + "/jobs", json={"operation": "structure"}).json()["code"] == "transcript_not_final"
    final = client.post(base + "/transcript/stream/complete", json={"expected_revision": 1}).json()
    assert final["state"] == "final" and final["revision"] == 2
    assert final["segments"] == first["segments"]
    assert client.post(base + "/transcript/stream/complete", json={"expected_revision": 1}).json() == final
    assert append(client, sid).json() == final
    assert append(client, sid, revision=2, seq=1).json()["code"] == "transcript_closed"
    assert client.post(base + "/draft").status_code == 200


@pytest.mark.parametrize("changes", [
    {"text": " "}, {"seq": True}, {"seq": -1}, {"speaker": ""},
    {"start_ms": 10}, {"start_ms": 20, "end_ms": 10}, {"is_final": False},
])
def test_live_input_rejects_malformed_segments(client, changes):
    sid = new_stream(client)
    response = client.post(f"/api/sessions/{sid}/transcript/stream/segments", json={
        "request_id": "batch", "expected_revision": 0,
        "segments": [{"seq": 0, "text": "患者：咳嗽。", **changes}],
    })
    assert response.status_code == 422
    assert client.get(f"/api/sessions/{sid}/transcript").json()["segments"] == []


def test_concurrent_batch_replay_is_idempotent(client):
    sid = new_stream(client)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: append(client, sid), range(2)))
    assert [r.status_code for r in results] == [200, 200]
    assert results[0].json() == results[1].json()
    assert len(results[0].json()["segments"]) == 1


def test_replay_does_not_move_an_old_session_to_the_top(client):
    sid = new_stream(client)
    append(client, sid).raise_for_status()
    with client.app.state.db.session_factory() as db:
        saved = db.scalar(select(ConsultationSession.updated_at).where(ConsultationSession.id == sid))
    newer = new_stream(client)
    append(client, sid).raise_for_status()
    with client.app.state.db.session_factory() as db:
        assert db.scalar(select(ConsultationSession.updated_at).where(ConsultationSession.id == sid)) == saved
    assert client.get("/api/sessions").json()["items"][0]["id"] == newer


def test_idle_stream_skips_reloading_but_observes_item_and_role_changes(settings):
    settings.job_worker_enabled = False
    with TestClient(create_app(settings)) as client:
        sid = new_stream(client)
        append(client, sid, text="测试句子").raise_for_status()
        app = client.app
        app.state.settings.live_assistant_enabled = True
        app.state.settings.dialogue_provider = "qwen"
        # Exercise two physical connections in the pool.
        with app.state.db.engine.connect(), app.state.db.engine.connect():
            pass
        token, initial = _poll_event(app, sid)
        assert json.loads(initial)["speaker_roles"] == []
        token, _ = _poll_event(app, sid, token)
        assert _poll_event(app, sid, token) == (token, None)
        item = client.post(f"/api/sessions/{sid}/items", json={
            "request_id": "new", "title": "核对", "actor": "医生",
        }).json()
        token, changed = _poll_event(app, sid, token)
        assert json.loads(changed)["items"] == [item]
        token, _ = _poll_event(app, sid, token)

        # A second process can update the provisional role without changing the revision.
        segment_id = json.loads(initial)["transcript"]["segments"][0]["id"]
        role = {"segment_id": segment_id, "role": "患者", "role_basis": "inferred",
                "source_segment_ids": [segment_id], "content_kind": "speech", "transcript_revision": 1}
        with sqlite3.connect(app.state.db.engine.url.database) as external:
            external.execute("UPDATE transcript_segments SET live_role=? WHERE id=?", (json.dumps(role), segment_id))
        token, changed = _poll_event(app, sid, token)
        snapshot = json.loads(changed)
        assert snapshot["speaker_roles"] == [role]
        assert snapshot == client.get(f"/api/sessions/{sid}/live/snapshot").json()


def test_idle_stream_recovers_expired_lease(settings, monkeypatch):
    settings.job_worker_enabled = False
    with TestClient(create_app(settings)) as client:
        sid = new_stream(client)
        app = client.app
        deadline = utcnow() + timedelta(minutes=1)
        with app.state.db.session_factory() as db:
            db.add(ProcessingJob(session_id=sid, active_session_id=sid, operation="transcribe",
                                 provider="test", input_hash="test", dispatch_mode="background",
                                 status="running", lease_expires_at=deadline))
            db.commit()
        token, data = _poll_event(app, sid)
        assert json.loads(data)["transcript"]["state"] == "streaming"
        monkeypatch.setattr("app.services.job_state.utcnow", lambda: deadline)
        _, changed = _poll_event(app, sid, token)
        assert json.loads(changed)["transcript"]["state"] == "interrupted"


@pytest.mark.parametrize("suffix", ["/live/snapshot", "", "/transcript"])
def test_read_during_append_never_mixes_revisions(settings, suffix):
    settings.job_worker_enabled = False
    with TestClient(create_app(settings)) as client:
        sid = new_stream(client)
        first = append(client, sid).json()
        database = client.app.state.db
        with database.engine.connect() as connection:
            connection.exec_driver_sql("PRAGMA journal_mode=WAL")
        appended = False

        def append_during_read(connection, cursor, statement, *args):
            nonlocal appended
            if not appended and "from transcript_segments" in statement.lower():
                appended = True
                with database.session_factory() as other:
                    append_stream(other, sid, TranscriptAppend(
                        request_id="next", expected_revision=1, segments=[{"seq": 1, "text": "下一句"}],
                    ))

        event.listen(database.engine, "before_cursor_execute", append_during_read)
        url = f"/api/sessions/{sid}{suffix}"
        try:
            snapshot = client.get(url).json()
        finally:
            event.remove(database.engine, "before_cursor_execute", append_during_read)
        assert appended and snapshot.get("transcript", snapshot) == first
        current = client.get(url).json()
        after = current.get("transcript", current)
        assert after["revision"] == 2 and len(after["segments"]) == 2


def test_external_stream_and_pending_advice_survive_restart(settings):
    settings.job_worker_enabled = False
    with TestClient(create_app(settings)) as client:
        sid = new_stream(client)
        first = append(client, sid).json()
    with TestClient(create_app(settings)) as client:
        detail = client.get(f"/api/sessions/{sid}").json()
        assert detail["status"] == "transcribing"
        assert detail["transcript"] == first
        assert append(client, sid).json() == first
        response = append(client, sid, revision=1, seq=1, text="医生：有没有发热？")
        assert response.status_code == 200
        with client.app.state.db.session_factory() as db:
            state = db.get(AdvisorState, sid)
            assert state.pending_since and state.target_revision == 2


def test_sse_initial_and_reconnect_snapshots(client):
    sid = new_stream(client)

    class Request:
        app = client.app

        async def is_disconnected(self):
            return False

    async def snapshot():
        response = await live_events(sid, Request())
        assert response.media_type == "text/event-stream"
        assert response.headers["Cache-Control"] == "no-store"
        iterator = response.body_iterator
        try:
            event = await anext(iterator)
            assert event.startswith("event: snapshot\ndata: ")
            return json.loads(event.split("data: ", 1)[1])
        finally:
            await iterator.aclose()

    assert asyncio.run(snapshot())["transcript"]["revision"] == 0
    append(client, sid)
    reconnected = asyncio.run(snapshot())
    assert reconnected == client.get(f"/api/sessions/{sid}/live/snapshot").json()
    assert reconnected["transcript"]["revision"] == 1 and reconnected["speaker_roles"][0]["role"] == "患者"
    assert client.get("/api/sessions/missing/live/events").status_code == 404


def test_partial_asr_failure_preserves_sources_and_can_retry(client):
    sid = client.post("/api/sessions", json={"patient_name": "虚构音频病例"}).json()["id"]
    base = f"/api/sessions/{sid}"
    client.post(base + "/audio", files={"file": ("demo.wav", wav_bytes(), "audio/wav")})
    first_event = result_event("患者：咳嗽三天。")
    client.app.state.asr_provider = provider_for(FakeConnection([first_event, failed_event()]))
    assert client.post(base + "/transcript").status_code == 502
    partial = client.get(base + "/transcript").json()
    assert partial["state"] == "interrupted" and len(partial["segments"]) == 1
    assert client.post(base + "/draft").json()["code"] == "transcript_not_final"
    client.app.state.asr_provider = provider_for(FakeConnection([
        first_event, result_event("患者：没有发热。", sentence_id=2), finished_event(),
    ]))
    retried = client.post(base + "/transcript")
    assert retried.status_code == 200, retried.text
    final = retried.json()["transcript"]
    assert final["state"] == "final" and len(final["segments"]) == 2
    assert final["segments"][0] == partial["segments"][0]
    assert final["revision"] > partial["revision"]
    job = client.get(base + "/jobs").json()["items"][0]
    with pytest.raises(ApiError) as error:
        store_asr_sentence(client.app.state.db.session_factory, sid, job["id"],
                           client.app.state.asr_provider, 3, AsrSegment("未知", "迟到句子。"))
    assert error.value.code == "job_expired"
    assert client.get(base + "/transcript").json() == final


def test_partial_asr_retry_cannot_overwrite_saved_evidence(client):
    sid = client.post("/api/sessions", json={"patient_name": "虚构音频病例"}).json()["id"]
    base = f"/api/sessions/{sid}"
    client.post(base + "/audio", files={"file": ("demo.wav", wav_bytes(), "audio/wav")})
    client.app.state.asr_provider = provider_for(FakeConnection([result_event("没有发热。"), failed_event()]))
    client.post(base + "/transcript")
    saved = client.get(base + "/transcript").json()["segments"]
    client.app.state.asr_provider = provider_for(FakeConnection([result_event("有发热。"), finished_event()]))
    assert client.post(base + "/transcript").status_code == 502
    after = client.get(base + "/transcript").json()
    assert after["state"] == "interrupted" and after["segments"] == saved


@pytest.mark.parametrize("count,chars", [(1999, 1), (25, 3999)])
def test_incremental_asr_enforces_total_limits_and_keeps_previous_evidence(client, count, chars):
    sid = client.post("/api/sessions", json={"patient_name": "虚构音频"}).json()["id"]
    base = f"/api/sessions/{sid}"
    client.post(base + "/audio", files={"file": ("test.wav", wav_bytes())}).raise_for_status()
    factory = client.app.state.db.session_factory
    provider = client.app.state.asr_provider
    store_asr_sentence(factory, sid, None, provider, 0, AsrSegment("未知", "字" * chars))
    with factory() as db:
        tid = db.scalar(select(TranscriptSegment.transcript_id))
        db.add_all(TranscriptSegment(transcript_id=tid, seq=i, text="字" * chars) for i in range(1, count))
        db.commit()
    final = AsrSegment("未知", "末" * (1 if count == 1999 else 25))
    store_asr_sentence(factory, sid, None, provider, count, final)
    saved = client.get(base + "/transcript").json()
    assert len(saved["segments"]) == count + 1
    store_asr_sentence(factory, sid, None, provider, count, final)
    with pytest.raises(ApiError) as error:
        store_asr_sentence(factory, sid, None, provider, count + 1, AsrSegment("未知", "多"))
    assert error.value.code == "transcript_too_large"
    assert client.get(base + "/transcript").json() == saved

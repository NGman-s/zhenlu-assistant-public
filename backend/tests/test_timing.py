from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app.models import AdvisorRun, ConsultationSession, new_id, utcnow
from app.telemetry import TimingEvent
from tests.test_live_transcript import new_stream


def submit(client, sid, *stamps):
    return client.post(f"/api/sessions/{sid}/transcript/stream/segments", json={
        "request_id": "timed", "expected_revision": 0,
        "segments": [{"text": f"测试句 {i}", "seq": i, "speech_ended_at": stamp} for i, stamp in enumerate(stamps)],
    })


def events(client, sid, name=None):
    with client.app.state.db.session_factory() as db:
        statement = select(TimingEvent).where(TimingEvent.session_id == sid)
        if name:
            statement = statement.where(TimingEvent.event == name)
        return db.scalars(statement).all()


def finished_run(client, sid, transcript, **changes):
    fields = dict(session_id=sid, transcript_id=transcript["id"], transcript_revision=transcript["revision"],
                  transcript_state=transcript["state"], provider="test", input_hash="test", status="succeeded",
                  started_at=utcnow(), finished_at=utcnow(), suggestions=[{"category": "clarification"}])
    with client.app.state.db.session_factory() as db:
        run = AdvisorRun(**{**fields, **changes})
        db.add(run)
        db.commit()
        return run.id


def test_multiple_advice_runs_share_revision_and_use_last_saved_sentence(client):
    sid = new_stream(client)
    original = submit(client, sid, None, None).json()
    base = f"/api/sessions/{sid}"
    final = client.post(base + "/transcript/stream/complete", json={"expected_revision": 1}).json()
    assert final["revision"] == original["revision"] + 1
    ids = [finished_run(client, sid, final) for _ in range(2)]
    for rid in ids:
        for n in (1, 0):
            assert client.post(base + "/live/display", json={"run_id": rid}).json() == {"accepted": n}
    saved = events(client, sid, "advice_visible")
    assert {e.run_id for e in saved} == set(ids)
    assert {e.segment_id for e in saved} == {final["segments"][-1]["id"]}
    assert {e.revision for e in saved} == {final["revision"]}


def test_capture_time_zone_and_overflow_never_lose_sentences(client):
    sid = new_stream(client)
    ended = datetime.now(UTC) - timedelta(seconds=2)
    offset = ended.astimezone(timezone(timedelta(hours=8)))
    stamps = (offset.isoformat(), "0001-01-01T00:00:00+12:00", "9999-12-31T23:59:59-12:00",
              (ended + timedelta(days=1)).isoformat(), None)
    response = submit(client, sid, *stamps)
    assert response.status_code == 200
    assert all("speech_ended_at" not in s for s in response.json()["segments"])
    assert submit(client, sid, *([None] * len(stamps))).json() == response.json()
    assert len(events(client, sid, "segment_received")) == len(events(client, sid, "segment_saved")) == len(stamps)
    speech, = events(client, sid, "speech_end")
    assert speech.at == ended.replace(tzinfo=None)
    assert speech.segment_id == response.json()["segments"][0]["id"]


def test_concurrent_first_display_deduplicates_receipts_and_preserves_visit_order(client):
    sid = new_stream(client)
    segment_id = submit(client, sid, None).json()["segments"][0]["id"]
    with client.app.state.db.session_factory() as db:
        before = db.get(ConsultationSession, sid).updated_at
    path = f"/api/sessions/{sid}/live/display"
    body = {"segment_ids": [segment_id, segment_id]}
    with ThreadPoolExecutor(2) as pool:
        received = list(pool.map(lambda _: client.post(path, json=body).json()["accepted"], range(2)))
    assert sorted(received) == [0, 1]
    first, = events(client, sid, "transcript_visible")
    assert first.segment_id == segment_id and first.at >= before
    assert client.post(path, json=body).json()["accepted"] == 0
    assert [row.at for row in events(client, sid, "transcript_visible")] == [first.at]
    with client.app.state.db.session_factory() as db:
        assert db.get(ConsultationSession, sid).updated_at == before


def test_ignore_unknown_expired_failed_empty_and_cross_session_receipts(client, monkeypatch):
    sid, other = new_stream(client), new_stream(client)
    t, other_t = submit(client, sid, None).json(), submit(client, other, None).json()
    url = f"/api/sessions/{sid}/live/display"
    foreign = finished_run(client, other, other_t)
    for rid in (new_id(), foreign, finished_run(client, sid, t, status="failed"),
                finished_run(client, sid, t, suggestions=[])):
        response = client.post(url, json={"segment_ids": [new_id(), other_t["segments"][0]["id"]], "run_id": rid})
        assert response.status_code == 200 and response.json() == {"accepted": 0}
    rid = finished_run(client, sid, t)
    later = utcnow() + timedelta(minutes=11)
    monkeypatch.setattr("app.routers.timing.utcnow", lambda: later)
    assert client.post(url, json={"run_id": rid, "segment_ids": [t["segments"][0]["id"]]}).json() == {"accepted": 0}
    for visit in (sid, other):
        assert not events(client, visit, "advice_visible") and not events(client, visit, "transcript_visible")
    assert client.post("/api/sessions/missing/live/display", json={"run_id": rid}).status_code == 404


@pytest.mark.parametrize("body", [
    {}, {"segment_ids": ["bad"]}, {"run_id": "0" * 31}, {"segment_ids": ["0" * 32] * 101},
    {"segment_ids": ["0" * 32], "text": "不应提交原文"},
])
def test_invalid_receipt_rejected(client, body):
    sid = new_stream(client)
    assert client.post(f"/api/sessions/{sid}/live/display", json=body).status_code == 422
    assert not events(client, sid)

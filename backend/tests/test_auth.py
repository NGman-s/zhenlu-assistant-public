import asyncio
from contextlib import closing
import logging
import sqlite3
import sys
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, update

from app.accounts import claim_legacy, create_doctor, main, password_hash, verify_password
from app.auth import CSRF_COOKIE, SESSION_COOKIE, redact_access_query, token_hash
from app.main import create_app
from app.models import Doctor, DoctorSession, ProcessingJob, utcnow
from app.routers.live_assistant import live_events

PASSWORD = "synthetic-password-01"
PATIENT = {"patient_name": "测试私密姓名", "patient_ref": "TEST-2026"}


def sign_in(client, account):
    response = client.post("/api/auth/login", json={"account": account, "password": PASSWORD})
    assert response.status_code == 200, response.text
    client.headers["X-CSRFToken"] = client.cookies[CSRF_COOKIE]
    return response.json()["user"]


@pytest.fixture
def protected(settings):
    settings.auth_mode = "server"
    settings.job_worker_enabled = False
    with TestClient(create_app(settings)) as client:
        with client.app.state.db.session_factory.begin() as db:
            create_doctor(db, "doc1", "医生甲", PASSWORD)
            create_doctor(db, "doc2", "医生乙", PASSWORD, admin=True)
        yield client


def test_cookie_auth_csrf_revocation_and_redacted_audit(protected):
    c = protected
    assert c.get("/api/health").status_code == 200
    assert c.get("/api/sessions").status_code == 401
    assert c.get("/api/auth/me").status_code == 401
    assert c.get("/api/admin/audit").status_code == 401
    credentials = {"account": "doc1", "password": PASSWORD}
    assert c.post("/api/auth/login", json=credentials, headers={"Origin": "https://other.invalid"}).status_code == 403
    assert c.post("/api/auth/login", json={**credentials, "password": "wrong"}).status_code == 401
    signed = c.post("/api/auth/login", json=credentials)
    assert signed.status_code == 200
    assert "HttpOnly" in signed.headers["set-cookie"] and "SameSite=strict" in signed.headers["set-cookie"]
    assert signed.headers["cache-control"] == "no-store"
    assert c.get("/api/auth/me").json() == signed.json()
    assert c.get("/api/admin/audit").status_code == 403
    assert c.post("/api/sessions", json=PATIENT).status_code == 403
    assert c.post("/api/sessions", json=PATIENT, headers={"X-CSRFToken": "invalid"}).status_code == 403
    token = c.cookies[SESSION_COOKIE]
    csrf = c.cookies[CSRF_COOKIE]
    with c.app.state.db.session_factory() as db:
        saved = db.get(DoctorSession, token_hash(token))
        assert saved.csrf_hash == token_hash(csrf)
        assert db.get(DoctorSession, token) is None
    c.headers["X-CSRFToken"] = csrf
    created = c.post("/api/sessions", json=PATIENT)
    assert created.status_code == 201
    base = "/api/sessions/" + created.json()["id"]
    c.post(base + "/transcript/manual", json={"text": "测试患者原话"}).raise_for_status()
    c.post(base + "/draft").raise_for_status()
    c.patch(base + "/draft", json={"expected_revision": 1, "fields": [
        {"field_key": "chief_complaint", "value": "保密修改"}
    ]}).raise_for_status()
    c.post(base + "/confirm", json={"expected_revision": 2}).raise_for_status()
    c.get(base + "/record/text").raise_for_status()
    conflict = c.post("/api/auth/login", json={"account": "doc2", "password": PASSWORD,
                                               "expected_doctor_id": signed.json()["user"]["id"]})
    assert conflict.status_code == 409 and c.cookies[SESSION_COOKIE] == token
    assert c.post("/api/auth/logout", json={}).status_code == 204
    assert SESSION_COOKIE not in c.cookies and CSRF_COOKIE not in c.cookies
    assert c.get(base, headers={"Cookie": f"{SESSION_COOKIE}={token}"}).status_code == 401
    sign_in(c, "doc2")
    audit = c.get("/api/admin/audit")
    assert audit.status_code == 200
    for private in (PATIENT["patient_name"], PATIENT["patient_ref"], "测试患者原话", "保密修改", PASSWORD, token, csrf):
        assert private not in audit.text
    actions = {(item["method"], item["action"]) for item in audit.json()["items"]
               if item["actor_id"] == signed.json()["user"]["id"] and item["session_id"] == created.json()["id"]}
    assert {("POST", "/api/sessions"), ("PATCH", "/api/sessions/{session_id}/draft"),
            ("POST", "/api/sessions/{session_id}/confirm"), ("GET", "/api/sessions/{session_id}/record/text")} <= actions


def test_doctor_isolation_including_replay_audio_live_and_admin(protected):
    c = protected
    headers = {"Idempotency-Key": "shared-key"}
    first_actor = sign_in(c, "doc1")
    p1 = c.post("/api/patients", json=PATIENT, headers=headers).json()["id"]
    first = c.post("/api/sessions", json={"patient_id": p1}, headers=headers).json()["id"]
    base = f"/api/sessions/{first}"
    c.post(base + "/audio", files={"file": ("demo.wav", b"audio")}).raise_for_status()
    assert c.get(base + "/audio").content == b"audio"
    second_actor = sign_in(c, "doc2")
    assert second_actor["is_admin"]
    stale_tab = {"X-Expected-Doctor": first_actor["id"]}
    assert c.get("/api/sessions", headers=stale_tab).status_code == 401
    assert c.post("/api/sessions", json=PATIENT, headers=stale_tab).status_code == 401
    assert c.post("/api/auth/logout", headers=stale_tab).status_code == 401
    assert c.get("/api/sessions", headers={"X-Expected-Doctor": second_actor["id"]}).status_code == 200
    assert c.get("/api/sessions?limit=10").json()["total"] == 0
    assert c.get("/api/patients").json()["items"] == []
    for path in ("", "/audio", "/live/snapshot", "/live/events", "/draft", "/assistant/advice", "/items",
                 "/jobs", "/usage", "/quality/report", "/draft/history", "/record/text", "/follow-up-summary"):
        response = c.get(base + path)
        assert response.status_code == 404 and response.json()["code"] == "session_not_found", path
    assert c.post(base + "/draft").status_code == 404
    assert c.post("/api/sessions", json={"patient_id": p1}).status_code == 404
    p2 = c.post("/api/patients", json=PATIENT, headers=headers).json()["id"]
    assert p2 != p1
    assert c.post("/api/patients", json=PATIENT).status_code == 409
    second = c.post("/api/sessions", json=PATIENT, headers=headers).json()["id"]
    assert second != first
    assert c.put(f"/api/sessions/{second}/patient", json={"patient_id": p1}).status_code == 404
    assert c.put(f"/api/sessions/{second}/patient", json={"patient_id": p2}).status_code == 200
    sign_in(c, "doc1")
    assert c.post("/api/patients", json=PATIENT, headers=headers).json()["id"] == p1
    assert c.post("/api/sessions", json={"patient_id": p1}, headers=headers).json()["id"] == first
    assert [s["id"] for s in c.get("/api/sessions").json()["items"]] == [first]
    assert c.get(f"/api/sessions/{second}").status_code == 404


def test_expiry_closes_existing_event_stream(protected):
    c = protected
    sign_in(c, "doc1")
    sid = c.post("/api/sessions", json=PATIENT).json()["id"]
    digest = token_hash(c.cookies[SESSION_COOKIE])
    with c.app.state.db.session_factory() as db:
        login = db.get(DoctorSession, digest)

    class Subscriber:
        app = c.app
        state = SimpleNamespace(login=login)

        async def is_disconnected(self):
            return False

    async def exercise():
        feed = await live_events(sid, Subscriber())
        assert (await anext(feed.body_iterator)).startswith("event: snapshot")
        with c.app.state.db.session_factory.begin() as db:
            db.execute(update(DoctorSession).where(DoctorSession.token_hash == digest)
                       .values(expires_at=utcnow() - timedelta(seconds=1)))
        with pytest.raises(StopAsyncIteration):
            await asyncio.wait_for(anext(feed.body_iterator), timeout=3)

    asyncio.run(exercise())
    assert c.get("/api/auth/me").status_code == 401


def test_administration_shows_aggregates_but_only_the_owner_can_retry_and_acknowledge(protected):
    c = protected
    routes = ("overview", "statistics", "performance", "model-usage", "errors", "tasks", "report.csv")
    for path in routes:
        assert c.get("/api/admin/" + path).status_code == 401
    doctor = sign_in(c, "doc1")
    for path in routes:
        assert c.get("/api/admin/" + path).status_code == 403
    sid = c.post("/api/sessions", json=PATIENT).json()["id"]
    base = f"/api/sessions/{sid}"
    c.get("/api/sessions", params={"query": PATIENT["patient_name"]}).raise_for_status()
    c.post(base + "/transcript/stream").raise_for_status()
    transcript = c.post(base + "/transcript/stream/segments", json={
        "expected_revision": 0, "request_id": "abc",
        "segments": [{"seq": 0, "speaker": "医生", "text": "保密转写"}],
    }).json()
    receipt = {"segment_ids": [transcript["segments"][0]["id"]]}
    job = c.post(base + "/jobs", json={"operation": "ask", "question": "保密提问"}).json()
    retry = f"/jobs/{job['id']}/retry"
    with c.app.state.db.session_factory.begin() as db:
        db.execute(update(ProcessingJob).where(ProcessingJob.id == job["id"]).values(
            active_session_id=None, status="failed", error_code="processing_failed", error_message="保密消息",
            started_at=utcnow(), finished_at=utcnow(), metrics={"usage": {"prompt_tokens": 12}},
        ))
    # Expose the retry action without starting a background consumer during this test.
    c.app.state.settings.job_worker_enabled = True
    sign_in(c, "doc2")
    for path in routes:
        response = c.get("/api/admin/" + path)
        assert response.status_code == 200, path
        for private in (sid, doctor["id"], PATIENT["patient_name"], PATIENT["patient_ref"],
                        "保密转写", "保密提问", "保密消息", job["input_hash"]):
            assert private not in response.text, path
    assert c.get("/api/admin/model-usage").json()["prompt_tokens"] == 12
    task, = c.get("/api/admin/tasks").json()["items"]
    assert task["id"] == job["id"] and task["retry_session_id"] is None
    assert c.post(base + retry).status_code == 404
    assert c.post(base + "/live/display", json=receipt).status_code == 404
    other = "/api/sessions/" + c.post("/api/sessions", json=PATIENT).json()["id"]
    assert c.post(other + retry).status_code == 404
    assert c.post(other + "/live/display", json=receipt).json() == {"accepted": 0}
    sign_in(c, "doc1")
    assert c.post(base + "/live/display", json=receipt).json() == {"accepted": 1}
    assert c.post(base + "/live/display", json=receipt).json() == {"accepted": 0}
    successor = c.post(base + retry)
    assert successor.status_code == 202 and successor.json()["session_id"] == sid
    assert c.post(base + retry).json()["id"] == successor.json()["id"]


def test_legacy_patient_migration_and_explicit_claim(settings):
    settings.job_worker_enabled = False
    headers = {"Idempotency-Key": "old-intake"}
    with TestClient(create_app(settings)) as c:
        pid = c.post("/api/patients", json=PATIENT, headers=headers).json()["id"]
        sid = c.post("/api/sessions", json={"patient_id": pid}, headers=headers).json()["id"]
    path = Path(settings.database_url.removeprefix("sqlite:///"))
    with closing(sqlite3.connect(path)) as conn:
        conn.executescript("""
            CREATE TABLE patients_old (id VARCHAR(32) PRIMARY KEY, patient_name VARCHAR(80) NOT NULL,
                patient_ref VARCHAR(120) UNIQUE, created_at DATETIME NOT NULL);
            INSERT INTO patients_old SELECT id, patient_name, patient_ref, created_at FROM patients;
            DROP TABLE patients;
            ALTER TABLE patients_old RENAME TO patients;
            CREATE TABLE prior_sessions (
                id VARCHAR(32) PRIMARY KEY, patient_name VARCHAR(80) NOT NULL, patient_id VARCHAR(32) REFERENCES patients(id),
                patient_ref VARCHAR(120), status VARCHAR(32) NOT NULL, error_message TEXT,
                confirmed_version INTEGER NOT NULL, created_at DATETIME NOT NULL, updated_at DATETIME NOT NULL);
            INSERT INTO prior_sessions SELECT id, patient_name, patient_id, patient_ref, status, error_message,
                confirmed_version, created_at, updated_at FROM consultation_sessions;
            DROP TABLE consultation_sessions;
            ALTER TABLE prior_sessions RENAME TO consultation_sessions;
        """)
    settings.auth_mode = "server"
    with TestClient(create_app(settings)) as c:
        database = c.app.state.db
        with database.session_factory.begin() as db:
            create_doctor(db, "owner", "旧库归属", PASSWORD)
        sign_in(c, "owner")
        assert c.get("/api/patients").json()["items"] == []
        assert c.get(f"/api/sessions/{sid}").status_code == 404
        with database.session_factory.begin() as db:
            assert claim_legacy(db, db.scalar(select(Doctor))) == (1, 1)
        assert c.get(f"/api/sessions/{sid}").json()["patient_id"] == pid
        assert c.post("/api/patients", json=PATIENT, headers=headers).json()["id"] == pid
        assert c.post("/api/sessions", json={"patient_id": pid}, headers=headers).json()["id"] == sid
        with database.engine.connect() as connection:
            assert connection.exec_driver_sql("PRAGMA foreign_key_check").all() == []
    settings.auth_mode = "none"
    with pytest.raises(RuntimeError, match="AUTH_MODE=server"):
        with TestClient(create_app(settings)):
            pass
    assert len(list((path.parent / "backups").glob("*.sqlite3"))) == 1


def test_passwords_are_salted_and_access_logs_omit_query_strings():
    first = password_hash(PASSWORD)
    assert first != password_hash(PASSWORD) and PASSWORD not in first
    assert verify_password(PASSWORD, first) and not verify_password("incorrect", first)
    with pytest.raises(ValueError):
        password_hash("short")
    record = logging.LogRecord("uvicorn.access", logging.INFO, "", 1, '%s %s %s %s %s',
                               ("host", "GET", "/api/patients?query=private", "1.1", 200), None)
    assert redact_access_query(record) and record.getMessage() == "host GET /api/patients 1.1 200"


def test_account_cli_revokes_tokens_and_secure_login_works_without_device(settings, tmp_path, monkeypatch):
    settings.job_worker_enabled = False
    settings.auth_mode = "server"
    settings.auth_secure_cookie = True
    settings.device_state_file = tmp_path / "missing-device.json"
    monkeypatch.setenv("ZHENLU_DATABASE_URL", settings.database_url)

    def maintain(*args, password=PASSWORD):
        monkeypatch.setattr(sys, "argv", ["app.accounts", *args])
        monkeypatch.setattr("app.accounts.getpass.getpass", lambda _: password)
        main()

    maintain("create", "Doctor", "--name", "测试医生", "--admin")
    with TestClient(create_app(settings), base_url="https://testserver") as c:
        doctor = sign_in(c, "doctor")
        assert doctor["is_admin"]
        assert all(cookie.secure for cookie in c.cookies.jar)
        assert c.post("/api/sessions", json=PATIENT).status_code == 423
        maintain("disable", "Doctor")
        credentials = {"account": "Doctor", "password": PASSWORD}
        assert c.get("/api/auth/me").status_code == 401
        assert c.post("/api/auth/login", json=credentials).status_code == 401
        maintain("enable", "doctor")
        assert c.get("/api/auth/me").status_code == 401
        sign_in(c, "doctor")
        maintain("reset", "Doctor", password=PASSWORD + "-new")
        assert c.get("/api/auth/me").status_code == 401
        assert c.post("/api/auth/login", json=credentials).status_code == 401
        credentials["password"] += "-new"
        assert c.post("/api/auth/login", json=credentials).status_code == 200
        events = c.get("/api/admin/audit").json()["items"]
        assert [event["action"] for event in events if event["method"] == "CLI"] == [
            f"{cmd}/{doctor['id']}" for cmd in ("reset", "enable", "disable", "create")
        ]
        assert c.post("/api/auth/logout", headers={"X-CSRFToken": c.cookies[CSRF_COOKIE]}).status_code == 204

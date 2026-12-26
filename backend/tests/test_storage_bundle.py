import json
import sqlite3
import sys
from contextlib import closing
from hashlib import sha256

import pytest

from app import maintenance
from app.database import Database
from app.storage_bundle import backup_bundle, verify_bundle


@pytest.fixture
def store(tmp_path):
    uploads = tmp_path / "uploads"
    (uploads / "s1").mkdir(parents=True)
    audio = uploads / "s1" / "clip.wav"
    audio.write_bytes(b"audio")
    (uploads / "unfinished.part").write_bytes(b"orphan")
    source = tmp_path / "test.db"
    database = Database(f"sqlite:///{source.as_posix()}")
    with closing(sqlite3.connect(source)) as db:
        db.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE consultation_sessions (id TEXT PRIMARY KEY);
            CREATE TABLE audio_files (id TEXT PRIMARY KEY, stored_relpath TEXT, size_bytes INTEGER,
                sha256 TEXT, session_id TEXT REFERENCES consultation_sessions(id));
            CREATE TABLE doctors (id TEXT PRIMARY KEY);
            CREATE TABLE doctor_sessions (token TEXT PRIMARY KEY, doctor TEXT REFERENCES doctors(id));
            CREATE TABLE audit_events (id TEXT PRIMARY KEY);
            INSERT INTO consultation_sessions VALUES ('s1');
            INSERT INTO doctors VALUES ('doctor');
            INSERT INTO doctor_sessions VALUES ('expired','doctor');
            INSERT INTO audit_events VALUES ('preserve');
        """)
        db.execute("INSERT INTO audio_files VALUES ('audio','s1/clip.wav',5,?,'s1')", (sha256(b"audio").hexdigest(),))
        db.commit()
        try:
            yield database, db, uploads, audio, tmp_path / "backup"
        finally:
            database.dispose()


def test_joint_backup_restore_preserves_wal_audio_and_account_but_revokes_sessions(store, tmp_path):
    database, db, uploads, _, backup = store
    assert backup_bundle(database, uploads, backup) == 1
    assert db.execute("SELECT count(*) FROM doctor_sessions").fetchone()[0] == 1
    assert verify_bundle(backup) == 1
    restored = tmp_path / "restored"
    assert verify_bundle(backup, restore_to=restored) == 1
    assert (restored / "uploads/s1/clip.wav").read_bytes() == b"audio"
    assert not (backup / "uploads/unfinished.part").exists()
    for location in (backup, restored):
        with closing(sqlite3.connect(location / "zhenlu.db")) as snapshot:
            assert snapshot.execute("SELECT * FROM doctor_sessions").fetchall() == []
            assert snapshot.execute("SELECT * FROM doctors").fetchall() == [("doctor",)]
            assert snapshot.execute("SELECT * FROM audit_events").fetchall() == [("preserve",)]
    with pytest.raises(FileExistsError):
        verify_bundle(backup, restore_to=restored)
    with pytest.raises(FileExistsError):
        backup_bundle(database, uploads, backup)


@pytest.mark.parametrize("fault", ["missing", "wrong_data", "path", "foreign_key"])
def test_incomplete_sources_never_publish_a_bundle(store, fault):
    database, db, uploads, audio, backup = store
    if fault == "missing":
        audio.unlink()
    elif fault == "wrong_data":
        audio.write_bytes(b"other")
    elif fault == "path":
        db.execute("UPDATE audio_files SET stored_relpath='../uploads/s1/clip.wav'")
    else:
        db.execute("UPDATE audio_files SET session_id='missing'")
    db.commit()
    with pytest.raises(ValueError):
        backup_bundle(database, uploads, backup)
    assert not backup.exists()


@pytest.mark.parametrize("fault", ["db", "missing_audio", "old_audio", "manifest"])
def test_restore_refuses_corrupt_bundles(store, tmp_path, fault):
    database, db, uploads, _, backup = store
    db.execute("UPDATE audio_files SET sha256=NULL")
    db.commit()
    backup_bundle(database, uploads, backup)
    assert verify_bundle(backup) == 1
    if fault == "db":
        with closing(sqlite3.connect(backup / "zhenlu.db")) as changed:
            changed.execute("DELETE FROM audit_events")
            changed.commit()
    elif fault == "missing_audio":
        (backup / "uploads/s1/clip.wav").unlink()
    elif fault == "old_audio":
        (backup / "uploads/s1/clip.wav").write_bytes(b"other")
    else:
        path = backup / "manifest.json"
        manifest = json.loads(path.read_text())
        manifest["audio"] = {}
        path.write_text(json.dumps(manifest))
    target = tmp_path / "restored"
    with pytest.raises(ValueError):
        verify_bundle(backup, restore_to=target)
    assert not target.exists()


def test_maintenance_cli_with_application_schema(client, settings, tmp_path, monkeypatch):
    sid = client.post("/api/sessions", json={"patient_name": "合成录音"}).json()["id"]
    response = client.post(f"/api/sessions/{sid}/audio", files={"file": ("clip.wav", b"audio")})
    response.raise_for_status()
    monkeypatch.setattr(maintenance, "Settings", lambda: settings)
    backup, target = tmp_path / "joint", tmp_path / "restored"
    for args in (
        ["backup-bundle", "--output", str(backup)],
        ["verify-bundle", "--source", str(backup)],
        ["restore-bundle", "--source", str(backup), "--output", str(target)],
    ):
        monkeypatch.setattr(sys, "argv", ["app.maintenance", *args])
        maintenance.main()
    with closing(sqlite3.connect(target / "zhenlu.db")) as db:
        path, = db.execute("SELECT stored_relpath FROM audio_files WHERE session_id=?", (sid,)).fetchone()
    assert (target / "uploads" / path).read_bytes() == b"audio"
    assert client.get(f"/api/sessions/{sid}/audio").content == b"audio"

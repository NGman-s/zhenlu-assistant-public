from __future__ import annotations

from collections.abc import Iterator
from contextlib import closing
import re
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastapi import Request
from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool
from sqlalchemy.schema import CreateIndex, CreateTable

from app.models import Base, Patient


class Database:
    def __init__(self, url: str) -> None:
        engine_kwargs: dict[str, Any] = {"future": True, "hide_parameters": True}
        if url.startswith("sqlite"):
            engine_kwargs["connect_args"] = {"check_same_thread": False}
            if url in {"sqlite://", "sqlite:///:memory:"}:
                engine_kwargs["poolclass"] = StaticPool
        self.engine = create_engine(url, **engine_kwargs)
        self._change_token = object()
        if self.engine.dialect.name == "sqlite":
            @event.listens_for(self.engine, "connect")
            def configure_sqlite(connection, _):
                connection.execute("PRAGMA foreign_keys=ON")
                connection.execute("PRAGMA busy_timeout=10000")
        self.session_factory = sessionmaker(
            bind=self.engine, autoflush=False, expire_on_commit=False
        )

    def change_token(self, db: Session) -> object | None:
        """Return an invalidation token for idle streams, without caching patient data."""
        if self.engine.dialect.name != "sqlite":
            return None
        connection = db.connection()
        # SQLite counters are comparable only on the same physical connection.
        # data_version tracks external commits, total_changes tracks this connection.
        version = connection.exec_driver_sql("PRAGMA data_version").scalar_one()
        counters = (version, connection.connection.driver_connection.total_changes)
        if connection.info.get("stream_counters") != counters:
            self._change_token = object()
            connection.info["stream_counters"] = counters
        return self._change_token

    def create_all(self) -> None:
        self._backup_before_upgrade()
        Base.metadata.create_all(self.engine)
        self._allow_text_only_transcripts()
        with self.engine.begin() as connection:
            session_columns = {c["name"] for c in inspect(connection).get_columns("consultation_sessions")}
            if "patient_id" not in session_columns:
                connection.execute(text("ALTER TABLE consultation_sessions ADD COLUMN patient_id VARCHAR(32) REFERENCES patients(id)"))
                connection.execute(text("CREATE INDEX IF NOT EXISTS ix_consultation_sessions_patient_id ON consultation_sessions (patient_id)"))
            if "owner_id" not in session_columns:
                connection.execute(text("ALTER TABLE consultation_sessions ADD COLUMN owner_id VARCHAR(32) REFERENCES doctors(id)"))
                connection.execute(text("CREATE INDEX IF NOT EXISTS ix_consultation_sessions_owner_id ON consultation_sessions (owner_id)"))
            columns = {c["name"] for c in inspect(connection).get_columns("transcripts")}
            if "revision" not in columns:
                connection.execute(text("ALTER TABLE transcripts ADD COLUMN revision INTEGER NOT NULL DEFAULT 1"))
            if "state" not in columns:
                connection.execute(text("ALTER TABLE transcripts ADD COLUMN state VARCHAR(20) NOT NULL DEFAULT 'final'"))
            if "live_role" not in {c["name"] for c in inspect(connection).get_columns("transcript_segments")}:
                connection.execute(text("ALTER TABLE transcript_segments ADD COLUMN live_role JSON"))
            if "roles_pending_since" not in {c["name"] for c in inspect(connection).get_columns("advisor_states")}:
                connection.execute(text("ALTER TABLE advisor_states ADD COLUMN roles_pending_since TIMESTAMP"))
            # Include legacy databases. create_all only builds indexes for newly created tables.
            for statement in (
                "CREATE INDEX IF NOT EXISTS ix_session_owner_page ON consultation_sessions (owner_id, updated_at, created_at, id)",
                "CREATE INDEX IF NOT EXISTS ix_session_created ON consultation_sessions (created_at)",
                "CREATE INDEX IF NOT EXISTS ix_job_created ON processing_jobs (created_at)",
                "CREATE INDEX IF NOT EXISTS ix_advice_started ON advisor_runs (started_at)",
            ):
                connection.execute(text(statement))
        columns = inspect(self.engine).get_columns("audio_files")
        if not any(c["name"] == "sha256" for c in columns):
            with self.engine.begin() as connection:
                connection.execute(text("ALTER TABLE audio_files ADD COLUMN sha256 VARCHAR(64)"))
        with self.engine.begin() as connection:
            connection.execute(text("CREATE TABLE IF NOT EXISTS schema_migrations (version VARCHAR(80) PRIMARY KEY, applied_at VARCHAR(40) NOT NULL)"))
            for version in ("20261116_live_assistant", "20261124_follow_up", "live_speaker_roles_v1", "live_role_queue_v1",
                            "20261215_doctors_audit_review_timing"):
                if not connection.execute(text("SELECT version FROM schema_migrations WHERE version=:version"), {"version": version}).first():
                    connection.execute(text("INSERT INTO schema_migrations (version, applied_at) VALUES (:version, :at)"), {"version": version, "at": datetime.now(UTC).isoformat()})

    def _backup_before_upgrade(self) -> None:
        inspector = inspect(self.engine)
        tables = inspector.get_table_names()
        if "consultation_sessions" not in tables or self.engine.dialect.name != "sqlite":
            return
        missing = not {"processing_jobs", "assistant_turns", "structured_dialogues", "schema_migrations", "transcript_batches", "advisor_states", "advisor_runs"}.issubset(tables)
        missing |= not {"patients", "consultation_items", "consultation_item_actions", "creation_requests"}.issubset(tables)
        missing |= not {"doctors", "doctor_sessions", "audit_events", "draft_history", "quality_reports", "timing_events"}.issubset(tables)
        missing |= not {"patient_id", "owner_id"}.issubset({c["name"] for c in inspector.get_columns("consultation_sessions")})
        if "patients" in tables:
            missing |= "owner_id" not in {c["name"] for c in inspector.get_columns("patients")}
        if "transcript_segments" in tables:
            missing |= "live_role" not in {c["name"] for c in inspector.get_columns("transcript_segments")}
        if "advisor_states" in tables:
            missing |= "roles_pending_since" not in {c["name"] for c in inspector.get_columns("advisor_states")}
        if "transcripts" in tables:
            missing |= not {"revision", "state"}.issubset({c["name"] for c in inspector.get_columns("transcripts")})
            missing |= any(c["name"] == "audio_file_id" and not c["nullable"] for c in inspector.get_columns("transcripts"))
        if "audio_files" in tables:
            missing |= not any(c["name"] == "sha256" for c in inspector.get_columns("audio_files"))
        source = self.engine.url.database
        if missing and source and source != ":memory:":
            path = Path(source).resolve()
            stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
            self.backup(path.parent / "backups" / f"{path.stem}-before-{stamp}.sqlite3")

    def backup(self, destination: Path) -> Path:
        """SQLite backup API includes committed WAL content; never overwrite a backup."""
        if self.engine.dialect.name != "sqlite":
            raise ValueError("此备份命令仅支持 SQLite。")
        destination = destination.resolve()
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.open("xb").close()
        raw = self.engine.raw_connection()
        try:
            with closing(sqlite3.connect(destination)) as target:
                raw.driver_connection.backup(target)
                if target.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                    raise RuntimeError("备份完整性检查未通过。")
        except Exception:
            destination.unlink(missing_ok=True)
            raise
        finally:
            raw.close()
        return destination

    def _upgrade_patient_ownership(self, db: sqlite3.Connection) -> None:
        """Replace the old global patient_ref constraint without changing any patient IDs."""
        columns = {row[1] for row in db.execute("PRAGMA table_info(patients)")}
        if "owner_id" in columns:
            return
        if columns != {"id", "patient_name", "patient_ref", "created_at"}:
            raise RuntimeError("患者表含未知列，已中止自动迁移以保留数据。")
        table = Patient.__table__
        indexes = {index.name: str(CreateIndex(index).compile(self.engine)) for index in table.indexes}
        extras = db.execute("SELECT name, sql FROM sqlite_master WHERE tbl_name='patients' "
                            "AND type IN ('index', 'trigger') AND sql IS NOT NULL").fetchall()
        ddl = str(CreateTable(table).compile(self.engine)).replace("CREATE TABLE patients ", "CREATE TABLE patients_upgrade ", 1)
        db.execute(ddl)
        db.execute("INSERT INTO patients_upgrade (id, patient_name, patient_ref, created_at) "
                   "SELECT id, patient_name, patient_ref, created_at FROM patients")
        db.execute("DROP TABLE patients")
        db.execute("ALTER TABLE patients_upgrade RENAME TO patients")
        for statement in indexes.values():
            db.execute(statement)
        for name, statement in extras:
            if name not in indexes:
                db.execute(statement)
        if db.execute("PRAGMA foreign_key_check").fetchone() is not None:
            raise RuntimeError("患者表迁移未通过外键校验，已回滚。")

    def _allow_text_only_transcripts(self) -> None:
        """Upgrade the original SQLite schema atomically without losing records."""
        if self.engine.dialect.name != "sqlite":
            from sqlalchemy import inspect

            columns = inspect(self.engine).get_columns("transcripts")
            if "owner_id" not in {c["name"] for c in inspect(self.engine).get_columns("patients")}:
                raise RuntimeError("请先迁移 patients.owner_id 并将档案编号唯一约束改为按医生区分。")
            if any(c["name"] == "audio_file_id" and not c["nullable"] for c in columns):
                raise RuntimeError("请先将 transcripts.audio_file_id 迁移为可空，再启动服务。")
            return
        raw = self.engine.raw_connection()
        try:
            db = raw.driver_connection
            foreign_keys = db.execute("PRAGMA foreign_keys").fetchone()[0]
            db.execute("PRAGMA foreign_keys=OFF")
            db.execute("BEGIN IMMEDIATE")
            try:
                self._upgrade_patient_ownership(db)
                columns = db.execute("PRAGMA table_info(transcripts)").fetchall()
                column = next((item for item in columns if item[1] == "audio_file_id"), None)
                if column is None:
                    raise RuntimeError("转写数据表缺少 audio_file_id，无法迁移。")
                if column[3]:
                    ddl = db.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='transcripts'").fetchone()[0]
                    ddl, table_count = re.subn(r'(?i)^CREATE\s+TABLE\s+["`\[]?transcripts["`\]]?', 'CREATE TABLE transcripts_text_migration', ddl, count=1)
                    ddl, column_count = re.subn(r'(?i)(["`\[]?audio_file_id["`\]]?\s+VARCHAR\s*\(\s*32\s*\))\s+NOT\s+NULL\b', r'\1', ddl, count=1)
                    if table_count != 1 or column_count != 1:
                        raise RuntimeError("转写数据表结构与预期不符，未执行迁移。")
                    extra_sql = [r[0] for r in db.execute("SELECT sql FROM sqlite_master WHERE tbl_name='transcripts' AND type IN ('index', 'trigger') AND sql IS NOT NULL")]
                    db.execute(ddl)
                    db.execute("INSERT INTO transcripts_text_migration SELECT * FROM transcripts")
                    db.execute("DROP TABLE transcripts")
                    db.execute("ALTER TABLE transcripts_text_migration RENAME TO transcripts")
                    for statement in extra_sql:
                        db.execute(statement)
                    if db.execute("PRAGMA foreign_key_check").fetchone() is not None:
                        raise RuntimeError("数据库外键校验未通过，迁移已回滚。")
                db.commit()
            except Exception:
                db.rollback()
                raise
            finally:
                db.execute(f"PRAGMA foreign_keys={'ON' if foreign_keys else 'OFF'}")
        finally:
            raw.close()

    def dispose(self) -> None:
        self.engine.dispose()


def begin_read_snapshot(db: Session) -> None:
    """Keep multi-query responses on one SQLite snapshot until the session closes."""
    connection = db.connection()
    # sqlite3's legacy transaction mode does not start a transaction for SELECT.
    if connection.dialect.name == "sqlite" and not connection.connection.driver_connection.in_transaction:
        connection.exec_driver_sql("BEGIN")


def get_db(request: Request) -> Iterator[Session]:
    db: Session = request.app.state.db.session_factory()
    try:
        yield db
    finally:
        db.close()

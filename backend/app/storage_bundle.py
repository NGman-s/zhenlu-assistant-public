"""SQLite + immutable audio snapshots. Publish only after both parts verify."""
from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path, PureWindowsPath
from tempfile import TemporaryDirectory

from app.database import Database


@contextmanager
def _new_directory(output: Path):
    if output.exists() or output.is_symlink():
        raise FileExistsError("目标已存在，请使用新目录。")
    output = output.resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    # Stage on the destination filesystem for atomic publication. On failure
    # TemporaryDirectory cleans up only the randomly allocated staging area.
    with TemporaryDirectory(dir=output.parent, prefix=".bundle-") as tmp:
        stage = Path(tmp) / "data"
        stage.mkdir(mode=0o700)
        (stage / "uploads").mkdir(mode=0o700)
        yield stage
        if output.exists() or output.is_symlink():
            raise FileExistsError("目标已存在，请使用新目录。")
        stage.rename(output)


def _file(path: Path) -> dict:
    if path.is_symlink() or not path.is_file():
        raise ValueError("备份缺少文件或包含符号链接。")
    with path.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    return {"bytes": path.stat().st_size, "sha256": digest}


def _audio_path(root: Path, name: str) -> Path:
    # Database filenames always use POSIX separators, including on Windows.
    if (not isinstance(name, str) or "\\" in name or ":" in name or PureWindowsPath(name).anchor
            or any(part in ("", ".", "..") for part in name.split("/"))):
        raise ValueError("数据库中的录音路径不合法。")
    path = root / name
    if path.resolve() != root.absolute() / name or not path.is_file():
        raise ValueError("录音文件缺失或路径异常。")
    return path


def _audio_rows(snapshot: Path) -> list[tuple]:
    # A bundle always contains a self-contained, checkpointed SQLite database.
    if any(Path(str(snapshot) + suffix).exists() for suffix in ("-wal", "-journal")):
        raise ValueError("备份包含未合并的 SQLite 日志。")
    with closing(sqlite3.connect(snapshot.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)] or db.execute("PRAGMA foreign_key_check").fetchone():
            raise ValueError("SQLite 完整性或外键检查失败。")
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {"consultation_sessions", "audio_files"} <= tables:
            raise ValueError("备份缺少问诊或录音数据表。")
        if "doctor_sessions" in tables and db.execute("SELECT 1 FROM doctor_sessions LIMIT 1").fetchone():
            raise ValueError("备份仍含登录会话，拒绝恢复。")
        columns = {row[1] for row in db.execute("PRAGMA table_info(audio_files)")}
        digest = "sha256" if "sha256" in columns else "NULL"
        return db.execute(f"SELECT stored_relpath, size_bytes, {digest} FROM audio_files ORDER BY id").fetchall()


def _contents(directory: Path, *, copy_from: Path | None = None) -> dict:
    snapshot = directory / "zhenlu.db"
    contents = {"database": _file(snapshot), "audio": {}}
    uploads = directory / "uploads"
    if uploads.is_symlink() or not uploads.is_dir():
        raise ValueError("缺少 uploads 目录或目录异常。")
    for name, size, digest in _audio_rows(snapshot):
        if name in contents["audio"]:
            raise ValueError("多个录音记录指向同一文件。")
        if copy_from is not None:
            source = _audio_path(copy_from, name)
            target = uploads / name
            target.parent.mkdir(parents=True, exist_ok=True)
            with source.open("rb") as src, target.open("xb") as dst:
                shutil.copyfileobj(src, dst)
        info = _file(_audio_path(uploads, name))
        if info["bytes"] != size or (digest is not None and info["sha256"] != digest):
            raise ValueError("录音大小或摘要与数据库记录不一致。")
        contents["audio"][name] = info
    return contents


def backup_bundle(database: Database, uploads: Path, output: Path) -> int:
    if database.engine.dialect.name != "sqlite":
        raise ValueError("联合备份仅支持 SQLite。")
    source = database.engine.url.database
    if not source or not Path(source).is_file():
        raise ValueError("找不到原始 SQLite 数据库。")
    with _new_directory(output) as stage:
        snapshot = stage / "zhenlu.db"
        with closing(sqlite3.connect(snapshot)) as db:
            with closing(sqlite3.connect(Path(source).resolve().as_uri() + "?mode=ro", uri=True)) as original:
                original.backup(db)
            db.execute("PRAGMA journal_mode=DELETE")
            db.execute("PRAGMA secure_delete=ON")
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='doctor_sessions'").fetchone():
                db.execute("DELETE FROM doctor_sessions")
                db.commit()
        contents = _contents(stage, copy_from=uploads.resolve())
        manifest = {"version": 1, "created_at": datetime.now(UTC).isoformat(), **contents}
        (stage / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        return len(contents["audio"])


def verify_bundle(source: Path, *, restore_to: Path | None = None) -> int:
    source = source.resolve()
    path = source / "manifest.json"
    if path.is_symlink() or not path.is_file():
        raise ValueError("未找到备份清单。")
    manifest = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(manifest, dict) or manifest.get("version") != 1:
        raise ValueError("不支持该备份格式。")
    contents = _contents(source)
    if any(manifest.get(k) != v for k, v in contents.items()):
        raise ValueError("备份内容与清单不符。")
    if restore_to is not None:
        if restore_to.resolve().is_relative_to(source):
            raise ValueError("请将数据恢复到备份目录之外。")
        with _new_directory(restore_to) as stage:
            shutil.copyfile(source / "zhenlu.db", stage / "zhenlu.db")
            if _contents(stage, copy_from=source / "uploads") != contents:
                raise ValueError("恢复结果与清单不符。")
    return len(contents["audio"])

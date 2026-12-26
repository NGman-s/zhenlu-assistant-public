"""Run from backend: python -m app.maintenance backup --output <new-file>"""
from __future__ import annotations

import argparse
import sqlite3
from pathlib import Path

from app.config import Settings
from app.database import Database
from app.storage_bundle import backup_bundle, verify_bundle


def main() -> None:
    parser = argparse.ArgumentParser(description="诊录助手 SQLite 维护")
    parser.add_argument("action", choices=["backup", "check", "migrate", "backup-bundle", "verify-bundle", "restore-bundle"])
    parser.add_argument("--output", type=Path)
    parser.add_argument("--source", type=Path)
    args = parser.parse_args()
    if args.action in {"backup", "backup-bundle", "restore-bundle"} and args.output is None:
        parser.error("请用 --output 指定尚不存在的目标。")
    if args.action in {"verify-bundle", "restore-bundle"}:
        if args.source is None:
            parser.error("请用 --source 指定备份目录。")
        if args.action == "verify-bundle" and args.output:
            parser.error("只读校验无需 --output。")
        count = verify_bundle(args.source, restore_to=args.output)
        print(f"数据库与 {count} 个录音文件校验通过。")
        if args.output:
            print(f"已恢复至 {args.output.resolve()}，未切换运行中的服务，登录会话已清空。")
        return
    settings = Settings()
    database = Database(settings.database_url)
    try:
        if args.action == "backup":
            print(database.backup(args.output))
        elif args.action == "backup-bundle":
            count = backup_bundle(database, settings.upload_dir, args.output)
            print(f"已备份数据库及 {count} 个录音文件，登录会话已排除。")
        elif args.action == "migrate":
            database.create_all()
            print("数据库结构已更新；已有 SQLite 数据库升级前会自动备份。")
        else:
            if database.engine.dialect.name != "sqlite":
                parser.error("check 仅支持 SQLite")
            raw = database.engine.raw_connection()
            try:
                connection = raw.driver_connection
                integrity = connection.execute("PRAGMA integrity_check").fetchall()
                foreign_keys = connection.execute("PRAGMA foreign_key_check").fetchall()
                if integrity != [("ok",)] or foreign_keys:
                    raise SystemExit("数据库完整性或外键检查失败，请使用备份检查恢复。")
                print("数据库完整性与外键检查通过。")
            finally:
                raw.close()
    finally:
        database.dispose()


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, RuntimeError, sqlite3.Error) as exc:
        raise SystemExit(f"维护失败：{exc}") from None

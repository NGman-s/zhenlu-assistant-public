"""Offline API regression checks on a fixed, disposable synthetic workload."""
from __future__ import annotations

import argparse
import json
import logging
import math
from pathlib import Path
import sqlite3
from statistics import median
import sys
from tempfile import TemporaryDirectory
from time import perf_counter
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import event, insert

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
from app.config import Settings
from app.models import ConsultationSession, ProcessingJob, Transcript, TranscriptSegment

# P50 limits are generous for shared runners. SQL budgets catch hidden relationship
# loads independently of CPU speed. Keep P95 visible even on small local runs.
CASES = [
    ("all_sessions", "/api/sessions", 75, 6),
    ("first_page", "/api/sessions?limit=12", 45, 8),
    ("job", "/api/sessions/0/jobs/bench", 45, 8),
    ("advice_status", "/api/sessions/0/assistant/advice", 45, 9),
    ("snapshot", "/api/sessions/0/live/snapshot", 180, 13),
]


def _seed(engine):
    with engine.begin() as conn:
        conn.execute(insert(ConsultationSession), [
            dict(id=str(i), patient_name=f"Synthetic {i}", status="transcribed") for i in range(101)
        ])
        conn.execute(insert(Transcript), [
            dict(id=str(i), session_id=str(i), provider="synthetic", is_mock=True) for i in range(101)
        ])
        conn.execute(insert(TranscriptSegment), [
            dict(id=f"{i}-{j}", transcript_id=str(i), seq=j, speaker="未知", text="合成测试句子")
            for i in range(101) for j in range(1500 if i == 0 else 100)
        ])
        conn.execute(insert(ProcessingJob), [dict(
            id="bench", session_id="0", operation="transcribe", status="succeeded",
            provider="synthetic", dispatch_mode="inline", input_hash="bench",
        )])


def run(repeat):
    with patch.dict(Settings.model_config, env_file=None):
        from app import main
    provider = SimpleNamespace(name="synthetic", is_mock=True)
    with TemporaryDirectory() as tmp, patch.multiple(
        main, build_asr_provider=lambda _: provider, build_draft_provider=lambda _: provider,
        build_assistant_provider=lambda _: provider,
    ):
        root = Path(tmp)
        settings = Settings(_env_file=None, database_url=f"sqlite:///{root.as_posix()}/test.db",
                            upload_dir=root / "uploads", device_state_file=None, auth_mode="none",
                            dialogue_provider="rules", live_assistant_enabled=False, job_worker_enabled=False)
        with TestClient(main.create_app(settings)) as client:
            engine = client.app.state.db.engine
            _seed(engine)
            statements = []
            event.listen(engine, "before_cursor_execute", lambda conn, cursor, sql, *args: statements.append(sql))
            results = {}
            for name, url, max_ms, max_sql in CASES:
                warm = client.get(url)
                warm.raise_for_status()
                if name in ("first_page", "all_sessions"):
                    expected = 12 if name == "first_page" else 101
                    if len(warm.json()["items"]) != expected:
                        raise ValueError("Unexpected number of sessions")
                if name == "snapshot" and len(warm.json()["transcript"]["segments"]) != 1500:
                    raise ValueError("Incomplete transcript")
                durations, counts = [], []
                for _ in range(repeat):
                    statements.clear()
                    started = perf_counter()
                    response = client.get(url)
                    durations.append((perf_counter() - started) * 1000)
                    response.raise_for_status()
                    counts.append(len(statements))
                    if name != "snapshot" and any("transcript_segments" in s.lower() for s in statements):
                        raise ValueError(f"{name} loaded transcript text")
                results[name] = {
                    "median_ms": round(median(durations), 2),
                    "p95_ms": round(sorted(durations)[math.ceil(0.95 * repeat) - 1], 2),
                    "max_queries": max(counts), "median_limit_ms": max_ms, "query_limit": max_sql,
                    "passed": median(durations) <= max_ms and max(counts) <= max_sql,
                }
    return {"synthetic": True, "sessions": 101, "segments": 11500, "repeat": repeat,
            "python": sys.version.split()[0], "sqlite": sqlite3.sqlite_version, "results": results}


def main():
    parser = argparse.ArgumentParser(description="临时数据库后端性能回归")
    parser.add_argument("--repeat", type=int, default=20)
    parser.add_argument("--json", type=Path)
    parser.add_argument("--check", action="store_true", help="任一预算超限时返回非零状态")
    args = parser.parse_args()
    if args.repeat < 1:
        parser.error("--repeat 必须为正数")
    logging.disable(logging.INFO)
    report = run(args.repeat)
    if args.json:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        args.json.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(f"### Synthetic backend benchmark · 101 sessions · 11,500 segments · {args.repeat} requests per route\n")
    print("| Route | Median ms / limit | P95 ms | Max SQL / limit | Status |")
    print("|---|---:|---:|---:|---|")
    for key, r in report["results"].items():
        print(f"| {key} | {r['median_ms']} / {r['median_limit_ms']} | {r['p95_ms']} | "
              f"{r['max_queries']} / {r['query_limit']} | {'PASS' if r['passed'] else 'FAIL'} |")
    if args.check and not all(r["passed"] for r in report["results"].values()):
        raise SystemExit(1)


if __name__ == "__main__":
    main()

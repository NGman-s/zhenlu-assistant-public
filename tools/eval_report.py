#!/usr/bin/env python
"""Read-only evaluation report. See backend/OPERATIONS.md for annotation format."""
from __future__ import annotations

import argparse
from collections import defaultdict
from contextlib import closing
from datetime import UTC, datetime
import json
import math
import os
from pathlib import Path
import sqlite3
import sys
import unicodedata
from urllib.parse import quote
import wave

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "backend"))
from app.services.usage import reported_usage

DEFAULT_DB = PROJECT_ROOT / "backend" / "data" / "zhenlu.db"
TIMINGS = {
    "first": "转写启动 → 首句保存",
    "save": "服务端接收 → 句子保存",
    "visible": "服务端接收 → 转录可见",
    "speech_visible": "说话结束 → 转录可见",
    "advisor": "建议模型处理",
    "advice_visible": "服务端接收 → 建议可见",
    "speech_advice": "说话结束 → 建议可见",
    "draft": "病历生成",
}


def wav_duration_ms(path: Path) -> int | None:
    try:
        with wave.open(str(path), "rb") as handle:
            return round(handle.getnframes() * 1000 / handle.getframerate())
    except (wave.Error, OSError, EOFError, ZeroDivisionError):
        return None


def _time(value) -> datetime | None:
    if not value:
        return None
    try:
        stamp = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return stamp.astimezone(UTC).replace(tzinfo=None) if stamp.tzinfo else stamp


def _ms(start, end) -> float | None:
    if start is None or end is None or end < start:
        return None
    return round((end - start).total_seconds() * 1000, 3)


def percentile(values, fraction):
    ordered = sorted(x for x in values if x is not None)
    return ordered[math.ceil(len(ordered) * fraction) - 1] if ordered else None


def _normalize(text: str) -> str:
    return "".join(unicodedata.normalize("NFKC", text).split())


def edit_distance(a: str, b: str) -> int:
    """Myers' bit-vector Levenshtein distance for long consultation transcripts."""
    if len(a) > len(b):
        a, b = b, a
    if not a:
        return len(b)
    masks = defaultdict(int)
    for index, char in enumerate(a):
        masks[char] |= 1 << index
    high = 1 << (len(a) - 1)
    positive, negative, distance = -1, 0, len(a)
    for char in b:
        matches = masks.get(char, 0) | negative
        zeros = (((matches & positive) + positive) ^ positive) | matches
        plus = negative | ~(zeros | positive)
        minus = positive & zeros
        distance += bool(plus & high) - bool(minus & high)
        plus = (plus << 1) | 1
        positive = (minus << 1) | ~(zeros | plus)
        negative = zeros & plus
    return distance


def _score(row, labels, segments, turns):
    if not isinstance(labels, dict) or labels.keys() - {"text", "roles"}:
        raise ValueError("标注只支持 text 和 roles 字段。")
    reference = labels.get("text")
    if "text" in labels:
        if not isinstance(reference, str) or not _normalize(reference):
            raise ValueError("参考转录不能为空。")
        reference = _normalize(reference)
        row["chars"] = len(reference)
        row["edits"] = edit_distance(reference, _normalize("".join(s["text"] for s in segments)))
    roles = labels.get("roles", {})
    if not isinstance(roles, dict) or any(not k.isdecimal() or v not in ("医生", "患者") for k, v in roles.items()):
        raise ValueError("roles 应以句子序号为键，取值为医生或患者。")
    if not roles:
        return
    from app.providers.dialogue import explicit_role

    structured = {turn["segment_id"]: turn["role"] for turn in turns}
    predictions = {}
    for segment in segments:
        hint = json.loads(segment["live_role"] or "null") or {}
        speaker = explicit_role(segment["speaker"], segment["text"])
        if speaker == "未知":
            speaker = hint.get("role")
        predictions[str(segment["seq"])] = structured.get(segment["id"], speaker)
    row["role_count"] = len(roles)
    row["correct"] = sum(predictions.get(k) == v for k, v in roles.items())


def _usage(row, raw):
    usage = reported_usage(json.loads(raw or "{}"))
    if usage.cost is not None:
        row["cost"] = (row["cost"] or 0) + usage.cost
    row["unknown"] += int(usage.incomplete)
    if usage.asr_seconds is not None:
        row["billed_s"] = (row["billed_s"] or 0) + usage.asr_seconds
    for key in ("prompt_tokens", "completion_tokens"):
        if key in usage.tokens:
            row[key] = (row[key] or 0) + usage.tokens[key]


def _timings(row, events, jobs, runs):
    by_segment = defaultdict(dict)
    visible_runs = {}
    for event in events:
        at = _time(event["at"])
        if at is None:
            continue
        if event["event"] == "advice_visible":
            visible_runs.setdefault(event["run_id"], (event["segment_id"], at))
        elif event["segment_id"]:
            by_segment[event["segment_id"]].setdefault(event["event"], at)

    timings = row["timings"]
    def record(metric, start, end):
        value = _ms(start, end)
        if value is not None:
            timings[metric].append(value)
        return value

    for segment_id, seq in row["seqs"].items():
        stamps = by_segment[segment_id]
        received, spoken = stamps.get("segment_received"), stamps.get("speech_end")
        displayed = stamps.get("transcript_visible")
        row["sentences_ms"].append((seq, record("save", received, stamps.get("segment_saved")),
                                    record("visible", received, displayed), record("speech_visible", spoken, displayed)))

    saved = sorted(stamps["segment_saved"] for stamps in by_segment.values() if "segment_saved" in stamps)
    for job in jobs:
        _usage(row, job["metrics"])
        start, end = _time(job["started_at"]), _time(job["finished_at"])
        if job["operation"] == "transcribe" and start and end:
            first = next((at for at in saved if start <= at <= end), None)
            record("first", start, first)
            if job["status"] == "succeeded" and (duration := _ms(start, end)) is not None:
                row["transcribe_s"] = duration / 1000
        if job["operation"] in ("generate", "regenerate") and job["status"] == "succeeded":
            record("draft", start, end)
    for run in runs:
        _usage(row, run["metrics"])
        if run["status"] != "succeeded":
            continue
        record("advisor", _time(run["started_at"]), _time(run["finished_at"]))
        if run["id"] in visible_runs:
            segment, seen = visible_runs[run["id"]]
            stamps = by_segment[segment]
            record("advice_visible", stamps.get("segment_received"), seen)
            record("speech_advice", stamps.get("speech_end"), seen)


def _collect(db, uploads, annotations):
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA query_only=ON")
    db.execute("BEGIN")
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not isinstance(annotations, dict):
        raise ValueError("标注文件应为以会话 ID 为键的 JSON 对象。")
    rows = []
    for s in db.execute("SELECT id, status FROM consultation_sessions ORDER BY created_at, id"):
        sid = s["id"]
        row = dict(id=sid, name=f"S{len(rows)+1:03d}", status=s["status"], mock=False,
                   audio_s=None, sentences=0, speech_s=0, fields_total=0, fields_filled=0,
                   sources=0, covered=0, transcribe_s=None, draft_s=None, billed_s=None,
                   cost=None, unknown=0, prompt_tokens=None, completion_tokens=None,
                   chars=0, edits=0, correct=0, role_count=0, seqs={}, sentences_ms=[],
                   timings={key: [] for key in TIMINGS})
        audio = db.execute("SELECT stored_relpath, duration_ms FROM audio_files WHERE session_id=?", (sid,)).fetchone()
        if audio:
            ms = audio["duration_ms"]
            if not ms and uploads:
                path = (uploads / audio["stored_relpath"]).resolve()
                if path.is_relative_to(uploads) and path.is_file():
                    ms = wav_duration_ms(path)
            row["audio_s"] = ms / 1000 if ms else None
        t = db.execute("SELECT id, is_mock FROM transcripts WHERE session_id=?", (sid,)).fetchone()
        segments = []
        if t:
            row["mock"] = bool(t["is_mock"])
            segments = db.execute("SELECT * FROM transcript_segments WHERE transcript_id=? ORDER BY seq", (t["id"],)).fetchall()
            row["seqs"] = {seg["id"]: seg["seq"] for seg in segments}
            row["sentences"] = len(segments)
            row["speech_s"] = sum(max(seg["end_ms"] - seg["start_ms"], 0) for seg in segments
                                  if seg["start_ms"] is not None and seg["end_ms"] is not None) / 1000
        dialogue = db.execute("SELECT turns, is_mock FROM structured_dialogues WHERE session_id=?", (sid,)).fetchone()
        if dialogue:
            row["mock"] |= bool(dialogue["is_mock"])
        if sid in annotations:
            _score(row, annotations[sid], segments, json.loads(dialogue["turns"]) if dialogue else [])
        draft = db.execute("SELECT id, is_mock FROM record_drafts WHERE session_id=?", (sid,)).fetchone()
        if draft:
            row["mock"] |= bool(draft["is_mock"])
            for field in db.execute("SELECT value, source_segment_ids FROM draft_fields WHERE draft_id=?", (draft["id"],)):
                row["fields_total"] += 1
                if (field["value"] or "").strip() in ("", "未提及"):
                    continue
                row["fields_filled"] += 1
                valid = set(json.loads(field["source_segment_ids"] or "[]") or []) & row["seqs"].keys()
                row["sources"] += len(valid)
                row["covered"] += bool(valid)
        events = db.execute("SELECT segment_id, run_id, event, at FROM timing_events WHERE session_id=? ORDER BY at",
                            (sid,)) if "timing_events" in tables else []
        jobs = db.execute("SELECT operation, status, started_at, finished_at, metrics FROM processing_jobs "
                          "WHERE session_id=? ORDER BY created_at", (sid,))
        runs = db.execute("SELECT id, status, started_at, finished_at, metrics FROM advisor_runs WHERE session_id=?", (sid,))
        _timings(row, events, jobs, runs)
        if row["timings"]["draft"]:
            row["draft_s"] = row["timings"]["draft"][-1] / 1000
        del row["seqs"]
        rows.append(row)
    if annotations.keys() - {r["id"] for r in rows}:
        raise ValueError("标注文件包含数据库中不存在的会话。")
    return rows


def collect(db_path: Path, annotations=None, uploads=None) -> list[dict]:
    with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        return _collect(db, (uploads or db_path.parent / "uploads").resolve(), annotations if annotations is not None else {})


def sample() -> list[dict]:
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(Path(__file__).with_name("evaluation_sample.sql").read_text(encoding="utf-8"))
        return _collect(db, None, {"sample": {"text": "哪里不舒服？咳嗽三天。", "roles": {"0": "医生", "1": "患者"}}})


def _groups(rows, synthetic):
    if synthetic:
        yield "合成样例（全部指标为演示数据）", rows
        return
    for is_mock, label in [(False, "数据库记录（未标为模拟）"), (True, "数据库记录（含模拟输出）")]:
        subset = [row for row in rows if row["mock"] == is_mock]
        if subset:
            yield label, subset


def _stats(rows):
    for key, label in TIMINGS.items():
        values = [value for row in rows for value in row["timings"][key]]
        yield label, len(values), percentile(values, 0.5), percentile(values, 0.95)


def _fmt(value, places=2):
    return "—" if value is None else f"{value:.{places}f}".rstrip("0").rstrip(".")


def _ratio(rows, numerator, denominator):
    total = sum(r[denominator] for r in rows)
    count = sum(r[numerator] for r in rows)
    return f"{count}/{total}（{count / total:.1%}）" if total else "—"


def render(rows: list[dict], synthetic=False) -> str:
    lines = ["# 诊录助手问诊评测", "", "仅统计可配对的数据。— 表示缺少记录或标注。P50 与 P95 使用最近秩法。"]
    if not rows:
        lines += ["", "没有会话数据。"]
    for label, group in _groups(rows, synthetic):
        lines += ["", f"## {label} · {len(group)} 次问诊", "",
                  f"- 字符错误率 CER　{_ratio(group, 'edits', 'chars')}",
                  f"- 角色准确率　{_ratio(group, 'correct', 'role_count')}",
                  f"- 病历字段填充率　{_ratio(group, 'fields_filled', 'fields_total')}",
                  f"- 已填字段来源覆盖率　{_ratio(group, 'covered', 'fields_filled')}",
                  "", "| 耗时 | 样本数 | P50 (ms) | P95 (ms) |", "|---|---:|---:|---:|"]
        for metric, n, p50, p95 in _stats(group):
            lines.append(f"| {metric} | {n} | {_fmt(p50)} | {_fmt(p95)} |")
        lines += ["", "### 逐次问诊", "",
                  "| 编号 | 音频 (s) | 句数 | 语音 (s) | 已填/总字段 | 有效引用数 | 转写 (s) | 实时率 | 生成 (s) |",
                  "|---|---:|---:|---:|---:|---:|---:|---:|---:|"]
        for r in group:
            rtf = r["transcribe_s"] / r["audio_s"] if r["audio_s"] and r["transcribe_s"] is not None else None
            lines.append(f"| {r['name']} | {_fmt(r['audio_s'])} | {r['sentences']} | {_fmt(r['speech_s'])} | "
                         f"{r['fields_filled']}/{r['fields_total']} | {r['sources']} | {_fmt(r['transcribe_s'])} | "
                         f"{_fmt(rtf)} | {_fmt(r['draft_s'])} |")
        lines += ["", "### 模型用量", "",
                  "| 编号 | ASR 报告秒数 | 输入 Token | 输出 Token | 已知估算费用 (元) | 费用不完整的任务数 |",
                  "|---|---:|---:|---:|---:|---:|"]
        for r in group:
            lines.append(f"| {r['name']} | {_fmt(r['billed_s'])} | {_fmt(r['prompt_tokens'])} | "
                         f"{_fmt(r['completion_tokens'])} | {_fmt(r['cost'], 8)} | {r['unknown']} |")
        lines += ["", "### 逐句延迟 (ms)", "",
                  "| 编号 | 句序号 | 接收至保存 | 接收至可见 | 说话结束至可见 |", "|---|---:|---:|---:|---:|"]
        for r in group:
            for seq, saved, visible, speech in r["sentences_ms"]:
                lines.append(f"| {r['name']} | {seq} | {_fmt(saved)} | {_fmt(visible)} | {_fmt(speech)} |")
    lines += ["", "## 统计说明", "",
              "- 说话结束需采集端提供时间。可见时间取工作台回执，以对应句子为准。缺少任一时间或时间倒置时跳过该样本。",
              "- P95 统计成功的建议和病历生成任务。逐次表展示最近一次成功的转写和病历生成。实时率为转写耗时除以音频时长。",
              "- CER 按人工参考文本总字符数加权。角色准确率只计人工标注句。来源覆盖仅验证引用指向本次转录。",
              "- 已知估算包含任务及建议记录中已报告的费用，含重试。未报价、部分报价或未回传用量可造成低估。"]
    return "\n".join(lines)


def chart(rows, synthetic=False):
    """Self-contained SVG with a common scale for each data group."""
    groups = list(_groups(rows, synthetic))
    height = 70 + len(groups) * (70 + 42 * len(TIMINGS))
    lines = [f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 940 {height}" width="940" height="{height}">',
             '<title>各环节 P95 延迟及样本数</title>',
             '<rect width="100%" height="100%" fill="#f5f8fa"/>',
             '<g font-family="Microsoft YaHei, Noto Sans CJK SC, sans-serif" fill="#15344a">',
             '<text x="24" y="36" font-size="22" font-weight="700">诊录助手 · P95 延迟（毫秒）</text>']
    if not rows:
        lines.append('<text x="24" y="60">没有会话数据</text>')
    y = 72
    for label, group in groups:
        stats = list(_stats(group))
        scale = max(1, max(p95 or 0 for _, _, _, p95 in stats))
        lines.append(f'<text x="24" y="{y}" font-size="18" font-weight="600">{label}</text>')
        y += 38
        for metric, n, _, p95 in stats:
            width = (p95 or 0) / scale * 470
            lines.append(f'<text x="24" y="{y}">{metric}</text>')
            lines.append(f'<rect x="248" y="{y-16}" rx="4" width="470" height="20" fill="#dfe9ed"/>')
            lines.append(f'<rect x="248" y="{y-16}" rx="4" width="{width:.2f}" height="20" fill="#087f80"/>')
            lines.append(f'<text x="738" y="{y}">{_fmt(p95)}　n={n}</text>')
            y += 42
        y += 32
    return "\n".join(lines + ["</g></svg>"])


def main():
    parser = argparse.ArgumentParser(description="诊录助手只读评测")
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--db", type=Path)
    source.add_argument("--sample", action="store_true", help="仅使用内存中的合成数据")
    parser.add_argument("--uploads", type=Path)
    parser.add_argument("--labels", type=Path, help="人工标注 JSON")
    parser.add_argument("--md", type=Path, help="Markdown 报告，自动附 SVG")
    parser.add_argument("--svg", type=Path, help="指定 SVG 路径")
    args = parser.parse_args()
    if args.sample and (args.labels or args.uploads):
        parser.error("合成样例不读取外部标注或录音。")
    db = args.db or DEFAULT_DB
    svg = args.svg or (args.md.with_suffix(".svg") if args.md else None)
    outputs = [p for p in (args.md, svg) if p]
    if len({p.resolve() for p in outputs}) != len(outputs):
        parser.error("Markdown 和 SVG 需要不同路径。")
    if any(p.resolve() in {db.resolve(), args.labels.resolve() if args.labels else None} for p in outputs):
        parser.error("输出路径不能覆盖输入文件。")
    if any(path.suffix.lower() != ext for path, ext in ((args.md, ".md"), (svg, ".svg")) if path):
        parser.error("报告和图表请使用 .md 和 .svg 扩展名。")
    labels = json.loads(args.labels.read_text(encoding="utf-8-sig")) if args.labels else None
    rows = sample() if args.sample else collect(db, labels, args.uploads)
    report = render(rows, args.sample)
    if svg:
        svg.parent.mkdir(parents=True, exist_ok=True)
        svg.write_text(chart(rows, args.sample) + "\n", encoding="utf-8")
    if args.md:
        args.md.parent.mkdir(parents=True, exist_ok=True)
        relative = Path(os.path.relpath(svg, args.md.parent)).as_posix()
        report += f"\n\n![P95 延迟图]({quote(relative)})"
        args.md.write_text(report + "\n", encoding="utf-8")
    print(report)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, sqlite3.Error) as exc:
        raise SystemExit(f"评测失败：{exc}") from None

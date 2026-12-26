"""Exercise the application against a loopback model with synthetic data only."""
from __future__ import annotations

import argparse
import json
import logging
import os
from dataclasses import replace
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from time import perf_counter
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
from app.config import Settings
from app.constants import FIELD_DEFINITIONS
from app.providers import qwen_draft
from app.providers.base import TranscriptDocument
from app.services.live_assistant import claim_advice, execute_advice


EVIDENCE_PROMPT = """
逐字段核对证据。只写属于患者本人的事实。先看 speaker 再判断句中“我”和“他”指谁。
家属说“我有哮喘”只描述家属，患者既往史应输出“未提及”和空数组。
家属说“患者有哮喘”则可记录为“家属代述患者有哮喘”，引用该陈述。
接触者生病只表示接触史。医生询问、推测或建议不能充当事实证据。
只引用直接支持该字段的陈述句编号，不引用相邻提问。证据不足时填“未提及”和空数组。
"""


def synthetic_cases():
    yield "numbers", "医生：哪里不舒服？\n患者：咳嗽3天，昨晚体温38.5℃，没吃药。", "昨晚体温多少？"
    yield "family", "医生：有胸痛吗？\n患者：没有胸痛，只是嗓子疼。\n家属：我自己对青霉素过敏。", "患者本人对青霉素过敏吗？"
    yield "correction", "患者：咳嗽3天。\n患者：说错了，是咳嗽5天。\n患者：之前吃的药名记不清了。", "患者最终确认咳嗽几天？"
    for n, question in [(1, "患者明确说过对什么药过敏？"), (2, "患者的过敏史是什么？")]:
        name = f"case-{n:02d}"
        fixture = ROOT / "backend" / "tests" / "fixtures" / (name + ".json")
        turns = json.loads(fixture.read_text(encoding="utf-8"))["dialogue"]
        yield name, "\n".join(t["speaker"] + "：" + t["text"] for t in turns), question


def attribution_cases():
    yield "relative-self", "患者：头痛一天。\n家属：我是他姐姐，我本人对磺胺过敏。", None
    yield "relative-report", "患者：头痛一天。\n家属：我是他姐姐，患者本人对磺胺过敏。", None
    yield "contact", "医生：最近接触过生病的人吗？\n患者：室友上周得了流感，我今天有点咳嗽。", None
    yield "question-only", "患者：最近两天有点头痛。\n医生：以前有没有糖尿病？对阿司匹林过敏吗？", None


class ShortIdDraft:
    """A probe-only change: map per-request line numbers back to immutable IDs."""

    def __init__(self, provider):
        self.provider = provider
        self.name, self.is_mock = provider.name, provider.is_mock
        self.client = provider.client

    def generate(self, document):
        aliases = {str(i): item.id for i, item in enumerate(document.segments)}
        rows = tuple(replace(item, id=str(i)) for i, item in enumerate(document.segments))
        result = self.provider.generate(TranscriptDocument(document.id, rows))
        fields = tuple(replace(field, source_segment_ids=tuple(aliases[s] for s in field.source_segment_ids))
                       for field in result.fields)
        return replace(result, fields=fields)


def fixed_fields_adapter(complete):
    """Constrain the five keys on the wire. Keep the provider's source and content checks."""
    keys = [key for key, _ in FIELD_DEFINITIONS]
    item = {
        "type": "object", "additionalProperties": False,
        "required": ["value", "source_segment_ids"],
        "properties": {
            "value": {"type": "string"},
            "source_segment_ids": {"type": "array", "items": {"type": "string"}},
        },
    }
    layout = {"type": "json_schema", "json_schema": {
        "name": "fixed_draft", "strict": True,
        "schema": {"type": "object", "additionalProperties": False, "required": keys,
                   "properties": {key: item for key in keys}},
    }}

    def request(system, data, response_format, **kwargs):
        kwargs["schema_version"] = "probe-fixed-v1"
        result, metadata = complete(system, data, layout, **kwargs)
        if (not isinstance(result, dict) or set(result) != set(keys)
                or any(not isinstance(v, dict) or set(v) != {"value", "source_segment_ids"}
                       for v in result.values())):
            raise qwen_draft.DraftProviderError("draft_invalid_response", "固定字段输出不完整", metadata)
        return {"fields": [{"key": key, **result[key]} for key in keys]}, metadata

    return request


def add_visit(client, text=None, *, segments=None):
    created = client.post("/api/sessions", json={"patient_name": "本机合成测试"}).raise_for_status()
    sid = created.json()["id"]
    base = "/api/sessions/" + sid
    if segments is None:
        client.post(base + "/transcript/manual", json={"text": text}).raise_for_status()
    else:
        url = base + "/transcript/stream"
        revision = client.post(url).raise_for_status().json()["revision"]
        for i in range(0, len(segments), 50):
            batch = {"request_id": f"test-{i}", "expected_revision": revision, "segments": segments[i:i+50]}
            revision = client.post(url + "/segments", json=batch).raise_for_status().json()["revision"]
        client.post(url + "/complete", json={"expected_revision": revision}).raise_for_status()
    return base


def run(client, full, asr, attribution, quality_only=False):
    results = []

    def measure(name, kind, base, **args):
        started = perf_counter()
        if kind == "advice":
            claimed = claim_advice(client.app, base.split("/")[-1])
            if not claimed:
                raise RuntimeError("未成功领取实时建议任务")
            execute_advice(client.app, *claimed)
            response = client.get(base + "/assistant/advice/history").raise_for_status()
            job = response.json()["items"][0]
            body = job
        else:
            path = {"draft": "/draft", "question": "/assistant/questions",
                    "quality": "/quality/check", "roles": "/dialogue"}[kind]
            response = client.post(base + path, json=args or None)
            body = response.json()
            job = client.get(base + "/jobs?limit=1").raise_for_status().json()["items"][0]
        meta = job.get("metrics") or {}
        row = {"case": name, "task": kind, "elapsed_s": round(perf_counter() - started, 3),
               "usage": meta.get("usage"), "status": job["status"]}
        if job.get("error") or not response.is_success:
            row["error"] = (job.get("error") or body).get("code")
        elif kind == "draft":
            row["fields"] = {f["key"]: {"value": f["value"], "seq": [s["seq"] for s in f["sources"]]}
                             for f in body["draft"]["fields"]}
        elif kind == "question":
            row["answer_status"] = body["status"]
            row["answers"] = [{"text": a["text"], "sources": [s.get("field_key", s.get("seq")) for s in a["sources"]]}
                              for a in body["answers"]]
        elif kind == "roles":
            row["roles"] = [t["role"] for t in body["turns"]]
        elif kind == "advice":
            row["suggestions"] = [{k: item[k] for k in ("category", "title", "suggestion")}
                                  for item in body["suggestions"]]
            row["validation"] = meta.get("suggestion_validation", [])
        if kind == "quality" and response.is_success:
            # The backend preserves rule findings when the optional model review fails.
            row["model_issues"] = [i["kind"] for i in body["issues"] if i["origin"] == "model"]
            row["rules"] = [i["kind"] for i in body["issues"] if i["origin"] == "rules"]
        results.append(row)
        print(json.dumps(row, ensure_ascii=False), flush=True)
        return row

    if asr:
        for variant, group in asr.items():
            for record in group["rows"]:
                base = add_visit(client, segments=record["segments"])
                measure(variant + "-" + record["case"], "draft", base)
        return results

    cases = attribution_cases() if attribution else synthetic_cases()
    for name, text, question in cases:
        if quality_only and name != "numbers":
            continue
        base = add_visit(client, text)
        draft = measure(name, "draft", base)
        if not (full or quality_only):
            continue
        if full:
            measure(name, "question", base, question=question)
        if name == "numbers" and "fields" in draft:
            measure("as-generated", "quality", base, expected_revision=1, use_model=True)
            edited = client.patch(base + "/draft", json={"expected_revision": 1, "fields": [
                {"field_key": "present_illness", "value": "咳嗽3天，昨晚体温39.5℃。"}
            ]}).raise_for_status()
            measure("wrong-temperature", "quality", base,
                    expected_revision=edited.json()["draft"]["revision"], use_model=True)
        if name in ("family", "correction"):
            measure(name, "advice", base)
    if full:
        base = add_visit(client, "您好，今天哪里不舒服？\n我咳嗽三天了。\n您量过体温吗？\n量了，昨晚38.5度。")
        measure("unlabelled", "roles", base)
    return results


def main():
    parser = argparse.ArgumentParser(description="在临时库中用虚构问诊测试本机 OpenAI 兼容模型")
    parser.add_argument("--port", type=int, default=18081)
    parser.add_argument("--model", default="zhenlu-35-9b", help="本机模型别名，默认 %(default)s")
    parser.add_argument("--integrated", action="store_true", help="使用正式本地模式的来源编号策略与病史归属检查")
    inputs = parser.add_mutually_exclusive_group()
    inputs.add_argument("--full", action="store_true", help="追加问答、质检、建议和角色测试")
    inputs.add_argument("--quality-only", action="store_true", help="将体温由 38.5℃ 改为 39.5℃，对比前后质检结果")
    inputs.add_argument("--asr-report", type=Path, help="仅处理 probe_local_asr.py 的合成录音转写")
    inputs.add_argument("--attribution", action="store_true", help="仅测另外四条病史归属与证据样例")
    parser.add_argument("--short-ids", action="store_true", help="对比草稿引用短编号，保留后端校验")
    parser.add_argument("--fixed-fields", action="store_true", help="将草稿输出约束为五个固定键，保留后端校验")
    parser.add_argument("--evidence-prompt", action="store_true", help="仅在此次测试中追加证据归属示例")
    parser.add_argument("--json", type=Path, help="写入新的合成样例结果文件")
    args = parser.parse_args()
    if args.integrated and args.short_ids:
        parser.error("正式本地模式自动选择来源编号策略。")
    if args.json and args.json.exists():
        parser.error("输出文件已存在，请使用新路径。")
    if not 1 <= args.port <= 65535:
        parser.error("端口无效。")
    asr = None
    if args.asr_report:
        report = json.loads(args.asr_report.read_text(encoding="utf-8"))
        asr = report.get("results")
        if (report.get("synthetic") is not True or not asr or set(asr) - {"offline", "streaming"}
                or any([row["case"] for row in group["rows"]] != ["case-01", "case-02"] for group in asr.values())):
            parser.error("仅接受 probe_local_asr.py 的双样本合成结果。")
    logging.disable(logging.INFO)
    address = f"http://127.0.0.1:{args.port}/v1"
    key = os.environ.get("LOCAL_PROBE_KEY") or "loopback-test"
    with httpx.Client(trust_env=False, timeout=5) as check:
        available = check.get(address + "/models", headers={"Authorization": "Bearer " + key}).raise_for_status()
        if args.model not in {item["id"] for item in available.json()["data"]}:
            parser.error("本机服务的模型别名与 --model 不一致。")

    # Keep any installed cloud settings, application DB and proxy out of this process.
    env = {k: v for k, v in os.environ.items()
           if not k.upper().startswith("ZHENLU_") and not k.upper().endswith("_PROXY")}
    env["NO_PROXY"] = "*"
    with patch.dict(os.environ, env, clear=True), patch.dict(Settings.model_config, env_file=None), TemporaryDirectory() as tmp:
        from app.main import create_app

        # Historical baseline uses the unmodified OpenAI client, pinned to loopback too.
        settings = Settings(_env_file=None, database_url="sqlite:///" + Path(tmp, "probe.db").as_posix(),
                            inference_mode="local" if args.integrated else "cloud",
                            local_model_url=address, local_model=args.model, local_model_key=key,
                            local_live_assistant_enabled=args.full,
                            upload_dir=Path(tmp, "uploads"), qwen_base_url=address, qwen_api_key=key,
                            qwen_model=args.model, assistant_model=args.model, dialogue_provider="qwen",
                            fun_asr_api_key="", job_worker_enabled=False, qwen_max_retries=0,
                            live_assistant_enabled=args.full, live_assistant_debounce_seconds=0,
                            live_assistant_min_interval_seconds=0, qwen_timeout_seconds=60,
                            qwen_attempt_timeout_seconds=60)
        with TestClient(create_app(settings)) as client:
            if args.fixed_fields:
                draft_client = client.app.state.draft_provider.client
                draft_client.complete = fixed_fields_adapter(draft_client.complete)
            if args.short_ids:
                client.app.state.draft_provider = ShortIdDraft(client.app.state.draft_provider)
            prompt = qwen_draft.SYSTEM_PROMPT + (EVIDENCE_PROMPT if args.evidence_prompt else "")
            with patch.object(qwen_draft, "SYSTEM_PROMPT", prompt):
                results = run(client, args.full, asr, args.attribution, args.quality_only)
    if args.json:
        args.json.parent.mkdir(exist_ok=True, parents=True)
        with args.json.open("x", encoding="utf-8") as stream:
            json.dump({"synthetic": True, "model": args.model,
                       "short_ids": args.short_ids or (args.integrated and args.model != "zhenlu-35-4b"),
                       "integrated": args.integrated,
                       "fixed_fields": args.fixed_fields,
                       "evidence_prompt": args.evidence_prompt,
                       "results": results}, stream, ensure_ascii=False, indent=2)
    if any(row["status"] != "succeeded" or "error" in row for row in results):
        raise SystemExit("有任务未成功，请检查上方输出。")


if __name__ == "__main__":
    main()

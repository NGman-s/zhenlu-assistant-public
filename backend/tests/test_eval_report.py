from contextlib import closing
from pathlib import Path
import sqlite3
import sys
from xml.etree import ElementTree

import pytest


@pytest.fixture
def reports(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "tools"))
    import eval_report
    return eval_report


@pytest.mark.parametrize("a,b,distance", [
    ("", "abc", 3), ("abc", "", 3), ("病历", "病历", 0),
    ("kitten", "sitting", 3), ("头疼三天", "头痛了三天", 2), ("测" * 120, "测" * 119 + "试", 1),
])
def test_unicode_edit_distance(reports, a, b, distance):
    assert reports.edit_distance(a, b) == reports.edit_distance(b, a) == distance


def test_synthetic_timings_usage_annotations_and_svg(reports, tmp_path, monkeypatch):
    row, = reports.sample()
    assert (row["edits"], row["chars"], row["correct"], row["role_count"]) == (1, 11, 1, 2)
    assert row["sentences_ms"] == [(0, 30, 550, 820), (1, 40, 500, 800)]
    assert row["timings"]["advice_visible"] == [2600] and row["timings"]["speech_advice"] == [2900]
    assert row["timings"]["first"] == [2500] and row["timings"]["draft"] == [3500]
    assert row["cost"] == pytest.approx(0.005) and row["unknown"] == 1
    assert row["prompt_tokens"] == 230 and row["completion_tokens"] == 120
    assert reports.percentile(range(1, 21), 0.95) == 19
    markdown = tmp_path / "report.md"
    monkeypatch.setattr(sys, "argv", ["eval_report", "--sample", "--md", str(markdown)])
    reports.main()
    result = markdown.read_text(encoding="utf-8")
    assert "合成样例" in result and "(report.svg)" in result and "咳嗽" not in result
    assert ElementTree.parse(markdown.with_suffix(".svg")).getroot().tag.endswith("svg")


def test_report_is_read_only_and_never_invents_end_to_end_times(reports, tmp_path):
    path = tmp_path / "test #1.db"
    with closing(sqlite3.connect(path)) as db:
        db.executescript(Path(reports.__file__).with_name("evaluation_sample.sql").read_text(encoding="utf-8"))
        db.executescript("""
            DELETE FROM timing_events WHERE event='speech_end';
            UPDATE timing_events SET at='2025-01-01' WHERE event='transcript_visible';
            UPDATE draft_fields SET source_segment_ids='["wrong"]';
            UPDATE processing_jobs SET metrics='{"attempts":[{"usage":{"prompt_tokens":2}},
                {"usage":{"prompt_tokens":7}}],"usage":{"prompt_tokens":7}}' WHERE operation='generate';
        """)
    before = path.read_bytes()
    row, = reports.collect(path)
    assert path.read_bytes() == before
    assert row["timings"]["speech_visible"] == row["timings"]["visible"] == row["timings"]["speech_advice"] == []
    assert row["timings"]["advice_visible"] == [2600]
    assert row["prompt_tokens"] == 109 and row["covered"] == row["sources"] == 0
    assert "字符错误率 CER　—" in reports.render([row])
    with pytest.raises(ValueError):
        reports.collect(path, {"bad_id": {}})
    with pytest.raises(ValueError):
        reports.collect(path, {"sample": {"roles": {"0": "unknown"}}})


def test_report_from_application_schema_preserves_anonymity(reports, client):
    sid = client.post("/api/sessions", json={"patient_name": "虚构患者"}).json()["id"]
    url = f"/api/sessions/{sid}"
    client.post(url + "/transcript/stream").raise_for_status()
    saved = client.post(url + "/transcript/stream/segments", json={
        "expected_revision": 0, "request_id": "abc",
        "segments": [{"seq": 0, "speaker": "医生", "text": "虚构问诊原文"}],
    }).json()
    client.post(url + "/live/display", json={"segment_ids": [saved["segments"][0]["id"]]}).raise_for_status()
    path = Path(client.app.state.db.engine.url.database)
    row, = reports.collect(path, {sid: {"text": "虚构问诊原文", "roles": {"0": "医生"}}})
    assert row["edits"] == 0 and row["correct"] == 1
    assert row["timings"]["visible"] and row["timings"]["speech_visible"] == []
    report = reports.render([row]) + reports.chart([row])
    assert sid not in report and "虚构患者" not in report and "问诊原文" not in report

from datetime import timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import delete, update

from app.constants import FIELD_DEFINITIONS, UNMENTIONED
from app.models import ProcessingJob, utcnow
from app.providers.base import DraftResult, GeneratedField
from app.review_models import DraftEvent


def make_draft(client, text="患者：体温 38.5℃。", *, patient_id=None, values=None):
    class Provider:
        name, is_mock = "review-fixture", True

        def generate(self, transcript):
            fields = []
            for key, label in FIELD_DEFINITIONS:
                value = (values or {}).get(key, UNMENTIONED)
                source = () if value == UNMENTIONED else (transcript.segments[0].id,)
                fields.append(GeneratedField(key, label, value, source))
            return DraftResult(tuple(fields), self.name, True, "")

    client.app.state.draft_provider = Provider()
    identity = {"patient_id": patient_id} if patient_id else {"patient_name": "质控测试"}
    sid = client.post("/api/sessions", json=identity).json()["id"]
    url = f"/api/sessions/{sid}"
    client.post(url + "/transcript/manual", json={"text": text}).raise_for_status()
    client.post(url + "/draft").raise_for_status()
    return url


def edit(client, base, **values):
    return client.patch(base + "/draft", json={"expected_revision": 1,
                        "fields": [{"field_key": key, "value": value} for key, value in values.items()]})


def test_local_checks_resolutions_and_revision_fence(client):
    base = make_draft(client, "患者：体温 38.5℃。\n患者：我已经停药了。", values={
        "present_illness": "体温 37.5 度。", "medication_history": "每天服药。"})
    original = client.get(base).json()
    assert client.get(base + "/quality/report").json()["report_id"] is None
    report = client.post(base + "/quality/check").json()
    assert report["model_status"] == "not_requested"
    assert report["pending"] == 5
    issues = {i["field_key"]: i for i in report["issues"]}
    assert issues["present_illness"]["kind"] == "number_mismatch"
    assert issues["present_illness"]["evidence"][0]["text"] == "患者：体温 38.5℃。"
    assert issues["medication_history"]["kind"] == "statement_conflict"
    assert issues["medication_history"]["evidence"][0]["seq"] == 1
    assert issues["past_history"]["kind"] == "missing"
    path = "/quality/issues/" + issues["past_history"]["id"] + "/resolve"
    payload = {"expected_revision": 1, "note": "待下次复核"}
    resolved = client.post(base + path, json=payload).json()
    assert resolved["pending"] == 4
    assert client.post(base + path, json=payload).json() == resolved
    assert client.post(base + path, json={**payload, "status": "dismissed"}).status_code == 409
    assert client.get(base + "/quality/report").json() == client.post(base + "/quality/check").json() == resolved
    assert client.get(base).json() == original
    other = make_draft(client)
    assert client.post(other + path, json=payload).status_code == 404
    edit(client, base, present_illness="体温38.50°C", allergy_history="未问及").raise_for_status()
    assert client.post(base + path, json=payload).status_code == 409
    assert client.post(base + "/quality/check", json={"expected_revision": 1}).status_code == 409
    assert client.get(base + "/quality/report").json()["report_id"] is None
    new = client.post(base + "/quality/check", json={"expected_revision": 2}).json()
    assert new["report_id"] != report["report_id"]
    assert not any(i["kind"] == "number_mismatch" for i in new["issues"])
    assert any(i["kind"] == "missing_source" for i in new["issues"])
    client.post(base + "/confirm", json={"expected_revision": 2}).raise_for_status()
    assert client.get(base + "/quality/report").json() == new
    assert client.post(base + "/quality/check").status_code == 409
    assert client.post(base + path, json=payload).json()["code"] == "session_confirmed"


def test_history_references_only_the_selected_patients_prior_confirmed_record(client):
    patient = client.post("/api/patients", json={"patient_name": "受试者甲"}).json()["id"]
    first = make_draft(client, "患者：青霉素过敏。", patient_id=patient, values={
        "allergy_history": "青霉素过敏", "medication_history": "目前服用甲药"})
    saved = client.post(first + "/confirm", json={"expected_revision": 1}).json()["latest_record"]
    values = {"allergy_history": "否认药物过敏", "medication_history": "已停用甲药"}
    for pid in (patient, None):
        second = make_draft(client, "患者：没有过敏，已停药。", patient_id=pid, values=values)
        report = client.post(second + "/quality/check").json()
        issues = [i for i in report["issues"] if i["kind"] == "history_conflict"]
        if not pid:
            assert not issues and "青霉素" not in str(report)
            client.post(second + "/confirm", json={"expected_revision": 1}).raise_for_status()
            client.put(second + "/patient", json={"patient_id": patient}).raise_for_status()
            assert client.get(second + "/quality/report").json() == report
        else:
            assert {i["field_key"] for i in issues} == set(values)
            assert all(i["evidence"][0]["record_id"] == saved["id"] for i in issues)


def test_local_checks_do_not_treat_uncertain_or_family_speech_as_patient_facts(client):
    base = make_draft(client, (
        "患者：近视500度，体温38℃，每天服用0.5克。\n"
        "医生：您已经停药了？\n家属：我停药了。\n患者：我妈妈过敏。\n"
        "患者：不确定有没有过敏。\n患者：我没有停药。"
    ), values={"present_illness": "体温38度", "medication_history": "每天服用500 mg",
               "allergy_history": "没有过敏"})
    issues = client.post(base + "/quality/check").json()["issues"]
    assert {i["kind"] for i in issues} == {"missing"}


def test_draft_history_is_atomic_and_preserves_edits_suggestions_and_confirmation(client):
    base = make_draft(client)
    edit(client, base, present_illness="医生补充").raise_for_status()
    assert edit(client, base, present_illness="旧版本改写").status_code == 409
    client.post(base + "/draft/regenerate", json={"expected_revision": 2}).raise_for_status()
    client.post(base + "/confirm", json={"expected_revision": 3}).raise_for_status()
    path = base + "/draft/history"
    first = client.get(path + "?limit=2").json()
    second = client.get(path + "?offset=2").json()
    assert first["has_more"] and not second["has_more"]
    events = first["items"] + second["items"]
    assert [(e["action"], e["revision"]) for e in events] == [
        ("confirm", 3), ("regenerate", 3), ("edit", 2), ("generate", 1)]
    assert events[0]["confirmed_version"] == 1
    change = events[1]["changes"][0]
    assert change["before"]["value"] == change["after"]["value"] == "医生补充"
    assert change["after"]["suggestion"] == UNMENTIONED
    params = {"before_id": events[3]["id"], "after_id": events[0]["id"]}
    diff = client.get(path + "/compare", params=params).json()["changes"][0]
    assert diff["before"]["value"] == UNMENTIONED and diff["after"]["value"] == "医生补充"
    other = make_draft(client)
    assert client.get(other + "/draft/history/compare", params=params).status_code == 404


def test_old_draft_gets_honest_baseline_before_first_edit(client):
    base = make_draft(client)
    with client.app.state.db.session_factory() as db:
        db.execute(delete(DraftEvent))
        db.commit()
    assert client.get(base + "/draft/history").json()["items"][0]["action"] == "baseline"
    edit(client, base, allergy_history="患者自述").raise_for_status()
    events = client.get(base + "/draft/history").json()["items"]
    assert events[1]["action"] == "baseline" and events[0]["changes"][0]["before"]["value"] == UNMENTIONED


@pytest.mark.parametrize("outcome", ["success", "wrong_quote", "late"])
def test_model_check_is_opt_in_grounded_and_metered(client, outcome):
    base = make_draft(client, values={"present_illness": "体温37.5℃"})
    calls = []

    def complete(prompt, context, schema, **kwargs):
        calls.append(context)
        if outcome == "late":
            edit(client, base, present_illness="已修正").raise_for_status()
        else:
            issue = client.get(base + "/quality/report").json()["issues"][0]
            client.post(base + "/quality/issues/" + issue["id"] + "/resolve",
                        json={"expected_revision": 1}).raise_for_status()
        quote = "伪造原话" if outcome == "wrong_quote" else "体温 38.5℃"
        return {"issues": [{"field_key": "present_illness", "kind": "number", "quote": quote,
                             "segment_id": context["segments"][0]["id"], "draft_quote": "体温37.5℃"}]}, {
            "usage": {"completion_tokens": 100}}

    check = base + "/quality/check"
    assert client.post(check, json={"use_model": True}).status_code == 422
    request = {"use_model": True, "expected_revision": 1}
    assert client.post(check, json=request).json()["model_status"] == "unavailable"
    client.app.state.draft_provider.client = SimpleNamespace(complete=complete)
    assert client.post(check).json()["model_status"] == "not_requested"
    assert not calls
    response = client.post(check, json=request)
    report = client.get(base + "/quality/report").json()
    if outcome == "late":
        assert response.status_code == 409
        assert not report["report_id"]
    else:
        assert response.json() == report
        assert report["issues"][0]["resolution"]["status"] == "reviewed"
        assert client.post(check, json=request).json() == report
        assert report["model_status"] == ("succeeded" if outcome == "success" else "failed")
        assert bool([i for i in report["issues"] if i["origin"] == "model"]) == (outcome == "success")
    assert len(calls) == 1 and "质控测试" not in str(calls)
    assert client.get(base + "/usage").json()["reported_tokens"]["completion_tokens"] == 100


def test_expired_model_call_preserves_local_decisions_and_needs_explicit_retry(client):
    base = make_draft(client)
    request = {"use_model": True, "expected_revision": 1}
    calls = []
    check = base + "/quality/check"
    original = client.get(base).json()

    def complete(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            in_flight = client.post(check, json=request).json()
            assert in_flight["model_status"] == "running"
            issue_id = in_flight["issues"][0]["id"]
            client.post(base + "/quality/issues/" + issue_id + "/resolve",
                        json={"expected_revision": 1, "status": "dismissed"}).raise_for_status()
            with client.app.state.db.session_factory() as db:
                db.execute(update(ProcessingJob).where(ProcessingJob.operation == "quality").values(
                    lease_expires_at=utcnow() - timedelta(seconds=1)))
                db.commit()
        return {"issues": []}, {}

    client.app.state.draft_provider.client = SimpleNamespace(complete=complete)
    response = client.post(check, json=request)
    assert response.status_code == 409 and response.json()["code"] == "job_expired"
    local = client.get(base + "/quality/report").json()
    assert local["model_status"] == "interrupted"
    assert local["issues"][0]["resolution"]["status"] == "dismissed"
    assert client.post(check, json=request).json() == local
    assert len(calls) == 1
    retried = client.post(check, json={**request, "retry_failed": True}).json()
    assert retried == {**local, "model_status": "succeeded"}
    assert len(calls) == 2
    assert client.get(base).json() == original

import json
from dataclasses import replace
from unittest.mock import Mock

import httpx
import pytest

from app.config import Settings
from app.constants import FIELD_KEYS, UNMENTIONED
from app.providers.base import TranscriptDocument, TranscriptSegmentData
from app.providers.qwen_client import DraftProviderError
from app.providers.qwen_draft import QwenDraftProvider


@pytest.fixture
def local_settings():
    return Settings(_env_file=None, inference_mode="local", local_model_key="test-key",
                    local_model="zhenlu-35-9b", local_model_url="http://127.0.0.1:18081/v1")


@pytest.fixture
def local_provider(local_settings):
    provider = QwenDraftProvider.from_settings(local_settings)
    provider.client.complete = Mock()
    return provider


def result(value, sources, key="allergy_history"):
    return {"fields": [
        {"key": k, "value": value if key == k else UNMENTIONED,
         "source_segment_ids": sources if key == k else []} for k in FIELD_KEYS
    ]}, {"model": "zhenlu-35-9b"}


def test_short_ids_are_per_request_and_the_original_document_is_unchanged(local_provider):
    doctor = TranscriptSegmentData("original-doctor", 7, "医生", "有没有药物过敏？")
    patient = TranscriptSegmentData("original-patient", 9, "患者", "青霉素过敏。", role="患者", role_basis="explicit")
    document = TranscriptDocument("first", (doctor, patient))
    local_provider.client.complete.return_value = result("青霉素过敏", ["1", "0", "1"])
    draft = local_provider.generate(document)
    sent = local_provider.client.complete.call_args.args[1]["segments"]
    assert [s["id"] for s in sent] == ["0", "1"]
    assert sent[1]["role_basis"] == "explicit"
    assert draft.fields[-1].value == "青霉素过敏"
    assert draft.fields[-1].source_segment_ids == (patient.id, doctor.id)
    assert draft.fields[1].value == UNMENTIONED and not draft.fields[1].source_segment_ids
    assert document.segments[1].id == "original-patient"
    other = TranscriptDocument("second", (replace(doctor, id="a"), replace(patient, id="b")))
    assert local_provider.generate(other).fields[-1].source_segment_ids == ("b", "a")


@pytest.mark.parametrize("ref", [0, "-1", "1", "00", "original", " 0", "０"])
def test_local_draft_rejects_noncanonical_or_foreign_ids(local_provider, ref):
    document = TranscriptDocument("sample", (TranscriptSegmentData("original", 0, "患者", "有过敏史"),))
    local_provider.client.complete.return_value = result("有过敏史", [ref])
    with pytest.raises(DraftProviderError) as error:
        local_provider.generate(document)
    assert error.value.code == "draft_invalid_response"


def test_duplicate_persistent_ids_cannot_be_hidden_by_local_aliases(local_provider):
    first = TranscriptSegmentData("duplicate", 0, "医生", "有没有过敏？")
    with pytest.raises(DraftProviderError) as error:
        local_provider.generate(TranscriptDocument("sample", (first, replace(first, seq=1))))
    assert error.value.code == "draft_input_invalid"
    local_provider.client.complete.assert_not_called()


@pytest.mark.parametrize("speaker,text", [
    ("家属", "我是他姐姐，我本人对磺胺过敏。"),
    ("未知", "家属：我自己对青霉素过敏。"),
    ("患者家属", "患者有头痛，我自己对青霉素过敏。"),
    ("家属", "患者本人对磺胺过敏，我自己对青霉素过敏。"),
])
def test_family_history_is_flagged_and_the_original_evidence_is_kept(local_provider, speaker, text):
    document = TranscriptDocument("sample", (
        TranscriptSegmentData("q", 0, "医师", "有无过敏史"),
        TranscriptSegmentData("a", 1, speaker, text),
    ))
    local_provider.client.complete.return_value = result("患者对青霉素过敏", ["0", "1"])
    draft = local_provider.generate(document)
    field = draft.fields[-1]
    assert "待核对" in field.value and "青霉素" not in field.value
    assert field.source_segment_ids == ("q", "a")
    assert "过敏史" in draft.notice


def test_family_can_report_an_explicit_patient_allergy(local_provider):
    segment = TranscriptSegmentData("a", 0, "家属", "家属：我是他姐姐，患者本人对磺胺过敏。")
    local_provider.client.complete.return_value = result("患者对磺胺过敏", ["0"])
    draft = local_provider.generate(TranscriptDocument("sample", (segment,)))
    assert draft.fields[-1].value == "患者对磺胺过敏"
    assert draft.fields[-1].source_segment_ids == ("a",)
    assert "家属代述" in draft.notice


def test_family_self_history_with_an_unrelated_patient_citation_is_still_flagged(local_provider):
    document = TranscriptDocument("sample", (
        TranscriptSegmentData("patient", 0, "患者", "我头疼。"),
        TranscriptSegmentData("relative", 1, "家属", "我自己对青霉素过敏。"),
    ))
    local_provider.client.complete.return_value = result("患者对青霉素过敏", ["0", "1"])
    field = local_provider.generate(document).fields[-1]
    assert field.value.startswith("待核对")
    assert field.source_segment_ids == ("patient", "relative")


def test_local_4b_uses_original_ids_and_keeps_attribution_checks(local_settings):
    provider = QwenDraftProvider.from_settings(local_settings.model_copy(update={"local_model": "zhenlu-35-4b"}))
    provider.client.complete = Mock(return_value=result("患者对磺胺过敏", ["original"]))
    segment = TranscriptSegmentData("original", 0, "家属", "我自己对磺胺过敏。")
    draft = provider.generate(TranscriptDocument("sample", (segment,)))
    assert provider.client.complete.call_args.args[1]["segments"][0]["id"] == "original"
    assert draft.fields[-1].source_segment_ids == ("original",)
    assert "待核对" in draft.fields[-1].value


def test_cloud_keeps_original_ids_and_existing_prompt():
    settings = Settings(_env_file=None, inference_mode="cloud", qwen_base_url="https://example.test/v1",
                        qwen_api_key="test-key")
    provider = QwenDraftProvider.from_settings(settings)
    provider.client.complete = Mock(return_value=result("磺胺过敏", ["original"]))
    segment = TranscriptSegmentData("original", 0, "患者", "磺胺过敏。")
    draft = provider.generate(TranscriptDocument("sample", (segment,)))
    assert provider.client.complete.call_args.args[1]["segments"][0]["id"] == "original"
    assert provider.client.complete.call_args.kwargs["prompt_version"] == "draft-v2"
    assert draft.fields[-1].source_segment_ids == ("original",)


def test_only_doctor_questions_cannot_support_a_diagnosis(local_provider):
    document = TranscriptDocument("sample", (
        TranscriptSegmentData("q1", 0, "医生", "以前有没有糖尿病"),
        TranscriptSegmentData("q2", 1, "未知", "医师：血糖异常吗？"),
    ))
    local_provider.client.complete.return_value = result("有糖尿病史", ["0", "1"], key="past_history")
    draft = local_provider.generate(document)
    field = draft.fields[2]
    assert "待核对" in field.value and "糖尿病" not in field.value
    assert field.source_segment_ids == ("q1", "q2")
    assert "既往史" in draft.notice


def test_local_draft_preserves_a_doctor_observation_and_does_not_trust_inferred_roles(local_provider):
    document = TranscriptDocument("sample", (
        TranscriptSegmentData("observation", 0, "医生", "体温38.5℃。之前吃药了吗？"),
        TranscriptSegmentData("unknown", 1, "未知", "头痛三天？", role="医生", role_basis="inferred"),
    ))
    for ref, value in (("0", "体温38.5℃"), ("1", "头痛三天，待核对")):
        local_provider.client.complete.return_value = result(value, [ref], key="present_illness")
        draft = local_provider.generate(document)
        assert draft.fields[1].value == value


def test_local_family_guard_reaches_the_api_with_resolvable_citations(client, local_settings):
    def handler(request):
        assert str(request.url) == "http://127.0.0.1:18081/v1/chat/completions"
        body = json.loads(request.content)
        rows = json.loads(body["messages"][1]["content"])["segments"]
        assert [row["id"] for row in rows] == ["0", "1"]
        assert rows[1]["speaker"] == "家属"
        data, _ = result("患者对青霉素过敏", ["1"])
        return httpx.Response(200, json={
            "model": body["model"], "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(data)}}],
        })

    local_provider = QwenDraftProvider.from_settings(local_settings)
    local_provider.client.transport = httpx.MockTransport(handler)
    client.app.state.draft_provider = local_provider
    sid = client.post("/api/sessions", json={"patient_name": "虚构测试"}).json()["id"]
    base = f"/api/sessions/{sid}"
    saved = client.post(base + "/transcript/manual", json={"text": "患者：嗓子疼。\n家属：我自己对青霉素过敏。"})
    source = saved.json()["transcript"]["segments"][1]
    draft = client.post(base + "/draft").json()["draft"]
    allergy = draft["fields"][-1]
    assert "待核对" in allergy["value"] and "青霉素" not in allergy["value"]
    assert allergy["sources"][0]["id"] == source["id"]
    assert allergy["sources"][0]["text"] == source["text"]

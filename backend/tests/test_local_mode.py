import json

from fastapi.testclient import TestClient
import httpx
import pytest

from app.config import Settings
from app.main import create_app
from app.providers.assistant import build_assistant_provider
from app.providers.clinical_advisor import build_clinical_advisor
from app.providers.dialogue import build_dialogue_provider
from app.providers.fun_asr import FunAsrProvider
from app.providers.qwen_audio_asr import QwenAudioAsrProvider
from app.providers.qwen_client import DraftProviderError, QwenJsonClient
from app.providers.registry import build_draft_provider

MODEL = "zhenlu-35-9b"


def configured(**kwargs):
    return Settings(
        _env_file=None, local_model_key="temporary-test-token", dialogue_provider="qwen",
        qwen_base_url="https://example.invalid/v1", qwen_api_key="ignored-cloud",
        fun_asr_api_key="ignored-voice", qwen_input_price_per_million=1,
        qwen_output_price_per_million=2, live_assistant_enabled=True, **kwargs,
    )


def test_local_default_does_not_inherit_cloud_credentials_or_automatic_advice(monkeypatch):
    monkeypatch.delenv("ZHENLU_INFERENCE_MODE", raising=False)
    cfg = configured()
    assert cfg.inference_mode == "local" and not cfg.live_assistant_enabled
    assert not cfg.qwen_api_key.get_secret_value() and not cfg.fun_asr_api_key.get_secret_value()
    with pytest.raises(ValueError):
        FunAsrProvider.from_settings(cfg)
    with pytest.raises(ValueError):
        QwenAudioAsrProvider(cfg)
    assert configured(local_live_assistant_enabled=True).live_assistant_enabled
    for factory in (build_draft_provider, build_assistant_provider, build_dialogue_provider, build_clinical_advisor):
        client = factory(cfg).client
        assert client.url == "http://127.0.0.1:18081/v1/chat/completions"
        assert client.model == MODEL and client.api_key == "temporary-test-token"
        assert client.timeout == client.attempt_timeout == cfg.qwen_timeout_seconds == 90
        assert client.max_retries == 0 and client.local_only


@pytest.mark.parametrize("url", [
    "https://example.invalid/v1", "http://localhost:8080/v1", "http://127.0.0.1:18081@host/v1",
    "http://127.0.0.1:0/v1", "http://127.0.0.1:65536/v1", "http://127.0.0.1:18081/v1?url=x",
])
def test_local_model_rejects_non_loopback_and_ambiguous_urls(url):
    with pytest.raises(ValueError):
        QwenJsonClient.from_settings(configured(local_model_url=url))


def call(client):
    return client.complete("test", {"test": True}, {}, prompt_version="test", schema_version="test")


def test_local_request_isolated_from_proxy_and_cloud_prices(monkeypatch):
    client = QwenJsonClient.from_settings(configured())
    transport_options = []
    original = httpx.AsyncClient
    def track(**kwargs):
        transport_options.append(kwargs)
        return original(**kwargs)

    def answer(request):
        assert request.url.host == "127.0.0.1" and request.url.port == 18081
        assert request.headers["Authorization"] == "Bearer temporary-test-token"
        body = json.loads(request.content)
        assert body["chat_template_kwargs"] == {"enable_thinking": False}
        return httpx.Response(200, json={"model": MODEL, "usage": {"prompt_tokens": 10, "completion_tokens": 7},
                                         "choices": [{"finish_reason": "stop", "message": {"content": "{}"}}]})

    monkeypatch.setattr(httpx, "AsyncClient", track)
    client.transport = httpx.MockTransport(answer)
    _, metrics = call(client)
    assert not transport_options[0]["trust_env"] and not transport_options[0]["follow_redirects"]
    assert metrics["cost_status"] == "not_billed" and metrics["estimated_cost_cny"] == 0
    assert metrics["usage"]["prompt_tokens"] == 10


@pytest.mark.parametrize("status,body,code", [
    (200, {"model": "other"}, "provider_changed"),
    (400, {"error": {"type": "exceed_context_size_error"}}, "draft_context_exceeded"),
    (429, {}, "draft_rate_limited"), (503, {}, "draft_upstream_error"),
    (302, {}, "draft_request_failed"),
])
def test_local_declines_bad_response_without_fallback(status, body, code):
    seen = []
    def respond(request):
        seen.append(request.url.host)
        return httpx.Response(status, json=body, headers={"Location": "https://example.invalid/v1"})

    client = QwenJsonClient.from_settings(configured())
    client.transport = httpx.MockTransport(respond)
    with pytest.raises(DraftProviderError) as failure:
        call(client)
    assert failure.value.code == code and seen == ["127.0.0.1"]
    assert failure.value.metadata["attempts"][0]["cost_status"] == "not_billed"
    assert "temporary-test-token" not in str(failure.value.metadata)


def test_local_health_reports_missing_token_without_breaking_manual_input(settings, monkeypatch):
    monkeypatch.setattr("app.main.build_draft_provider", build_draft_provider)
    monkeypatch.setattr("app.main.build_assistant_provider", build_assistant_provider)
    with TestClient(create_app(settings)) as client:
        body = client.get("/api/health").json()
        assert body["inference_mode"] == "local" and not body["local_model_ready"]
        assert body["local_model"] == MODEL and "local_model" in body["degraded_services"]
        overview = client.get("/api/admin/overview").raise_for_status().json()
        assert overview["degraded_services"] == body["degraded_services"] and not overview["local_model_ready"]
        sid = client.post("/api/sessions", json={"patient_name": "合成"}).json()["id"]
        url = "/api/sessions/" + sid
        client.post(url + "/transcript/manual", json={"text": "患者：咳嗽。"}).raise_for_status()
        assert client.post(url + "/draft").status_code == 503
        assert client.get(url + "/transcript").json()["segments"]


def test_local_health_checks_model_without_sending_records(monkeypatch):
    client = QwenJsonClient.from_settings(configured())
    original = httpx.Client
    answers = iter((MODEL, "wrong"))
    def reply(request):
        assert request.url.path == "/v1/models" and not request.content
        return httpx.Response(200, json={"data": [{"id": next(answers)}]})
    def create(**kwargs):
        assert not kwargs["trust_env"] and not kwargs["follow_redirects"]
        return original(transport=httpx.MockTransport(reply), **kwargs)
    monkeypatch.setattr(httpx, "Client", create)
    assert client.local_ready()
    assert not client.local_ready()

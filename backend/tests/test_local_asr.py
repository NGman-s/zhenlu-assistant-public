import sys
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.providers import local_asr
from app.providers.base import AsrSegment
from app.providers.fun_asr import AsrProviderError
from app.providers.registry import build_asr_provider


@pytest.fixture
def model_dir(tmp_path):
    for name in ("tokens.txt", "model.int8.onnx"):
        (tmp_path / name).write_bytes(b"test")
    return tmp_path


class Recognizer:
    text = " 助手测试 "

    def create_stream(self):
        def accept(rate, samples):
            assert rate == 16_000 and len(samples) <= 20 * rate

        return SimpleNamespace(accept_waveform=accept)

    def decode_stream(self, stream):
        stream.result = SimpleNamespace(text=self.text)


@pytest.fixture
def provider(model_dir, monkeypatch):
    monkeypatch.setattr(local_asr, "_load_model", lambda directory: Recognizer())
    settings = Settings(_env_file=None, inference_mode="local", local_asr_dir=model_dir,
                        asr_provider="qwen-audio-asr", fun_asr_api_key="unused")
    return build_asr_provider(settings)


@pytest.mark.parametrize("missing", ["model", "av", "sherpa_onnx", "numpy"])
def test_missing_assets_degrade_without_cloud_or_upload(monkeypatch, settings, model_dir, missing):
    if missing == "model":
        (model_dir / "model.int8.onnx").unlink()
    else:
        monkeypatch.setitem(sys.modules, missing, None)
    monkeypatch.setattr("app.main.build_asr_provider", build_asr_provider)
    settings.inference_mode = "local"
    settings.local_asr_dir = model_dir
    settings.job_worker_enabled = False
    with TestClient(create_app(settings)) as client:
        health = client.get("/api/health").json()
        assert "asr" in health["degraded_services"]
        assert health["asr_provider"] == "asr:unavailable"
        assert client.post("/api/sessions", json={"patient_name": "合成样例"}).is_success


def test_invalid_type_and_inference_errors_never_expose_input(tmp_path, monkeypatch, provider):
    path = tmp_path / "sensitive.txt"
    with pytest.raises(AsrProviderError) as invalid:
        provider.transcribe(path, path.name)
    assert invalid.value.code == "asr_unsupported_format"
    assert invalid.value.metadata["cost_status"] == "not_billed"
    path = path.with_suffix(".wav")
    monkeypatch.setattr(local_asr, "_windows", lambda frames: [(0, [0] * 320, False)])
    provider._model.text = " "
    with pytest.raises(AsrProviderError) as empty:
        provider.transcribe(path, path.name)
    assert empty.value.code == "asr_empty_result"
    provider._model.text = None
    with pytest.raises(AsrProviderError) as failure:
        provider.transcribe(path, path.name)
    assert failure.value.code == "local_asr_failed"
    assert "sensitive" not in str(failure.value)
    provider._model.text = "测试"
    assert provider.transcribe(path, path.name).segments == (AsrSegment("未知", "测试"),)


def test_bad_upload_can_retry_with_same_recognizer(tmp_path, client, provider):
    pytest.importorskip("av")
    pytest.importorskip("numpy")
    from tests.test_fun_asr import wav_bytes

    path = tmp_path / "sensitive.wav"
    path.write_bytes(b"malformed")
    with pytest.raises(AsrProviderError) as error:
        provider.transcribe(path, path.name)
    assert error.value.code == "asr_invalid_audio"
    assert "sensitive" not in str(error.value)
    client.app.state.asr_provider = provider
    sid = client.post("/api/sessions", json={"patient_name": "合成样例"}).json()["id"]
    url = "/api/sessions/" + sid
    audio = wav_bytes(channels=2, framerate=44100, seconds=1)
    client.post(url + "/audio", files={"file": ("speech.wav", audio, "audio/wav")}).raise_for_status()
    transcript = client.post(url + "/transcript").raise_for_status().json()["transcript"]
    assert transcript["provider"] == provider.name and not transcript["is_mock"]
    segment, = transcript["segments"]
    assert (segment["text"], segment["speaker"]) == ("助手测试", "未知")
    assert (segment["start_ms"], segment["end_ms"]) == (0, 1000)


@pytest.mark.parametrize("suffix,container,codec", [
    ("mp3", "mp3", "libmp3lame"), ("ogg", "ogg", "libopus"), ("webm", "webm", "libopus"),
    ("m4a", "ipod", "aac"), ("flac", "flac", "flac"),
])
def test_compressed_uploads_are_decoded_locally(tmp_path, provider, suffix, container, codec):
    av = pytest.importorskip("av")
    np = pytest.importorskip("numpy")
    path = tmp_path / f"fixture.{suffix}"
    with av.open(str(path), "w", format=container) as output:
        stream = output.add_stream(codec, rate=48000)
        stream.layout = "stereo"
        frame = av.AudioFrame.from_ndarray(np.full((1, 96000), 1800, dtype=np.int16),
                                           layout="stereo", format="s16")
        frame.sample_rate = 48000
        output.mux(stream.encode(frame))
        output.mux(stream.encode(None))
    result = provider.transcribe(path, path.name)
    assert result.metadata["format"] == suffix
    assert result.metadata["cost_status"] == "not_billed" and result.metadata["duration"] == 1
    assert result.segments[0].text == "助手测试"


def test_windows_split_pauses_bound_memory_and_omit_unreliable_times():
    np = pytest.importorskip("numpy")
    frame = local_asr.FRAME

    def frames():
        for i in range(1250):
            samples = np.full(frame, 0.0 if 50 <= i < 100 else 0.5, dtype="float32")
            yield SimpleNamespace(time=None if i == 200 else i / 50, to_ndarray=lambda: samples)

    windows = list(local_asr._windows(frames()))
    assert [(start // frame, len(samples) // frame, timed)
            for start, samples, timed in windows] == [(0, 75, True), (75, 1000, False), (1075, 175, False)]

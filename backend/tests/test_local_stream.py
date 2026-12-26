import sys
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.providers import local_stream
from app.providers.base import AsrSegment
from app.providers.fun_asr import AsrProviderError
from app.providers.local_stream import stream_local_audio


@pytest.fixture
def config(tmp_path):
    return SimpleNamespace(local_stream_asr_dir=tmp_path, fun_asr_timeout_seconds=30)


@pytest.fixture
def audio(monkeypatch):
    np = pytest.importorskip("numpy")
    stream = Mock()
    recognizer = Mock()
    # One endpoint, a partial, then the final flushed result.
    recognizer.is_ready.side_effect = [True, False, True, False, False]
    recognizer.is_endpoint.side_effect = [True, False]
    recognizer.get_result.side_effect = ["第一句", "最后一句"]
    monkeypatch.setattr(local_stream, "_open_stream", lambda directory: (recognizer, stream, np))
    return stream


def test_stop_before_model_load_or_wrong_rate_does_not_record(config):
    stop, capture = Event(), Mock()
    stop.set()
    stream_local_audio(config, Mock(), 16000, stop, capture)
    with pytest.raises(AsrProviderError, match="16 kHz"):
        stream_local_audio(config, Mock(), 44100, Event(), capture)
    capture.assert_not_called()


@pytest.mark.parametrize("missing", ["files", "sherpa_onnx"])
def test_model_missing_never_opens_device_or_connects_elsewhere(config, monkeypatch, missing):
    if missing != "files":
        for filename in ("tokens.txt", "model.int8.onnx"):
            (config.local_stream_asr_dir / filename).write_bytes(b"test")
        monkeypatch.setitem(sys.modules, missing, None)
    capture = Mock()
    with pytest.raises(AsrProviderError) as failure:
        stream_local_audio(config, Mock(), 16000, Event(), capture)
    assert failure.value.code == "local_stream_unavailable"
    capture.assert_not_called()


@pytest.mark.parametrize("console,user_stop", [(True, True), (False, True), (True, False)])
def test_stream_drains_last_sentence_and_only_console_stop_completes(config, audio, console, user_stop):
    sink = Mock()

    def capture(stop, write, limit):
        assert not limit()
        write(b"\x00\x40" * 3200)
        if user_stop:
            stop.set()
        return 3200, 16384

    stream_local_audio(config, sink, 16000, Event(), capture, console=console)
    assert [c.args for c in sink.append.call_args_list] == [
        (0, AsrSegment("未知", "第一句")), (1, AsrSegment("未知", "最后一句")),
    ]
    assert sink.complete.call_count == int(console and user_stop)
    assert [len(c.args[1]) for c in audio.accept_waveform.call_args_list] == [1600, 1600, 8000]
    assert audio.accept_waveform.call_args_list[0].args[1][0] == 0.5
    audio.input_finished.assert_called_once()


@pytest.mark.parametrize("reason,code", [
    ("empty", "local_stream_short"), ("silent", "local_stream_silent"),
    ("odd", "local_stream_pcm"), ("device", "local_capture_failed"),
])
def test_bad_inputs_never_complete_or_leak_details(config, monkeypatch, reason, code):
    monkeypatch.setattr(local_stream, "_open_stream", lambda _: (None, None, None))
    sink = Mock()

    def capture(stop, write, limit):
        if reason == "odd":
            write(b"\x00")
        if reason == "device":
            raise OSError("sensitive")
        return (0, 0) if reason == "empty" else (16000, 0)

    with pytest.raises(AsrProviderError) as failure:
        stream_local_audio(config, sink, 16000, Event(), capture)
    assert failure.value.code == code
    assert "sensitive" not in str(failure.value)
    sink.complete.assert_not_called()


def test_capture_timeout_signals_device_stop_without_finalizing(config, monkeypatch):
    monkeypatch.setattr(local_stream, "_open_stream", lambda _: (None, None, None))
    monkeypatch.setattr(local_stream, "FINISH_WAIT", 0.01)
    config.fun_asr_timeout_seconds = 0.01
    sink, stopped = Mock(), Event()

    def capture(stop, write, limit):
        stop.wait(1)
        return 0, 0

    with pytest.raises(AsrProviderError) as failure:
        stream_local_audio(config, sink, 16000, stopped, capture)
    assert failure.value.code == "local_stream_timeout"
    assert stopped.is_set()
    sink.complete.assert_not_called()


def test_store_conflict_stops_an_active_capture(config, audio):
    sink, stopped = Mock(), Event()
    sink.append.side_effect = AsrProviderError("revision_conflict", "请核对版本。")

    def capture(stop, write, limit):
        write(b"\x00\x40" * 1600)
        stop.wait(1)
        return 1600, 16384

    with pytest.raises(AsrProviderError) as failure:
        stream_local_audio(config, sink, 16000, stopped, capture)
    assert failure.value.code == "revision_conflict"
    assert stopped.is_set()
    sink.complete.assert_not_called()

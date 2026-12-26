"""Local 16 kHz PCM recognizer for the desktop and ESP32 capture callbacks."""
from __future__ import annotations

from concurrent.futures import Future
from queue import Empty, Full, Queue
from threading import Event, Thread
from time import monotonic

from app.config import Settings
from app.providers.base import AsrSegment
from app.providers.fun_asr import AsrProviderError
from app.providers.local_asr import RATE

BLOCK_BYTES = RATE // 10 * 2
FINISH_WAIT = 15


def _open_stream(directory):
    if not all((directory / file).is_file() for file in ("model.int8.onnx", "tokens.txt")):
        raise AsrProviderError("local_stream_unavailable", "本地实时语音模型或词表缺失，请检查配置。")
    try:
        import numpy as np
        import sherpa_onnx

        recognizer = sherpa_onnx.OnlineRecognizer.from_zipformer2_ctc(
            model=str(directory / "model.int8.onnx"), tokens=str(directory / "tokens.txt"),
            sample_rate=RATE, num_threads=2, provider="cpu", enable_endpoint_detection=True,
            rule1_min_trailing_silence=1.6, rule2_min_trailing_silence=0.76,
            rule3_min_utterance_length=20.0,
        )
        stream = recognizer.create_stream()
        stream.set_option("keep_encoder_states", "1")
        return recognizer, stream, np
    except Exception:
        raise AsrProviderError("local_stream_unavailable", "请检查本地流式模型和语音识别依赖。") from None


def stream_local_audio(settings: Settings, sink, rate: int, stop: Event, capture, *, console=True) -> None:
    if stop.is_set():
        return
    if rate != RATE:
        raise AsrProviderError("local_stream_rate", "本地实时识别需要 16 kHz 单声道 16 位 PCM。")
    timeout = settings.fun_asr_timeout_seconds
    if not 0 < timeout <= 3600:
        raise AsrProviderError("local_stream_timeout", "录音时限必须大于 0 秒且不超过一小时。")
    recognizer, stream, np = _open_stream(settings.local_stream_asr_dir)
    if stop.is_set():
        return

    # Keep reading the serial port or microphone during inference and sink writes.
    blocks: Queue[bytes] = Queue(maxsize=64)
    result = Future()
    deadline = monotonic() + timeout

    def write(data):
        if len(data) % 2:
            raise AsrProviderError("local_stream_pcm", "收到不完整的 PCM 音频帧，已停止录音。")
        for offset in range(0, len(data), BLOCK_BYTES):
            try:
                blocks.put(bytes(data[offset:offset + BLOCK_BYTES]), timeout=2)
            except Full:
                raise AsrProviderError("local_stream_busy", "本地识别积压，已停止录音，请核对已保存句子。") from None

    def record():
        try:
            result.set_result(capture(stop, write, lambda: monotonic() >= deadline))
        except Exception as exc:
            result.set_exception(exc)

    seq = 0

    def emit():
        nonlocal seq
        text = recognizer.get_result(stream).strip()
        if text:
            sink.append(seq, AsrSegment("未知", text))
            seq += 1

    def feed(block):
        try:
            if block is None:
                stream.accept_waveform(rate, np.zeros(rate // 2, dtype=np.float32))
                stream.input_finished()
            else:
                samples = np.frombuffer(block, dtype="<i2").astype(np.float32) / 32768
                stream.accept_waveform(rate, samples)
            while recognizer.is_ready(stream):
                recognizer.decode_stream(stream)
                if recognizer.is_endpoint(stream):
                    emit()
                    recognizer.reset(stream)
            if block is None:
                emit()
        except AsrProviderError:
            raise
        except Exception:
            raise AsrProviderError("local_stream_failed", "本地实时识别中断，请核对已保存句子。") from None

    if console:
        print(f"本地实时识别已就绪，本次最多录制 {timeout:g} 秒。", flush=True)
    reader = Thread(target=record, name="local-asr-capture", daemon=True)
    reader.start()
    finish_by = deadline + FINISH_WAIT
    try:
        while not result.done() or not blocks.empty():
            if stop.is_set():
                finish_by = min(finish_by, monotonic() + FINISH_WAIT)
            if monotonic() >= finish_by:
                raise AsrProviderError("local_stream_timeout", "本地录音收尾超时，请核对已保存句子。")
            try:
                block = blocks.get(timeout=0.1)
            except Empty:
                continue
            feed(block)
        frames, peak = result.result()
    except AsrProviderError:
        raise
    except Exception:
        raise AsrProviderError("local_capture_failed", "本地采集设备连接中断，请检查设备。") from None
    finally:
        if not result.done():
            stop.set()
            reader.join(timeout=2)
    if frames < rate // 5:
        if stop.is_set() and not console:
            return
        raise AsrProviderError("local_stream_short", "录音时间过短，请重新录制。")
    if not peak:
        raise AsrProviderError("local_stream_silent", "录音全为静音，请检查麦克风或设备连接。")
    feed(None)
    if console:
        if stop.is_set():
            sink.complete()
        else:
            print("已到单次录音时限。可以继续录音或在网页结束转写。", flush=True)

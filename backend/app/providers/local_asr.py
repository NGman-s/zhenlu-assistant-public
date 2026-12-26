"""CPU transcription of local uploads. No cloud client or model download."""
from __future__ import annotations

from itertools import chain
from pathlib import Path
from threading import Lock
from time import monotonic

from app.providers.base import AsrResult, AsrSegment
from app.providers.fun_asr import AsrProviderError

RATE = 16_000
FRAME = RATE // 50  # 20 ms
QUIET_POWER = 10 ** (-48 / 10)
MIN_PAUSE = 38  # 760 ms
MAX_FRAMES = 20 * RATE // FRAME
DEMUXERS = {".wav": "wav", ".flac": "flac", ".mp3": "mp3", ".ogg": "ogg",
            ".m4a": "mov", ".webm": "matroska"}


def _local_metrics() -> dict:
    return {"model": "zipformer-ctc-zh-int8", "inference_mode": "local",
            "cost_status": "not_billed", "estimated_cost_cny": 0}


def _frames(path: Path, demuxer: str):
    import av

    # Use a file handle and an explicit demuxer. Do not follow external media URLs.
    with path.open("rb") as source, av.open(
        source, mode="r", format=demuxer, options={"protocol_whitelist": "pipe"}
    ) as container:
        if not container.streams.audio:
            raise AsrProviderError("asr_invalid_audio", "文件中没有可识别的音轨。")
        convert = av.AudioResampler(format="flt", layout="mono", rate=RATE, frame_size=FRAME)
        for frame in chain(container.decode(audio=0), [None]):  # flush the resampler once
            yield from convert.resample(frame)


def _windows(frames):
    """Bound PCM storage to 20 seconds and split pauses near their midpoint."""
    import numpy as np

    blocks = []
    pause = start = 0
    timed = True
    for frame in frames:
        samples = frame.to_ndarray().reshape(-1)
        if np.dot(samples, samples) < QUIET_POWER * len(samples):
            pause += 1
        else:
            if pause >= MIN_PAUSE:
                cut = len(blocks) - (pause + 1) // 2
                if cut >= 25:  # avoid a leading clip shorter than half a second
                    yield start, np.concatenate(blocks[:cut]), timed
                    start += cut * FRAME
                    blocks = blocks[cut:]
            pause = 0
        # Missing or discontinuous timestamps cannot reliably drive audio replay.
        if frame.time is None or abs(frame.time * RATE - start - len(blocks) * FRAME) > FRAME:
            timed = False
        blocks.append(samples)
        if len(blocks) >= MAX_FRAMES:
            yield start, np.concatenate(blocks), timed
            start += len(blocks) * FRAME
            blocks = []
            pause = 0
    if blocks:
        yield start, np.concatenate(blocks), timed


def _load_model(directory: Path):
    try:
        import av  # noqa: F401  Ensure decoding works before declaring the service ready.
        import numpy  # noqa: F401
        import sherpa_onnx
    except (ImportError, OSError):
        raise ValueError("请安装 requirements-local.txt 中的本地语音依赖。") from None
    try:
        return sherpa_onnx.OfflineRecognizer.from_zipformer_ctc(
            model=str(directory / "model.int8.onnx"), tokens=str(directory / "tokens.txt"),
            sample_rate=RATE, num_threads=2, provider="cpu",
        )
    except Exception:
        raise ValueError("本地中文语音模型加载失败，请核对模型和词表。") from None


class LocalAsrProvider:
    name = "local:sherpa-onnx-zipformer-ctc-zh"
    is_mock = False

    def __init__(self, directory: Path, *, timeout: float = 300):
        if not all((directory / file).is_file() for file in ("model.int8.onnx", "tokens.txt")):
            raise ValueError("本地语音模型目录缺少 model.int8.onnx 或 tokens.txt。")
        self._model = _load_model(directory)
        self._lock = Lock()
        self._timeout = timeout

    def transcribe(self, audio_path: Path, original_filename: str) -> AsrResult:
        try:
            return self._transcribe(audio_path, original_filename)
        except AsrProviderError as exc:
            exc.metadata.update(_local_metrics())
            raise

    def _transcribe(self, audio_path: Path, original_filename: str) -> AsrResult:
        suffix = audio_path.suffix.lower() or Path(original_filename).suffix.lower()
        if suffix not in DEMUXERS:
            raise AsrProviderError("asr_unsupported_format", "本地识别不支持此音频格式。")
        deadline = monotonic() + self._timeout
        if not self._lock.acquire(timeout=self._timeout):
            raise AsrProviderError("local_asr_busy", "本地语音识别繁忙，请稍后重试。")
        try:
            segments = []
            samples = 0
            for start, pcm, timed in _windows(_frames(audio_path, DEMUXERS[suffix])):
                samples += len(pcm)
                if monotonic() >= deadline:
                    raise AsrProviderError("local_asr_timeout", "本地转写超时，请缩短录音后重试。")
                try:
                    stream = self._model.create_stream()
                    stream.accept_waveform(RATE, pcm)
                    self._model.decode_stream(stream)
                    text = stream.result.text.strip()
                except Exception:
                    raise AsrProviderError("local_asr_failed", "本地语音模型识别失败，请检查模型。") from None
                if text:
                    start_ms = round(start * 1000 / RATE) if timed else None
                    end_ms = round((start + len(pcm)) * 1000 / RATE) if timed else None
                    segments.append(AsrSegment("未知", text, start_ms, end_ms))
        except AsrProviderError:
            raise
        except (OSError, ValueError, EOFError, RuntimeError, OverflowError):
            raise AsrProviderError("asr_invalid_audio", "无法解析录音，请检查文件或转为 PCM WAV。") from None
        finally:
            self._lock.release()
        if not segments:
            raise AsrProviderError("asr_empty_result", "未识别出语音，请检查录音内容和音量。")
        return AsrResult(
            segments=tuple(segments), provider=self.name, is_mock=False, language="zh-CN",
            notice="本地中文转写未区分说话人。时间对应录音分段，药名、数值和过敏史请回听核对。",
            metadata={**_local_metrics(), "format": suffix[1:], "duration": round(samples / RATE),
                      "sample_rate": RATE, "sentence_count": len(segments)},
        )

"""Offline CPU probe for two synthetic consultations. See backend/LOCAL_ASR.md."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from statistics import median
import sys
from time import perf_counter
import unicodedata
import wave

sys.path.insert(0, str(Path(__file__).resolve().parent))
from eval_report import _normalize, edit_distance

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "backend" / "tests" / "fixtures"
RATE = 16000


def load_recognizer(sherpa, directory, mode):
    options = dict(tokens=str(directory / "tokens.txt"), model=str(directory / "model.int8.onnx"),
                   sample_rate=RATE, num_threads=2, provider="cpu")
    if mode == "offline":
        return sherpa.OfflineRecognizer.from_zipformer_ctc(**options)
    return sherpa.OnlineRecognizer.from_zipformer2_ctc(
        **options, enable_endpoint_detection=True, rule1_min_trailing_silence=1.6,
        rule2_min_trailing_silence=0.76, rule3_min_utterance_length=20.0,
    )


def read_audio(path):
    import numpy as np

    with wave.open(str(path), "rb") as wav:
        if (wav.getframerate(), wav.getnchannels(), wav.getsampwidth()) != (RATE, 1, 2):
            raise ValueError("测试音频应为 16 kHz 单声道 16 位 PCM。")
        return np.frombuffer(wav.readframes(wav.getnframes()), dtype="<i2").astype(np.float32) / 32768


def intervals(audio):
    """Split at the midpoint of >=760 ms below -48 dBFS, using 20 ms frames."""
    import numpy as np

    frame = RATE // 50
    frames = audio[:len(audio) // frame * frame].reshape(-1, frame)
    quiet = np.mean(frames ** 2, axis=1) < 10 ** (-48 / 10)
    edges = np.flatnonzero(np.diff(np.r_[False, quiet, False])).reshape(-1, 2)
    cuts = [int(a + b) * frame // 2 for a, b in edges if b - a >= 38]
    start = 0
    for stop in [*cuts, len(audio)]:
        if stop - start < RATE // 2 and stop != len(audio):
            continue
        while start < stop:
            end = min(start + 20 * RATE, stop)
            yield start, end
            start = end


def offline(recognizer, audio):
    parts = []
    for start, end in intervals(audio):
        stream = recognizer.create_stream()
        stream.accept_waveform(RATE, audio[start:end])
        recognizer.decode_stream(stream)
        if text := stream.result.text.strip():
            parts.append((start, end, text))
    return parts, {}


def streaming(recognizer, audio):
    import numpy as np

    stream = recognizer.create_stream()
    stream.set_option("keep_encoder_states", "1")
    parts, timing = [], {}
    start, chunk = 0, RATE // 10
    for pos in range(0, len(audio) + chunk, chunk):
        end = min(len(audio), pos + chunk)
        if pos < len(audio):
            stream.accept_waveform(RATE, audio[pos:end])
        else:
            stream.accept_waveform(RATE, np.zeros(RATE // 2, dtype=np.float32))
            stream.input_finished()
        while recognizer.is_ready(stream):
            recognizer.decode_stream(stream)
            text = recognizer.get_result(stream)
            if text:
                timing.setdefault("first_partial_audio_s", end / RATE)
            if recognizer.is_endpoint(stream):
                if text:
                    parts.append((start, end, text))
                start = end
                recognizer.reset(stream)
    if text := recognizer.get_result(stream):
        parts.append((start, len(audio), text))
    if parts:
        timing["first_final_audio_s"] = parts[0][1] / RATE
    return parts, timing


def score(reference, text, drop_punctuation):
    def clean(value):
        value = _normalize(value)
        if drop_punctuation:
            return "".join(c for c in value if not unicodedata.category(c).startswith("P"))
        return value

    ref = clean(reference)
    return {"edits": edit_distance(ref, clean(text)), "chars": len(ref)}


def probe(sherpa, mode, directory, repeat):
    started = perf_counter()
    recognizer = load_recognizer(sherpa, directory, mode)
    summary = {"load_s": round(perf_counter() - started, 3)}
    decode = offline if mode == "offline" else streaming
    rows = []
    for case in ("case-01", "case-02"):
        audio = read_audio(FIXTURES / f"mock-consultation-{case}.wav")
        durations = []
        for _ in range(repeat):
            started = perf_counter()
            parts, timing = decode(recognizer, audio)
            durations.append(perf_counter() - started)
        # Only scoring sees the fixture labels. Neither speaker nor boundaries are provided to ASR.
        label = json.loads((FIXTURES / f"{case}.json").read_text(encoding="utf-8"))
        reference = "".join(turn["text"] for turn in label["dialogue"])
        text = "".join(t for _, _, t in parts)
        segments = [{"seq": i, "speaker": "未知", "text": t,
                     "start_ms": round(a * 1000 / RATE), "end_ms": round(b * 1000 / RATE)}
                    for i, (a, b, t) in enumerate(parts)]
        rows.append({"case": case, "seconds": len(audio) / RATE, "median_s": median(durations),
                     "as_written": score(reference, text, False), "no_punct": score(reference, text, True),
                     "segments": segments, **timing})
    duration = sum(r["seconds"] for r in rows)
    elapsed = sum(r["median_s"] for r in rows)
    summary.update(audio_s=round(duration, 3), inference_s=round(elapsed, 3), rtf=round(elapsed / duration, 5))
    for kind in ("as_written", "no_punct"):
        rate = sum(r[kind]["edits"] for r in rows) / sum(r[kind]["chars"] for r in rows)
        summary["cer_" + kind] = round(rate, 6)
    print(mode, json.dumps(summary), flush=True)
    for row in rows:
        print(json.dumps({k: v for k, v in row.items() if k != "segments"}), flush=True)
    return {"summary": summary, "rows": rows}


def main():
    parser = argparse.ArgumentParser(description="仅使用两段虚构问诊 WAV 评测本地中文 ASR")
    parser.add_argument("--models", type=Path, default=ROOT / ".tmp" / "local-model-qa" / "asr")
    parser.add_argument("--mode", choices=("offline", "streaming", "both"), default="both")
    parser.add_argument("--repeat", type=int, default=3)
    parser.add_argument("--json", type=Path, help="在新文件中保存指标和带分段时间的合成转写")
    args = parser.parse_args()
    if args.repeat < 1:
        parser.error("--repeat 必须为正数。")
    if args.json and args.json.exists():
        parser.error("输出文件已存在，请使用新路径。")
    modes = ("offline", "streaming") if args.mode == "both" else (args.mode,)
    for mode in modes:
        for name in ("model.int8.onnx", "tokens.txt"):
            if not (args.models / mode / name).is_file():
                parser.error(f"缺少 {mode}/{name}，请按 backend/LOCAL_ASR.md 准备模型。")
    try:
        import numpy
        import sherpa_onnx
    except ImportError:
        parser.error("请按 backend/LOCAL_ASR.md 在独立环境安装 sherpa-onnx 和 numpy。")
    results = {m: probe(sherpa_onnx, m, args.models / m, args.repeat) for m in modes}
    if args.json:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        with args.json.open("x", encoding="utf-8") as target:
            json.dump({"synthetic": True, "sherpa_onnx": sherpa_onnx.__version__, "numpy": numpy.__version__,
                       "repeat": args.repeat, "timing_basis": "audio_window", "results": results},
                      target, indent=2, ensure_ascii=False)


if __name__ == "__main__":
    main()

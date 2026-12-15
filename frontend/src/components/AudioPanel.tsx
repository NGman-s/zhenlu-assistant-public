import {
  useEffect,
  useRef,
  useState,
} from "react";
import type { BusyAction, SessionDetail, TranscriptSegment } from "../types";
import { AudioFilePicker } from "./AudioFilePicker";

interface AudioPanelProps {
  workspace: SessionDetail;
  busy: BusyAction;
  onUpload: (file: File) => void;
}

function AudioGlyph() {
  return (
    <svg className="audio-glyph" viewBox="0 0 44 44" aria-hidden="true">
      <rect x="3" y="3" width="38" height="38" rx="12" />
      <path d="M14 27V17M20 30V14M26 26V18M32 24V20" />
    </svg>
  );
}

export function AudioPanel({ workspace, busy, onUpload }: AudioPanelProps) {
  const [selectedFile, setSelectedFile] = useState<File | null>(null);
  const [localError, setLocalError] = useState<string | null>(null);
  const player = useRef<HTMLAudioElement>(null);
  const [rangeLabel, setRangeLabel] = useState("整段音频");
  const range = useRef<{ start: number; end: number } | null>(null);
  const audio = workspace.audio;
  useEffect(() => {
    let frame = 0;
    const element = player.current;
    function stopAtEnd() {
      if (!element) return;
      if (range.current && element.currentTime >= range.current.end) {
        element.pause();
        element.currentTime = range.current.end;
      }
      if (!element.paused) frame = requestAnimationFrame(stopAtEnd);
    }
    const playing = () => {
      cancelAnimationFrame(frame);
      stopAtEnd();
    };
    const seek = () => {
      if (
        element &&
        range.current &&
        (element.currentTime < range.current.start ||
          element.currentTime > range.current.end + 0.1)
      ) {
        range.current = null;
        setRangeLabel("整段音频");
      }
    };
    const pauseForAuth = () => element?.pause();
    async function sourcePlay(event: Event) {
      const detail = (
        event as CustomEvent<{ sessionId: string; source: TranscriptSegment }>
      ).detail;
      if (
        detail.sessionId !== workspace.id ||
        !element ||
        !workspace.transcript?.has_reliable_timestamps
      )
        return;
      const { start_ms: start, end_ms: end } = detail.source;
      if (
        start == null ||
        end == null ||
        !Number.isFinite(start) ||
        !Number.isFinite(end) ||
        start < 0 ||
        end <= start
      )
        return;
      if (element.readyState < 1) {
        setLocalError("音频正在加载，请稍后再试。");
        return;
      }
      if (end / 1000 > element.duration + 0.1) {
        setLocalError("来源区间超出录音长度，请核对原文。");
        return;
      }
      range.current = { start: start / 1000, end: end / 1000 };
      setRangeLabel(
        `${(start / 1000).toFixed(1)}–${(end / 1000).toFixed(1)} 秒 · 到点暂停`,
      );
      element.currentTime = start / 1000;
      try {
        await element.play();
        setLocalError(null);
      } catch {
        setLocalError("无法播放录音，请检查音频或点击播放器重试。");
      }
    }
    window.addEventListener("zhenlu:play-source", sourcePlay);
    window.addEventListener("zhenlu:unauthorized", pauseForAuth);
    element?.addEventListener("play", playing);
    element?.addEventListener("seeking", seek);
    return () => {
      cancelAnimationFrame(frame);
      element?.pause();
      range.current = null;
      window.removeEventListener("zhenlu:play-source", sourcePlay);
      window.removeEventListener("zhenlu:unauthorized", pauseForAuth);
      element?.removeEventListener("play", playing);
      element?.removeEventListener("seeking", seek);
    };
  }, [
    workspace.id,
    workspace.audio?.url,
    workspace.transcript?.has_reliable_timestamps,
  ]);
  if (audio) {
    return (
      <section className="card audio-card audio-card-ready">
        <div className="audio-summary">
          <AudioGlyph />
          <div className="audio-file-block">
            <div className="audio-file-topline">
              <h2>问诊音频</h2>
            </div>
            <p className="audio-filename" title={audio.filename}>
              {audio.filename}
            </p>
          </div>
        </div>
        <div className="audio-player-wrap">
          <audio
            id="consultation-audio"
            ref={player}
            onError={() => setLocalError("音频无法加载，请检查连接后重试。")}
            controls
            preload="metadata"
            src={audio.url}
            className="audio-player"
          >
            您的浏览器不支持音频播放。
          </audio>
          <div className="audio-range-controls">
            <span>{rangeLabel}</span>
            <button
              type="button"
              className="text-btn"
              onClick={() => {
                range.current = null;
                setRangeLabel("整段音频");
                if (player.current) {
                  player.current.currentTime = 0;
                  void player.current
                    .play()
                    .catch(() => setLocalError("无法播放音频"));
                }
              }}
            >
              整段播放
            </button>
            <label>
              速度
              <select
                aria-label="播放速度"
                defaultValue="1"
                onChange={(e) => {
                  if (player.current)
                    player.current.playbackRate = Number(e.target.value);
                }}
              >
                {[0.75, 1, 1.25, 1.5, 2].map((rate) => (
                  <option key={rate} value={rate}>
                    {rate}×
                  </option>
                ))}
              </select>
            </label>
          </div>
          {localError && (
            <p className="field-error" role="alert">
              {localError}
              <button
                className="text-btn"
                onClick={() => {
                  player.current?.load();
                  setLocalError(null);
                }}
              >
                重新加载
              </button>
            </p>
          )}
        </div>
      </section>
    );
  }

  return (
    <section className="card audio-card">
      <header className="card-header">
        <div>
          <h2>上传音频</h2>
        </div>
      </header>

      <AudioFilePicker file={selectedFile} onChange={setSelectedFile} onUpload={onUpload} disabled={busy !== null} />
    </section>
  );
}

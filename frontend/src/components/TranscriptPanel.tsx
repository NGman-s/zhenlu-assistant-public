import { useEffect, useRef, useState } from "react";
import type { BusyAction, SessionDetail } from "../types";
import { guidanceAnchor, validGuidance } from "../guidance";
import { SpeakerChip } from "./SpeakerChip";
import { formatTimestamp } from "../utils";
import { visibleAdvice, type LiveSnapshot } from "../consultation";
import { Icon } from "./Icon";

function markedText(text: string, query: string) {
  if (!query) return text;
  const parts = [];
  const source = text.toLocaleLowerCase(), needle = query.toLocaleLowerCase();
  let start = 0, match = source.indexOf(needle);
  while (match !== -1) {
    parts.push(text.slice(start, match), <mark key={match}>{text.slice(match, match + query.length)}</mark>);
    start = match + query.length;
    match = source.indexOf(needle, start);
  }
  parts.push(text.slice(start));
  return parts;
}

interface TranscriptPanelProps {
  live: LiveSnapshot | null;
  workspace: SessionDetail;
  busy: BusyAction;
  highlightIds: string[];
  focusToken: number;
  onTranscribe: () => void;
  onManualSave: (text: string) => Promise<boolean>;
  onDirtyChange: (dirty: boolean) => void;
}

function EmptyWaveform() {
  return (
    <div className="empty-wave" aria-hidden="true">
      <span />
      <span />
      <span />
      <span />
      <span />
      <span />
      <span />
    </div>
  );
}

export function TranscriptPanel({
  workspace,
  busy,
  highlightIds,
  focusToken,
  onTranscribe,
  onManualSave,
  onDirtyChange,
  live,
}: TranscriptPanelProps) {
  const transcript = workspace.transcript;
  const dialogue = workspace.dialogue?.transcript_id === transcript?.id ? workspace.dialogue : null;
  const liveRoles = live?.transcript?.id === transcript?.id && !workspace.confirmed_version
    ? live?.speaker_roles : undefined;
  const turns = new Map((dialogue?.turns ?? liveRoles ?? []).map((turn) => [turn.segment_id, turn]));
  const hintToneBySentence = new Map<string, "follow_up" | "verify">();
  const segments = transcript?.segments ?? [];
  const advice = visibleAdvice(live, workspace);
  for (const suggestion of advice?.run.suggestions ?? []) {
    const anchor = guidanceAnchor({ source_ids: suggestion.sources.map(source => source.id) }, segments);
    if (anchor && hintToneBySentence.get(anchor) !== "verify") {
      hintToneBySentence.set(anchor, suggestion.category === "follow_up" ? "follow_up" : "verify");
    }
  }
  const rawGuidance = workspace.realtime?.guidance;
  const guidance = validGuidance(rawGuidance) ? rawGuidance : null;
  for (const item of guidance?.items ?? []) {
    if (item.status !== "open" && item.status !== "asked") continue;
    const anchor = guidanceAnchor(item, segments);
    if (anchor && hintToneBySentence.get(anchor) !== "verify") hintToneBySentence.set(anchor, item.kind);
  }
  const [follow, setFollow] = useState(true);
  const [search, setSearch] = useState("");
  const [matchIndex, setMatchIndex] = useState(0);
  const query = search.trim();
  const matches = query ? segments.filter(segment => segment.text.toLocaleLowerCase().includes(query.toLocaleLowerCase())) : [];
  const activeMatch = matches.length ? matches[matchIndex % matches.length].id : null;
  function moveMatch(direction: number) {
    if (matches.length) setMatchIndex(index => (index + direction + matches.length) % matches.length);
  }
  const [manualOpen, setManualOpen] = useState(false);
  const [manualText, setManualText] = useState("");
  const lineCount = manualText
    .split(/\r?\n/)
    .filter((line) => line.trim()).length;
  const listRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (focusToken === 0) return;
    setSearch("");
    setFollow(false);
    const container = listRef.current;
    if (!container) return;
    const target = container.querySelector<HTMLElement>(
      '[data-highlighted="true"]',
    );
    if (!target) return;
    const containerRect = container.getBoundingClientRect();
    const targetRect = target.getBoundingClientRect();
    const nextScrollTop =
      container.scrollTop + targetRect.top - containerRect.top - 12;
    container.scrollTo({ top: Math.max(0, nextScrollTop), behavior: "smooth" });
  }, [focusToken]);

  useEffect(() => {
    const container = listRef.current;
    const target = container?.querySelector<HTMLElement>('[data-search-active="true"]');
    if (container && target) container.scrollTop += target.getBoundingClientRect().top - container.getBoundingClientRect().top - 12;
  }, [activeMatch, query]);

  useEffect(() => {
    const el = listRef.current;
    if (
      (workspace.realtime || transcript?.state === "streaming") &&
      follow &&
      el
    )
      el.scrollTop = el.scrollHeight;
  }, [workspace.realtime?.transcript_revision, transcript?.revision, follow]);
  const highlightSet = new Set(highlightIds);

  return (
    <section className="card transcript-card">
      <header className="card-header">
        <div>
          <div className="heading-row">
            <h2>{workspace.realtime || transcript?.provider === "live-input" || transcript?.state === "streaming" ? "实时转写" : "问诊转写"}</h2>
            {transcript?.provider === "manual" ? (
              <span className="badge badge-outline">手动录入</span>
            ) : transcript?.is_mock ? (
              <span className="badge badge-history">历史模拟转写</span>
            ) : transcript ? (
              <span className="badge badge-outline">语音识别</span>
            ) : null}
          </div>
        </div>
        {(workspace.realtime || transcript?.state === "streaming") && (
          <label className="follow-transcript">
            <input
              type="checkbox"
              checked={follow}
              onChange={(e) => setFollow(e.target.checked)}
            />
            跟随最新
          </label>
        )}
        {transcript ? (
          <span className="revision-chip">{transcript.segments.length} 句</span>
        ) : null}
      </header>
      {segments.length > 0 && <div className="transcript-tools">
        <div className="transcript-search"><Icon name="search" />
          <input aria-label="查找问诊原文" placeholder="查找症状、用药或关键词" maxLength={100} value={search} onChange={event => { setSearch(event.target.value); setMatchIndex(0); setFollow(false); }} onKeyDown={event => { if (event.key === "Enter" && !event.nativeEvent.isComposing) { event.preventDefault(); moveMatch(event.shiftKey ? -1 : 1); } if (event.key === "Escape") setSearch(""); }} />
          {search && <button type="button" aria-label="清除原文查找" onClick={() => setSearch("")}><Icon name="close" /></button>}
        </div>
        {query ? <div className="search-navigation"><span role="status">{matches.length ? `${matchIndex % matches.length + 1} / ${matches.length} 句` : "未找到"}</span><button type="button" disabled={!matches.length} aria-label="上一处匹配" onClick={() => moveMatch(-1)}><Icon name="up" /></button><button type="button" disabled={!matches.length} aria-label="下一处匹配" onClick={() => moveMatch(1)}><Icon name="down" /></button></div> : <span className="transcript-tool-note">保留完整对话</span>}
      </div>}
      {dialogue && dialogue.turns.every((turn) => turn.role === "未知") && (
        <p className="transcript-notice">本次整理未能确定说话角色，请结合原文和录音核对。</p>
      )}
      {transcript?.state === "interrupted" && workspace.audio && (
        <button
          className="btn btn-secondary"
          disabled={!!busy}
          onClick={onTranscribe}
        >
          重试中断的转写
        </button>
      )}
      {(!transcript && workspace.realtime) || (transcript?.state === "streaming" && !transcript.segments.length) ? (
        <div className="empty-panel">
          <EmptyWaveform />
          <h3>等待实时转写</h3>
          <p>采集端识别完成后，对话会在这里逐句显示。</p>
        </div>
      ) : !transcript ? (
        <div className="empty-panel">
          <EmptyWaveform />
          <h3>{workspace.audio ? "音频已就绪" : "录入问诊内容"}</h3>
          <p>
            {workspace.audio
              ? "开始语音识别，或手动录入问诊内容。"
              : "可直接输入问诊文字，也可以先上传音频。"}
          </p>
          {manualOpen ? (
            <div className="manual-transcript">
              <label htmlFor="manual-transcript">问诊内容（每行一段）</label>
              <textarea
                id="manual-transcript"
                className="field-textarea"
                rows={7}
                maxLength={20000}
                value={manualText}
                disabled={busy !== null}
                onChange={(event) => {
                  setManualText(event.target.value);
                  onDirtyChange(Boolean(event.target.value.trim()));
                }}
                placeholder="请输入问诊内容，每行一段。"
              />
              <p>手动内容不会自动关联音频时间；保存后不可编辑。</p>
              {lineCount > 200 ? (
                <p className="field-error" role="alert">
                  最多输入 200 行。
                </p>
              ) : null}
              <div className="manual-actions">
                <button
                  type="button"
                  className="btn btn-secondary"
                  disabled={busy !== null}
                  onClick={() => {
                    setManualOpen(false);
                    setManualText("");
                    onDirtyChange(false);
                  }}
                >
                  取消
                </button>
                <button
                  type="button"
                  className="btn btn-primary"
                  disabled={
                    busy !== null || !manualText.trim() || lineCount > 200
                  }
                  onClick={async () => {
                    if (await onManualSave(manualText)) onDirtyChange(false);
                  }}
                >
                  {busy === "transcribe" ? "保存中…" : "保存问诊内容"}
                </button>
              </div>
            </div>
          ) : (
            <>
              {workspace.audio ? (
                <button
                  type="button"
                  className="btn btn-primary"
                  onClick={onTranscribe}
                  disabled={busy !== null}
                >
                  {busy === "transcribe" ? (
                    <>
                      <span className="spinner" aria-hidden="true" />
                      正在转写…
                    </>
                  ) : (
                    "开始转写"
                  )}
                </button>
              ) : null}
              <button
                type="button"
                className="btn btn-secondary"
                onClick={() => setManualOpen(true)}
                disabled={busy !== null}
              >
                手动录入问诊内容
              </button>
            </>
          )}
        </div>
      ) : (
        <>
          {transcript.notice &&
          transcript.provider !== "manual" &&
          transcript.provider !== "live-input" &&
          !(transcript.state === "final" && transcript.provider.startsWith("fun-asr:")) ? (
            <p className="transcript-notice">{transcript.notice}</p>
          ) : null}

          <div
            className="transcript-list"
            ref={listRef}
            onScroll={() => {
              const el = listRef.current;
              if (el && el.scrollHeight - el.scrollTop - el.clientHeight > 80)
                setFollow(false);
            }}
          >
            {transcript.segments.map((segment) => {
              const highlighted = highlightSet.has(segment.id);
              const hintTone = hintToneBySentence.get(segment.id);
              return (
                <article
                  key={segment.id}
                  id={`segment-${segment.id}`}
                  className={`segment${highlighted ? " highlighted" : ""}${hintTone ? ` segment-has-hint segment-hint-${hintTone}` : ""}`}
                  data-highlighted={highlighted ? "true" : "false"}
                  data-search-active={activeMatch === segment.id ? "true" : "false"}
                >
                  <div className="segment-side">
                    <SpeakerChip speaker={liveRoles ? undefined : segment.speaker} turn={turns.get(segment.id)} />
                    <span className="segment-number">第 {segment.seq + 1} 句</span>
                    {segment.start_ms != null && segment.end_ms != null ? (
                      <span className="segment-time">
                        {formatTimestamp(segment.start_ms)}–
                        {formatTimestamp(segment.end_ms)}
                      </span>
                    ) : null}
                  </div>
                  <div className="segment-content">
                    <p className="segment-text">
                      {markedText(segment.text, query)}
                      {segment.is_final === false && (
                        <span className="badge badge-outline">识别中</span>
                      )}
                    </p>
                  </div>
                </article>
              );
            })}
          </div>
          <div className="transcript-reading-status">
            <span>{transcript.state === "streaming" ? follow ? "新对话到达后自动跟随" : "正在回看原文" : "本次转写已结束"}</span>
            {transcript.state === "streaming" && !follow && <button className="text-btn" onClick={() => { setSearch(""); setFollow(true); }}>回到最新 <Icon name="down" /></button>}
            {query && <span>Enter 下一处 · Esc 清除</span>}
          </div>
        </>
      )}
    </section>
  );
}

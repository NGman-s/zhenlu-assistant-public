import { createRealtimeSession } from "../realtime";
import {
  deviceGateway,
  registerPatient,
  sessionPath,
  type Patient,
} from "../consultation";
import { PatientPicker } from "./PatientPicker";
import { useEffect, useRef, useState } from "react";
import {
  createSession,
  generateDraft,
  getSession,
  saveManualTranscript,
  request,
  uploadSessionAudio,
} from "../api";
import type { SessionDetail } from "../types";
import { errorMessage } from "../utils";
import { AudioFilePicker } from "./AudioFilePicker";
import { ArrowRight, AudioLines, FileText, Mic, Radio, ShieldCheck, UserRound } from "lucide-react";

export type InputMode = "text" | "audio" | "stream" | "device";
const inputModes = [
  { key: "stream", label: "实时转写", icon: Mic },
  { key: "text", label: "文字录入", icon: FileText },
  { key: "audio", label: "上传录音", icon: AudioLines },
  { key: "device", label: "设备分段采音", icon: Radio },
] as const;

export function NewConsultation({
  initialMode,
  disconnected,
  onComplete,
  onDirtyChange,
  onBusyChange,
}: {
  initialMode: InputMode;
  disconnected: boolean;
  onComplete: (s: SessionDetail) => void;
  onDirtyChange: (v: boolean) => void;
  onBusyChange: (v: boolean) => void;
}) {
  const [file, setFile] = useState<File | null>(null);
  const [mode, setMode] = useState(initialMode),
    [patient, setPatient] = useState(""),
    [reference, setReference] = useState(""),
    [text, setText] = useState("");
  const [existing, setExisting] = useState(false);
  const [chosen, setChosen] = useState<Patient | null>(null);
  const registered = useRef<Patient | null>(null);
  const idempotencyKey = useRef(crypto.randomUUID());
  const previousIdentity = useRef("");
  const [realtimeSubmitted, setRealtimeSubmitted] = useState(false);
  const [busy, setBusy] = useState(false),
    [progress, setProgress] = useState(""),
    [error, setError] = useState(""),
    [created, setCreated] = useState<SessionDetail | null>(null);
  const working = useRef(false);
  const lines = text.split(/\r?\n/).filter(line => line.trim()).length;
  useEffect(() => {
    onDirtyChange(!!(patient || reference || text || chosen || file));
  }, [patient, reference, text, chosen, file, onDirtyChange]);
  async function submit(event: React.FormEvent) {
    event.preventDefault();
    if (working.current || disconnected) return;
    if (existing ? !chosen : !patient.trim()) {
      setError(existing ? "请选择患者档案。" : "请输入患者姓名或代号。");
      return;
    }
    if (
      mode === "text" &&
      (!text.trim() || text.length > 20000 || lines > 200)
    ) {
      setError("请输入问诊文字，最多 200 行、20,000 字符。");
      return;
    }
    if (mode === "audio" && !file) {
      setError("请先选择要上传的录音。");
      return;
    }
    working.current = true;
    setBusy(true);
    onBusyChange(true);
    setError("");
    try {
      const identity = JSON.stringify(
        existing ? chosen?.id : [patient.trim(), reference.trim()],
      );
      if (previousIdentity.current !== identity) {
        previousIdentity.current = identity;
        idempotencyKey.current = crypto.randomUUID();
      }
      setProgress("正在创建问诊…");
      if (mode === "device") {
        setRealtimeSubmitted(true);
        const next = await createRealtimeSession(
          existing ? chosen!.patient_name : patient.trim(),
          existing ? chosen!.patient_ref || "" : reference.trim(),
          idempotencyKey.current,
        );
        onDirtyChange(false);
        onComplete(next);
        return;
      }
      let next = created;
      if (!next) {
        let profile = chosen;
        if (!existing) {
          if (
            registered.current?.patient_name !== patient.trim() ||
            registered.current.patient_ref !== (reference.trim() || null)
          )
            registered.current = await registerPatient(
              patient,
              reference,
              idempotencyKey.current,
            );
          profile = registered.current;
        }
        next = await createSession(
          { patient_id: profile!.id },
          idempotencyKey.current,
        );
      } else next = await getSession(next.id);
      setCreated(next);
      if (mode === "stream") {
        await request(sessionPath(next.id) + "/transcript/stream", {
          method: "POST",
        });
        next = await getSession(next.id);
      }
      if (mode === "audio" && file && !next.audio) {
        setProgress("正在上传录音…");
        next = await uploadSessionAudio(next.id, file);
      }
      if (mode !== "text") {
        onDirtyChange(false);
        onComplete(next);
        return;
      }
      if (!next.transcript) {
        setProgress("正在保存问诊原文…");
        next = await saveManualTranscript(next.id, text.trim());
        setCreated(next);
      }
      if (!next.draft) {
        setProgress("正在整理病历草稿…");
        next = await generateDraft(next.id);
        setCreated(next);
      }
      onDirtyChange(false);
      onComplete(next);
    } catch (e) {
      if (
        mode === "device" &&
        e instanceof Error &&
        "status" in e &&
        [400, 404, 422, 503].includes(Number(e.status))
      ) {
        setRealtimeSubmitted(false);
        idempotencyKey.current = crypto.randomUUID();
      }
      setError(
        mode === "device" &&
          e instanceof Error &&
          "status" in e &&
          e.status === 404
          ? "实时音频服务尚未接通，请联系管理员。"
          : errorMessage(e),
      );
    } finally {
      setBusy(false);
      working.current = false;
      onBusyChange(false);
      setProgress("");
    }
  }
  const locked = busy || !!created || realtimeSubmitted;
  return (
    <form className="surface intake-layout" onSubmit={e => void submit(e)}>
      <fieldset disabled={locked}>
        <div className="row-between">
          <h2><UserRound />患者档案</h2>
          <div className="segments" role="group" aria-label="患者档案">
            {([false, true] as const).map(value => (
              <button key={String(value)} type="button" aria-pressed={existing === value}
                onClick={() => { setExisting(value); setError(""); }}>
                {value ? "已有患者" : "新建患者"}
              </button>
            ))}
          </div>
        </div>
        {existing ? <PatientPicker selected={chosen} onSelect={setChosen} /> : (
          <div className="form-grid">
            <label className="form-label">
              患者姓名或代号
              <input value={patient} maxLength={80} required autoComplete="off"
                onChange={e => setPatient(e.target.value)} placeholder="请输入姓名或代号" />
            </label>
            <label className="form-label">
              档案编号（选填）
              <input value={reference} maxLength={120} autoComplete="off"
                onChange={e => setReference(e.target.value)} placeholder="请输入档案编号" />
            </label>
          </div>
        )}
      </fieldset>
      <fieldset disabled={mode === "audio" ? busy : locked}>
        <div className="input-modes" role="group" aria-label="问诊输入方式">
          {inputModes.map(({ key, label, icon: Icon }) => (key !== "device" || deviceGateway) && (
            <button type="button" key={key} disabled={locked} aria-pressed={mode === key}
              onClick={() => { setMode(key); setError(""); }}>
              <Icon size={18} />{label}
            </button>
          ))}
        </div>
        {mode === "text" ? (
          <label className="form-label">
            <span className="row-between">问诊对话
              <small className={lines > 200 ? "field-error" : ""}>{lines} / 200 行 · {text.length} / 20000 字符</small>
            </span>
            <textarea rows={8} maxLength={20000} required value={text} onChange={e => setText(e.target.value)}
              placeholder="每行一段对话，例如&#10;医生：哪里不舒服？&#10;患者：……" />
          </label>
        ) : mode === "stream" || mode === "device" ? (
          <div className="capture-intro">
            <img alt="" src="/stream.svg" />
            <div>
              <h3>{mode === "stream" ? "实时语音转写" : "设备分段采音"}</h3>
              <p>{mode === "stream"
                ? "进入后自动开启实时接收。采集端完成识别后，问诊文字会逐句显示；接收结束后可打开病历草稿进行审核。"
                : "进入工作台后关联采集设备。音频将分段上传，转写与病历草稿会同步更新。"}</p>
            </div>
          </div>
        ) : (
          <AudioFilePicker file={file} onChange={next => { setFile(next); setError(""); }} disabled={busy || !!created?.audio} />
        )}
      </fieldset>
      {created && !busy && <p className="small-note">已创建问诊，重试将继续当前会话。</p>}
      {error && <p className="field-error" role="alert">{error}</p>}
      <footer className="intake-footer">
        <p className="service-notice"><ShieldCheck size={17} />问诊内容将发送至已配置的模型服务，病历须由医生核对确认。</p>
        <div className="page-actions">
          {created && !busy && (
            <button type="button" className="btn btn-secondary" onClick={() => {
              onDirtyChange(false);
              onComplete(created);
            }}>打开已保存会话</button>
          )}
          <button className="btn btn-primary" disabled={busy || disconnected || (mode === "text" && lines > 200)}>
            {busy
              ? progress
              : created
                ? "继续处理此会话"
                : mode === "text" ? "生成病历并进入审核"
                : mode === "audio" ? "上传并进入工作台"
                : mode === "stream" ? "开启实时转写" : "进入问诊工作台"}
            {!busy && <ArrowRight size={17} />}
          </button>
        </div>
      </footer>
    </form>
  );
}

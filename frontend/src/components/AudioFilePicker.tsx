import { useState, type DragEvent } from "react";
import { AudioLines, CloudUpload, X } from "lucide-react";
import { formatFileSize } from "../utils";

export function AudioFilePicker({ file, onChange, disabled, onUpload }: {
  file: File | null;
  onChange: (file: File | null) => void;
  disabled: boolean;
  onUpload?: (file: File) => void;
}) {
  const [dragActive, setDragActive] = useState(false);
  const [error, setError] = useState("");
  function select(next?: File) {
    if (!next || disabled) return;
    const message = next.size > 50 * 1024 * 1024
      ? "音频不能超过 50 MB。"
      : next.size === 0 ? "文件为空，请重新选择。"
      : !/\.(wav|mp3|m4a|ogg|webm|flac)$/i.test(next.name)
        ? "不支持此文件格式，请重新选择录音。" : "";
    setError(message);
    onChange(message ? null : next);
  }
  function drop(event: DragEvent<HTMLLabelElement>) {
    event.preventDefault();
    setDragActive(false);
    select(event.dataTransfer.files?.[0]);
  }

  return (
    <div className="upload-column">
      {file ? (
        <div className="selected-file">
          <AudioLines size={28} />
          <div className="selected-file-main">
            <strong title={file.name}>{file.name}</strong>
            <span>{formatFileSize(file.size)}</span>
          </div>
          <button className="icon-btn" type="button" aria-label="移除录音" disabled={disabled} onClick={() => onChange(null)}>
            <X size={18} />
          </button>
          {onUpload && <button className="btn btn-primary btn-small" type="button"
            disabled={disabled} onClick={() => onUpload(file)}>
            {disabled ? "正在上传…" : "上传音频"}
          </button>}
        </div>
      ) : (
        <label className={`dropzone${dragActive ? " dragging" : ""}`}
          onDragOver={event => { event.preventDefault(); if (!disabled) setDragActive(true); }}
          onDragLeave={() => setDragActive(false)} onDrop={drop}>
          <input type="file" className="sr-only" disabled={disabled}
            accept=".wav,.mp3,.m4a,.ogg,.webm,.flac"
            onChange={e => { select(e.target.files?.[0]); e.target.value = ""; }} />
          <CloudUpload size={30} />
          <strong>拖入录音或点击选择文件</strong>
          <span>WAV、MP3、M4A、OGG、WEBM、FLAC · 最大 50 MB</span>
        </label>
      )}
      {error && <p className="field-error" role="alert">{error}</p>}
    </div>
  );
}

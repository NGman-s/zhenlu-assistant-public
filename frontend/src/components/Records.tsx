import { useState } from "react";
import {
  ArrowRight, ArrowDownUp, ChevronLeft, ChevronRight, CloudOff, FolderOpen, RotateCw, Search, SearchX, X,
} from "lucide-react";
import type { SessionSummary } from "../types";
import { formatDateTime, statusTone } from "../utils";

export type RecordFilter = "all" | "pending" | "confirmed";

type RecordsProps = {
  sessions: SessionSummary[];
  loading: boolean;
  error: string;
  onOpen: (id: string) => void;
  onRetry: () => void;
  onShowAll: (filter: RecordFilter) => void;
} & (
  | { view: "home" }
  | { view: "workbench"; filter: RecordFilter; onFilter: (filter: RecordFilter) => void }
  | {
      view: "records";
      filter: RecordFilter;
      onFilter: (filter: RecordFilter) => void;
      query: string;
      onSearch: (s: string) => void;
    }
);

const confirmed = (s: SessionSummary) => s.status === "confirmed" || s.confirmed_version > 0;
const filters = { all: "全部", pending: "待处理", confirmed: "已确认" };

export function Records(props: RecordsProps) {
  const { sessions, loading, error, view, onOpen, onShowAll } = props;
  const [localFilter, setLocalFilter] = useState<RecordFilter>("all");
  const [oldestFirst, setOldestFirst] = useState(false);
  const [page, setPage] = useState(1);
  const full = props.view === "records";
  const filter = props.view === "home" ? localFilter : props.filter;
  const setFilter = props.view === "home" ? setLocalFilter : props.onFilter;
  const query = full ? props.query.trim().toLowerCase() : "";
  const matches = query
    ? sessions.filter(s => [s.patient_name, s.patient_ref, s.id].some(v => v?.toLowerCase().includes(query)))
    : sessions;
  const count = matches.filter(confirmed).length;
  const counts = { all: matches.length, pending: matches.length - count, confirmed: count };
  const filtered = matches.filter(s => filter === "all" || confirmed(s) === (filter === "confirmed"));
  filtered.sort((a, b) => (Date.parse(b.updated_at) - Date.parse(a.updated_at)) * (oldestFirst ? -1 : 1));
  const size = full ? 12 : 6;
  const pages = Math.max(1, Math.ceil(filtered.length / size));
  const current = Math.min(page, pages);
  const rows = filtered.slice((current - 1) * size, current * size);
  function changePage(next: number) {
    setPage(next);
    window.scrollTo(0, 0);
  }
  const unavailable = Boolean(error && !sessions.length);
  function reset() {
    if (full) props.onSearch("");
    setFilter("all");
    setPage(1);
  }
  return (
    <section className="surface records-panel" aria-label="问诊列表">
      <div className="records-toolbar">
        {!full && <h2>{view === "home" ? "最近问诊" : "选择问诊"}</h2>}
        <div className="segments" role="group" aria-label="筛选问诊状态">
          {(Object.keys(filters) as RecordFilter[]).map(key => (
            <button key={key} aria-pressed={filter === key}
              onClick={() => {
                setFilter(key);
                setPage(1);
              }}>
              {filters[key]}
              {(!loading && !unavailable && (full || key === "pending")) && <span>{counts[key]}</span>}
            </button>
          ))}
        </div>
        {full ? (
          <label className="records-search">
            <Search size={18} />
            <input aria-label="搜索问诊记录" placeholder="搜索姓名、档案编号或会话 ID"
              value={props.query} onChange={event => { props.onSearch(event.target.value); setPage(1); }} />
            {props.query && <button className="icon-btn" aria-label="清除搜索" onClick={() => {
              props.onSearch("");
              setPage(1);
            }}><X size={16} /></button>}
          </label>
        ) : (
          <button className="text-btn" onClick={() => onShowAll(filter)}>
            查看全部<ArrowRight size={16} />
          </button>
        )}
      </div>
      {error && !unavailable && (
        <div className="alert alert-error" role="alert">
          <span>列表未更新。{error}</span>
          <button className="btn btn-small" onClick={props.onRetry}>重试</button>
        </div>
      )}
      {loading ? (
        <p className="module-empty" role="status"><span className="spinner" />正在读取问诊记录…</p>
      ) : unavailable ? (
        <div className="module-empty" role="alert">
          <CloudOff />
          <strong>暂时无法读取问诊记录</strong>
          <p>{error} 请检查服务连接后重试。</p>
          <button className="text-btn" onClick={props.onRetry}><RotateCw size={15} />重新加载</button>
        </div>
      ) : rows.length ? (
        <>
          <div className="record-columns record-header">
            <span>患者姓名</span>
            <span>档案编号</span>
            <span>问诊状态</span>
            {full ? (
              <button className="sort-control" aria-label={oldestFirst ? "按更新从新到旧排列" : "按更新从旧到新排列"}
                onClick={() => { setOldestFirst(v => !v); setPage(1); }}>
                更新时间<ArrowDownUp size={14} />{oldestFirst && "升序"}
              </button>
            ) : <span>更新时间</span>}
            <span>操作</span>
          </div>
          {rows.map(s => (
            <button type="button" key={s.id} className="record-columns record-row" onClick={() => onOpen(s.id)}>
              <span className="record-patient">
                <span className="initial" data-color={(s.patient_name.codePointAt(0) ?? 0) % 5} aria-hidden="true">
                  {Array.from(s.patient_name)[0]}
                </span>
                <span>
                  <strong title={s.patient_name}>{s.patient_name}</strong>
                  {full && <small title={s.id}>会话 {s.id.slice(0, 8).toUpperCase()}</small>}
                </span>
              </span>
              <span className="record-ref" title={s.patient_ref ?? "未填写档案编号"}>{s.patient_ref || "—"}</span>
              <span className={`status-chip tone-${confirmed(s) ? "success" : statusTone(s.status)}`}>
                <span className="status-dot" />{s.status_label}
              </span>
              <time dateTime={s.updated_at}>{formatDateTime(s.updated_at)}</time>
              <span className="record-action">
                {confirmed(s) ? "查看病历" : s.has_draft ? "继续审核" : "继续问诊"}<ChevronRight size={16} />
              </span>
            </button>
          ))}
          {full && (
            <footer className="pagination">
              <span role="status">共 {filtered.length} 份记录</span>
              {pages > 1 && <>
                <button className="icon-btn" disabled={current === 1} aria-label="上一页" onClick={() => changePage(current - 1)}><ChevronLeft /></button>
                <span>{current} / {pages}</span>
                <button className="icon-btn" disabled={current === pages} aria-label="下一页" onClick={() => changePage(current + 1)}><ChevronRight /></button>
              </>}
            </footer>
          )}
        </>
      ) : (
        <div className="module-empty" role="status">
          {query ? <SearchX /> : <FolderOpen />}
          <strong>{query ? "未找到匹配的问诊" :
            filter === "pending" ? "暂无待处理问诊" : filter === "confirmed" ? "暂无已确认病历" : "暂无问诊记录"}</strong>
          {query || (filter !== "all" && sessions.length > 0)
            ? <button className="text-btn" onClick={reset}>清除筛选</button>
            : <p>新建问诊后，可在这里继续审核或查看病历。</p>}
        </div>
      )}
    </section>
  );
}

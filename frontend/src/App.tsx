import { newerSession } from "./realtime";
import { useCallback, useEffect, useRef, useState } from "react";
import { getSession, listSessions } from "./api";
import { AuthBoundary, authenticationEnabled, type AuthUser } from "./auth";
import type { SessionDetail, SessionSummary } from "./types";
import { errorMessage } from "./utils";
import {
  ArrowRight, CalendarDays, ClipboardCheck, FilePlus2, Files, FolderClock,
  LayoutGrid, LogOut, PanelsTopLeft, Settings, Stethoscope, UserRound,
} from "lucide-react";
import { Records, type RecordFilter } from "./components/Records";
import {
  defaultTemplates,
  loadTemplates,
  saveTemplates,
  type TemplateSettings,
} from "./templates";
import { NewConsultation, type InputMode } from "./components/NewConsultation";
import { TemplateManager } from "./components/TemplateManager";
import { Workspace } from "./components/Workspace";
import {
  ToastStack,
  type ToastItem,
  type ToastTone,
} from "./components/Toasts";
const pages = {
  home: "首页",
  new: "新建问诊",
  workbench: "审核工作台",
  records: "病历记录",
  templates: "模板管理",
  settings: "设置",
};
type Page = keyof typeof pages;
function initialPage(): Page {
  const route = location.hash.slice(1);
  return route in pages ? (route as Page) : "home";
}
const navigation = {
  home: LayoutGrid,
  new: FilePlus2,
  workbench: ClipboardCheck,
  records: FolderClock,
  templates: PanelsTopLeft,
};
const entryModes = [
  { mode: "stream", label: "实时转写", detail: "边问诊，边记录", hint: "接收采集端识别文字，实时查看转写与问诊提醒。" },
  { mode: "text", label: "文字录入", detail: "粘贴或输入问诊对话" },
  { mode: "audio", label: "上传录音", detail: "将录音转为问诊文字" },
] as const;

function Today() {
  const [now, setNow] = useState(() => new Date());
  useEffect(() => {
    const clock = window.setInterval(() => setNow(new Date()), 60000);
    return () => window.clearInterval(clock);
  }, []);
  return (
    <time className="today">
      <CalendarDays size={17} />
      {now.toLocaleDateString("zh-CN", { year: "numeric", month: "long", day: "numeric" })}
      <span>{now.toLocaleDateString("zh-CN", { weekday: "long" })}</span>
    </time>
  );
}

function AppWorkspace({
  user,
  logout,
}: {
  user: AuthUser | null;
  logout: () => Promise<void>;
}) {
  const owner = user?.id || "local-single-user";
  const [page, setPage] = useState<Page>(initialPage),
    [mode, setMode] = useState<InputMode>("text");
  const [sessions, setSessions] = useState<SessionSummary[]>([]),
    [workspace, setWorkspace] = useState<SessionDetail | null>(null);
  const [loading, setLoading] = useState(true),
    [detailLoading, setDetailLoading] = useState(false),
    [detailError, setDetailError] = useState(""),
    [error, setError] = useState("");
  const [dirty, setDirty] = useState(false),
    [busy, setBusy] = useState(false);
  const [workbenchFilter, setWorkbenchFilter] = useState<RecordFilter>("pending"),
    [recordFilter, setRecordFilter] = useState<RecordFilter>("all"),
    [query, setQuery] = useState(""),
    [toasts, setToasts] = useState<ToastItem[]>([]);
  const [templates, setTemplates] =
    useState<TemplateSettings>(defaultTemplates);
  const [device, setDevice] = useState<{
    managed: boolean;
    connected: boolean;
  } | null>(null);
  const [density, setDensity] = useState(() => {
    try {
      return localStorage.getItem(`zhenlu.density.${owner}`) === "compact" ? "compact" : "comfortable";
    } catch {
      return "comfortable";
    }
  });
  const requestId = useRef(0),
    selectedId = useRef<string | null>(null),
    nextToast = useRef(0),
    mounted = useRef(true);
  const notify = useCallback((tone: ToastTone, message: string) => {
    const id = ++nextToast.current;
    setToasts((v) => [...v.slice(-3), { id, tone, message }]);
    window.setTimeout(() => {
      if (mounted.current) setToasts((v) => v.filter((t) => t.id !== id));
    }, tone === "success" ? 2500 : 5000);
  }, []);
  const refresh = useCallback(async () => {
    try {
      const data = await listSessions();
      if (mounted.current) {
        setSessions(data.items);
        setError("");
      }
    } catch (e) {
      if (mounted.current) setError(errorMessage(e));
    } finally {
      if (mounted.current) setLoading(false);
    }
  }, []);
  useEffect(() => {
    mounted.current = true;
    void refresh();
    try {
      setTemplates(loadTemplates(owner));
    } catch (e) {
      notify("error", errorMessage(e));
    }
    return () => {
      mounted.current = false;
      requestId.current++;
    };
  }, [owner, refresh, notify]);
  useEffect(() => {
    if (initialPage() !== "workbench") return;
    let id: string | null = null;
    try {
      id = localStorage.getItem(`zhenlu.selected.${owner}`);
    } catch {
      return;
    }
    if (!id) return;
    const controller = new AbortController();
    const token = ++requestId.current;
    selectedId.current = id;
    setDetailLoading(true);
    void getSession(id, controller.signal)
      .then((next) => {
        if (!controller.signal.aborted && token === requestId.current) setWorkspace(next);
      })
      .catch((e) => {
        if (!controller.signal.aborted && token === requestId.current) setDetailError(errorMessage(e));
      })
      .finally(() => {
        if (!controller.signal.aborted && token === requestId.current) setDetailLoading(false);
      });
    return () => controller.abort();
  }, [owner]);
  useEffect(() => {
    let cancelled = false,
      managed = false;
    async function check() {
      try {
        const r = await fetch("/api/device/status", {
          cache: "no-store",
          credentials: "same-origin",
        });
        if (!r.ok) throw Error();
        const next = (await r.json()) as {
          managed: boolean;
          connected: boolean;
        };
        managed = next.managed;
        if (!cancelled) setDevice(next);
      } catch {
        if (!cancelled && managed)
          setDevice((v) => (v ? { ...v, connected: false } : v));
      }
    }
    void check();
    const timer = setInterval(() => void check(), 2000);
    return () => {
      cancelled = true;
      clearInterval(timer);
    };
  }, []);
  const disconnected = device?.managed === true && !device.connected;
  const canLeave = useCallback(() => {
    if (busy) {
      notify("info", "正在处理当前会话，请稍候。");
      return false;
    }
    return (
      !dirty || confirm("当前有未保存修改，离开会放弃这些输入，确定继续？")
    );
  }, [busy, dirty, notify]);
  const navigate = useCallback(
    (next: Page) => {
      if (next === page) return;
      if (!canLeave()) {
        history.replaceState(null, "", `#${page}`);
        return;
      }
      document.querySelectorAll("audio").forEach((a) => a.pause());
      setDirty(false);
      setToasts([]);
      setPage(next);
      history.replaceState(null, "", `#${next}`);
    },
    [canLeave, page],
  );
  useEffect(() => {
    const hash = () => navigate(initialPage());
    window.addEventListener("hashchange", hash);
    return () => window.removeEventListener("hashchange", hash);
  }, [navigate]);
  useEffect(() => {
    const warn = (event: BeforeUnloadEvent) => {
      if (dirty || busy) {
        event.preventDefault();
        event.returnValue = "";
      }
    };
    window.addEventListener("beforeunload", warn);
    return () => window.removeEventListener("beforeunload", warn);
  }, [dirty, busy]);
  useEffect(() => {
    window.scrollTo(0, 0);
    document.title = `诊录助手 · ${pages[page]}`;
  }, [page]);
  async function open(id: string) {
    if (!canLeave()) return;
    setDirty(false);
    document.querySelectorAll("audio").forEach((a) => a.pause());
    const token = ++requestId.current;
    selectedId.current = id;
    setDetailLoading(true);
    setWorkspace(null);
    setToasts([]);
    setPage("workbench");
    history.replaceState(null, "", "#workbench");
    setDetailError("");
    try {
      const next = await getSession(id);
      if (token === requestId.current && mounted.current) {
        setWorkspace(next);
        try {
          localStorage.setItem(`zhenlu.selected.${owner}`, id);
        } catch {
          /* Remembering selection is optional. */
        }
      }
    } catch (e) {
      if (token === requestId.current && mounted.current)
        setDetailError(errorMessage(e));
    } finally {
      if (token === requestId.current && mounted.current)
        setDetailLoading(false);
    }
  }
  function returnToWorkbench() {
    if (!canLeave()) return;
    document.querySelectorAll("audio").forEach((audio) => audio.pause());
    // Invalidate outstanding detail requests without ending the consultation.
    requestId.current++;
    selectedId.current = null;
    try {
      localStorage.removeItem(`zhenlu.selected.${owner}`);
    } catch {
      /* The in-memory selection still clears when browser storage is unavailable. */
    }
    setWorkspace(null);
    setDetailError("");
    setDetailLoading(false);
    setDirty(false);
    setToasts([]);
    window.scrollTo(0, 0);
    void refresh();
  }
  function newSession(input: InputMode) {
    if (!canLeave()) return;
    setDirty(false);
    document.querySelectorAll("audio").forEach((a) => a.pause());
    setMode(input);
    setPage("new");
    history.replaceState(null, "", "#new");
  }
  function updated(next: SessionDetail) {
    if (!mounted.current) return;
    if (selectedId.current === next.id)
      setWorkspace((current) => newerSession(current, next));
    void refresh();
  }
  function created(next: SessionDetail) {
    requestId.current++;
    setDetailLoading(false);
    try {
      localStorage.setItem(`zhenlu.selected.${owner}`, next.id);
    } catch {
      /* optional */
    }
    selectedId.current = next.id;
    setDetailError("");
    setWorkspace(next);
    setDirty(false);
    setPage("workbench");
    history.replaceState(null, "", "#workbench");
    void refresh();
  }
  function saveTemplate(next: TemplateSettings) {
    try {
      saveTemplates(owner, next);
      setTemplates(next);
      notify("success", "机构模板已保存。");
      return true;
    } catch {
      notify("error", "模板保存失败，请检查浏览器存储空间。");
      return false;
    }
  }
  async function signOut() {
    if (!canLeave()) return;
    if (!confirm("确定退出当前账号？")) return;
    try {
      await logout();
    } catch (e) {
      notify("error", errorMessage(e));
    }
  }
  function showRecords(filter: RecordFilter) {
    setQuery("");
    setRecordFilter(filter);
    navigate("records");
  }
  const recordsProps = { sessions, loading, error, onOpen: open, onShowAll: showRecords, onRetry: refresh };
  const profileName = user?.name || "单机模式";
  return (
    <div className="product-shell" data-density={density} data-page={page}>
      <header className="product-header">
        <div className="header-inner">
          <a className="product-brand" href="#home" aria-label="诊录助手首页">
            <img src="/favicon.svg" alt="" width="36" height="36" />
            诊录助手
          </a>
          <nav aria-label="主导航">
            {(Object.keys(navigation) as (keyof typeof navigation)[]).map(key => {
              const Icon = navigation[key];
              return (
                <button
                  key={key}
                  aria-current={page === key ? "page" : undefined}
                  onClick={() => navigate(key)}
                  disabled={key === "new" && disconnected && page !== "new"}
                >
                  <Icon size={18} aria-hidden="true" />
                  {pages[key]}
                </button>
              );
            })}
          </nav>
          <div className="account">
            <button className="icon-btn" title="设置" aria-label="设置"
              aria-current={page === "settings" ? "page" : undefined}
              onClick={() => navigate("settings")}>
              <Settings size={20} />
            </button>
            <span className="profile-icon"><Stethoscope size={20} /></span>
            <span className="profile-name" title={profileName}>{profileName}</span>
            {authenticationEnabled && (
              <button className="icon-btn" title="退出登录" aria-label="退出登录" onClick={() => void signOut()}>
                <LogOut size={18} />
              </button>
            )}
          </div>
        </div>
      </header>
      <div className="product-main">
        {device?.managed && (
          <div
            className={`device-banner ${disconnected ? "disconnected" : ""}`}
            role="status"
          >
            {disconnected
              ? "设备已断开，已暂停新建、生成与确认。请及时保存当前修改。"
              : "设备已连接"}
          </div>
        )}
        <main className="module-main">
          {page === "workbench" && detailError && (
            <div className="alert alert-error" role="alert">
              <span>无法打开问诊。{detailError}</span>
              <button
                className="btn btn-small"
                onClick={() => {
                  if (selectedId.current) void open(selectedId.current);
                }}
              >
                重试
              </button>
            </div>
          )}
          {page === "home" && (
            <>
              <div className="module-heading">
                <h1>开始问诊</h1>
                <Today />
              </div>
              <div className="entry-grid">
                {entryModes.map(entry => (
                  <button
                    key={entry.mode}
                    className={`entry-card entry-${entry.mode}`}
                    disabled={disconnected}
                    onClick={() => newSession(entry.mode)}
                    title={"hint" in entry ? entry.hint : undefined}
                  >
                    <img src={`/${entry.mode}.svg`} alt="" />
                    <strong>{entry.label}</strong>
                    <span>{entry.detail}</span>
                    <span className="entry-arrow"><ArrowRight size={20} /></span>
                  </button>
                ))}
              </div>
              <Records {...recordsProps} view="home" />
            </>
          )}
          {page === "new" && (
            <>
              <div className="module-heading"><h1>新建问诊</h1></div>
              <NewConsultation
                initialMode={mode}
                disconnected={disconnected}
                onComplete={created}
                onDirtyChange={setDirty}
                onBusyChange={setBusy}
              />
            </>
          )}
          {page === "workbench" &&
            (detailLoading ? (
              <p role="status">正在加载问诊…</p>
            ) : workspace ? (
              <Workspace
                key={workspace.id}
                workspace={workspace}
                notify={notify}
                onWorkspaceUpdated={updated}
                onOpenSession={open}
                onBackToList={returnToWorkbench}
                onDirtyChange={setDirty}
                onBusyChange={setBusy}
                deviceDisconnected={disconnected}
                templates={templates}
                actor={user?.name || "本机医生"}
              />
            ) : (
              <>
                <div className="module-heading">
                  <h1>审核工作台</h1>
                  <button className="btn btn-primary" disabled={disconnected} onClick={() => newSession("text")}>
                    <FilePlus2 size={17} />新建问诊
                  </button>
                </div>
                <Records {...recordsProps} view="workbench"
                  filter={workbenchFilter} onFilter={setWorkbenchFilter} />
              </>
            ))}
          {page === "records" && (
            <>
              <div className="module-heading">
                <h1>病历记录</h1>
                <button className="btn btn-primary" disabled={disconnected} onClick={() => newSession("text")}>
                  <FilePlus2 size={17} />新建问诊
                </button>
              </div>
              <Records {...recordsProps} view="records" filter={recordFilter} onFilter={setRecordFilter}
                query={query} onSearch={setQuery} />
            </>
          )}
          {page === "templates" && (
            <>
              <div className="module-heading"><h1>模板管理</h1></div>
              <TemplateManager value={templates} onSave={saveTemplate} onDirtyChange={setDirty} />
            </>
          )}
          {page === "settings" && (
            <>
              <div className="module-heading"><h1>设置</h1></div>
              <section className="settings-layout surface">
                <section>
                  <h2><UserRound />工作空间</h2>
                  <p>{profileName} · {user?.institution || (authenticationEnabled ? "服务端认证" : "当前设备单用户使用")}</p>
                  {authenticationEnabled && (
                    <button className="btn btn-secondary" onClick={() => void signOut()}>退出登录</button>
                  )}
                </section>
                <section>
                  <h2><LayoutGrid />信息密度</h2>
                  <p>调整病历列表和问诊原文的行间距。</p>
                  <div className="segments" role="group" aria-label="信息密度">
                    {(["comfortable", "compact"] as const).map(option => (
                      <button key={option} aria-pressed={density === option} onClick={() => {
                        setDensity(option);
                        try {
                          localStorage.setItem(`zhenlu.density.${owner}`, option);
                        } catch {
                          notify("info", "浏览器无法保存，当前显示偏好仅本次有效。");
                        }
                      }}>
                        {option === "comfortable" ? "舒适" : "紧凑"}
                      </button>
                    ))}
                  </div>
                </section>
                <section>
                  <h2><Files />病历与模板</h2>
                  <p>病历保存在当前服务，确认后只读。导出模板保存在此浏览器。</p>
                  <button className="btn btn-secondary" onClick={() => navigate("templates")}>
                    管理模板<ArrowRight size={16} />
                  </button>
                </section>
              </section>
            </>
          )}
        </main>
      </div>
      <ToastStack
        items={toasts}
        onDismiss={(id) => setToasts((v) => v.filter((t) => t.id !== id))}
      />
    </div>
  );
}
export default function App() {
  return (
    <AuthBoundary>
      {(user, logout) => (
        <AppWorkspace key={user?.id || "local"} user={user} logout={logout} />
      )}
    </AuthBoundary>
  );
}

import { useCallback, useEffect, useRef, useState } from "react";
import {
  Activity,
  ArrowRight,
  Check,
  CheckCircle2,
  ChevronRight,
  ClipboardCheck,
  Download,
  FileJson,
  FlaskConical,
  FolderOpen,
  GitBranch,
  Info,
  Layers3,
  LoaderCircle,
  ArrowLeft,
  Pause,
  Play,
  Plus,
  RefreshCw,
  Settings2,
  ShieldCheck,
  Square,
  Terminal,
  Unplug,
  Video,
  Wallet,
  X,
} from "lucide-react";
import { api, download, isAbortError } from "./api";
import { Card, Empty, VersionActions } from "./components";
import { WorkflowEditor } from "./WorkflowEditor";
import { BehaviorLibrary } from "./BehaviorLibrary";
import { BehaviorParameters } from "./BehaviorParameters";
import { BehaviorPromptEditor, PromptPreview } from "./BehaviorPrompts";
import { InputUpload } from "./InputUpload";
import { ClipExport, CloudFileStatus } from "./ClipExport";
import type {
  Behavior,
  Bootstrap,
  Health,
  InputReport,
  Job,
  JobLog,
  Project,
} from "./types";
import { states } from "./types";
import { HarnessMark } from "./AnalysisStart";

const NAV = [
  { name: "项目与导入", sub: "素材与输入检查", icon: FolderOpen },
  { name: "行为与提示词", sub: "定义、编辑与版本", icon: FlaskConical },
  { name: "工作流", sub: "可视化流程编排", icon: GitBranch },
  { name: "运行与预算", sub: "任务与派发控制", icon: Activity },
  { name: "结果复核", sub: "证据与事件账本", icon: ClipboardCheck },
  { name: "导出与诊断", sub: "检查与本地交付", icon: Download },
];
const PROMPT_NAMES: Record<string, string> = {
  "00_system": "通用系统约束",
  "10_identity_repair": "身份修复",
  "20_identity_review": "身份复核",
  "30_behavior_detect": "目标行为判断",
  "40_event_refine": "事件边界精查",
};
function time(t: string) {
  return new Date(t).toLocaleString("zh-CN", { hour12: false });
}

export default function WorkspaceApp({ onReturn }: { onReturn: () => void }) {
  const [page, setPage] = useState(0),
    [boot, setBoot] = useState<Bootstrap | null>(null),
    [health, setHealth] = useState<Health | null>(null),
    [projects, setProjects] = useState<Project[]>([]),
    [pid, setPid] = useState(""),
    [report, setReport] = useState<InputReport | null>(null),
    [jobs, setJobs] = useState<Job[]>([]),
    [logs, setLogs] = useState<JobLog[]>([]),
    [jobId, setJobId] = useState(""),
    [toast, setToast] = useState<{ text: string; error: boolean } | null>(null),
    [busy, setBusy] = useState(false),
    [name, setName] = useState("我的小鼠行为项目"),
    [mode, setMode] = useState<"mock" | "offline">("mock"),
    [paths, setPaths] = useState(""),
    [budget, setBudget] = useState("0.01"),
    [promptId, setPromptId] = useState("30_behavior_detect"),
    [prompt, setPrompt] = useState(""),
    [behavior, setBehavior] = useState<Behavior | null>(null),
    [preflight, setPreflight] = useState<{ blockers: string[] } | null>(null);
  const promptRef = useRef<HTMLTextAreaElement>(null);
  const notify = useCallback(
    (text: string, error = false) => setToast({ text, error }),
    [],
  );
  const reload = useCallback(async () => {
    const b = await api<Bootstrap>("/bootstrap");
    setBoot(b);
    setBehavior(b.behavior.content);
    setPrompt(b.prompts.find((p) => p.entity_id === promptId)?.content || "");
  }, [promptId]);
  useEffect(() => {
    reload().catch((e) => notify(e.message, true));
    api<Project[]>("/projects")
      .then((p) => {
        setProjects(p);
        let saved = "";
        try {
          saved = localStorage.getItem("mouse-harness-project") || "";
        } catch {
          /* Server data remains available without browser storage. */
        }
        setPid((current) => {
          const preferred = current || saved;
          return p.some((x) => x.id === preferred) ? preferred : p[0]?.id || "";
        });
      })
      .catch((e) => notify(e.message, true));
  }, []);
  useEffect(() => {
    let active = true;
    setReport(null);
    setJobs([]);
    setPreflight(null);
    if (!pid) {
      return;
    }
    try {
      localStorage.setItem("mouse-harness-project", pid);
    } catch {
      /* Optional browser preference only. */
    }
    setJobId("");
    setLogs([]);
    api<InputReport | null>(`/projects/${pid}/inputs/report`)
      .then((value) => {
        if (active) setReport(value);
      })
      .catch((e) => {
        if (active) notify(e.message, true);
      });
    return () => {
      active = false;
    };
  }, [pid]);
  useEffect(() => {
    let active = true;
    let inFlight = false;
    let timer: ReturnType<typeof setTimeout> | undefined;
    let controller: AbortController | null = null;

    const clearTimer = () => {
      if (timer !== undefined) {
        clearTimeout(timer);
        timer = undefined;
      }
    };

    const schedule = () => {
      if (!active || inFlight || document.hidden || timer !== undefined) return;
      timer = setTimeout(() => {
        timer = undefined;
        void poll();
      }, 2000);
    };

    const poll = async () => {
      if (!active || inFlight || document.hidden) return;
      inFlight = true;
      const currentController = new AbortController();
      controller = currentController;
      try {
        const h = await api<Health>("/health", "GET", undefined, {
          signal: currentController.signal,
        });
        if (active) setHealth(h);
        if (pid && active && !currentController.signal.aborted) {
          const j = await api<Job[]>(
            `/jobs?project_id=${pid}`,
            "GET",
            undefined,
            { signal: currentController.signal },
          );
          if (active) setJobs(j);
        }
      } catch (e) {
        if (active && !isAbortError(e)) {
          setHealth(null);
          notify((e as Error).message, true);
        }
      } finally {
        if (controller === currentController) controller = null;
        inFlight = false;
        if (active && !document.hidden) schedule();
      }
    };

    const onVisibilityChange = () => {
      if (!active) return;
      if (document.hidden) {
        clearTimer();
        controller?.abort();
      } else {
        clearTimer();
        void poll();
      }
    };

    document.addEventListener("visibilitychange", onVisibilityChange);
    if (!document.hidden) {
      void poll();
    }
    return () => {
      active = false;
      document.removeEventListener("visibilitychange", onVisibilityChange);
      clearTimer();
      controller?.abort();
    };
  }, [pid]);
  const job = jobs.find((j) => j.id === jobId) || jobs[0];
  useEffect(() => {
    let active = true;
    if (!job) {
      setLogs([]);
      return;
    }
    api<JobLog[]>(`/jobs/${job.id}/events`)
      .then((r) => {
        if (active) setLogs(r);
      })
      .catch((e) => notify(e.message, true));
    return () => {
      active = false;
    };
  }, [job?.id, job?.step, job?.state]);
  useEffect(() => {
    if (!toast) return;
    const t = setTimeout(() => setToast(null), 6500);
    return () => clearTimeout(t);
  }, [toast]);
  const project = projects.find((p) => p.id === pid);
  async function act(fn: () => Promise<void>) {
    setBusy(true);
    try {
      await fn();
    } catch (e) {
      notify((e as Error).message, true);
    } finally {
      setBusy(false);
    }
  }
  async function create() {
    await act(async () => {
      const p = await api<Project>("/projects", "POST", { name, mode });
      setProjects((ps) => [p, ...ps]);
      setPid(p.id);
      notify("项目已创建，可以导入素材或载入方案样例");
    });
  }
  async function run() {
    if (!pid || !boot) return;
    await act(async () => {
      const j = await api<Job>("/jobs", "POST", {
        project_id: pid,
        budget_usd: Number(budget),
        expected_workflow_version: boot.workflow.version,
        expected_behavior_version: boot.behavior.version,
        expected_prompt_versions: Object.fromEntries(
          boot.prompts.map((p) => [p.entity_id, p.version]),
        ),
        request_id: crypto.randomUUID(),
      });
      setJobs((js) => [j, ...js]);
      setJobId(j.id);
      notify("离线演练已入队，真实 API 费用为 0");
      setPage(3);
    });
  }
  async function control(action: string) {
    if (!job) return;
    await act(async () => {
      const j = await api<Job>(`/jobs/${job.id}/${action}`, "POST");
      setJobs((js) => js.map((x) => (x.id === j.id ? j : x)));
      notify("后台任务状态已更新");
    });
  }
  if (!boot)
    return (
      <div className="loading">
        <LoaderCircle className="spin" />
        <h2>正在连接本地工作台</h2>
        <p>{toast?.text || "加载配置和持久化数据…"}</p>
        <button onClick={onReturn}>返回分析对话</button>
        <button onClick={() => location.reload()}>重新连接</button>
      </div>
    );
  const currentPrompt = boot.prompts.find((p) => p.entity_id === promptId)!;
  return (
    <div className="app-shell">
      <aside className="sidebar">
        <div className="brand">
          <HarnessMark />
          <div>
            <strong>Mouse Harness</strong>
            <span>小鼠行为工作台</span>
          </div>
        </div>
        <button className="back-to-chat" onClick={onReturn}>
          <ArrowLeft size={16} /> 返回分析对话
        </button>
        <nav aria-label="主导航">
          {NAV.map((n, i) => (
            <button
              key={n.name}
              className={page === i ? "active" : ""}
              onClick={() => setPage(i)}
            >
              <n.icon size={19} />
              <span>
                {n.name}
                <small>{n.sub}</small>
              </span>
              {page === i && <ChevronRight size={15} />}
            </button>
          ))}
        </nav>
        <div className="side-help">
          <ShieldCheck size={22} />
          <strong>原始输入只读</strong>
          <p>
            本地保存配置与演练账本。
            <br />
            身份、行为与人工审核各自独立。
          </p>
        </div>
        <div className="side-status">
          <i className={health ? "dot" : "dot bad"} />
          <span>{health ? "本地服务在线" : "正在连接本地服务"}</span>
          <span className="mini-label">OFFLINE</span>
        </div>
      </aside>
      <main>
        <header className="topbar">
          <div className="crumb">
            工作空间 <ChevronRight size={13} />
            <strong>{NAV[page].name}</strong>
          </div>
          <div className="top-actions">
            <span className="local-pill">
              <i className="dot" />
              仅本机
            </span>
            <button
              className="icon-button"
              title="刷新配置"
              onClick={() =>
                act(async () => {
                  await reload();
                  notify("已刷新已发布配置");
                })
              }
            >
              <RefreshCw size={17} />
            </button>
          </div>
        </header>
        <div className="content">
          <div className="page-title">
            <div>
              <div className="eyebrow">MOUSE BEHAVIOR / LOCAL HARNESS</div>
              <h1>{NAV[page].name}</h1>
              <p>
                {
                  [
                    "从可信输入开始，为每一次分析保留来源。",
                    "把行为判据和分析方法，变成可追溯的版本。",
                    "让每一个判断，都经过明确的检查路径。",
                    "先演练流程，再为真实模型设定边界。",
                    "对未决保留未决，让结论有证据可查。",
                    "在交付之前，检查来源、范围与兼容性。",
                  ][page]
                }
              </p>
            </div>
            <span className="mode-pill">
              <FlaskConical size={15} />{" "}
              {project?.mode === "offline"
                ? "真实项目 · 离线登记"
                : "MOCK · 离线演练"}
            </span>
          </div>
          <div className="api-banner">
            <Unplug size={19} />
            <div>
              <strong>高级配置与离线演练</strong>
              <span>
                {" "}
                在这里维护行为、提示词和演练流程。上传与模型分析请点击“返回分析对话”。
              </span>
            </div>
            <button
              onClick={() => {
                setPage(5);
                notify("请查看正式分析所需的素材、判据与验证清单");
              }}
            >
              分析准备 <ArrowRight size={14} />
            </button>
          </div>
          <div className="project-strip">
            <FolderOpen size={17} />
            <label htmlFor="project-select">当前项目</label>
            <select
              id="project-select"
              disabled={busy}
              value={pid}
              onChange={(e) => setPid(e.target.value)}
            >
              <option value="">尚未创建项目</option>
              {projects.map((p) => (
                <option key={p.id} value={p.id}>
                  {p.name} · {p.mode === "mock" ? "演示" : "离线登记"}
                </option>
              ))}
            </select>
            <span className="muted">
              配置库为工作空间共享；任务冻结各自版本
            </span>
          </div>

          {page === 0 && (
            <>
              <div className="stats-grid">
                <div className="stat">
                  <span>输入轨迹帧</span>
                  <strong>
                    {report?.frame_count ?? "—"}
                    <small>帧</small>
                  </strong>
                  <p>{report ? "来自实际 JSON 解析" : "等待导入或载入样例"}</p>
                </div>
                <div className="stat">
                  <span>原始检测观测</span>
                  <strong>
                    {report?.observations ?? "—"}
                    <small>条</small>
                  </strong>
                  <p>原 track_id 不等于确认身份</p>
                </div>
                <div className="stat">
                  <span>对应原视频</span>
                  <strong className="text-status">
                    {report?.video_available ? "已登记 · 待解码" : "待提供"}
                  </strong>
                  <p>原帧与 PTS 映射尚未验证</p>
                </div>
                <div className="stat">
                  <span>本页演练的真实模型调用</span>
                  <strong>
                    0<small>次</small>
                  </strong>
                  <p>演练不调用模型；对话费用见对应运行</p>
                </div>
              </div>
              <div className="two-cols">
                <Card
                  title="创建分析项目"
                  subtitle="演示与真实素材登记使用独立项目"
                >
                  <label>
                    项目名称
                    <input
                      value={name}
                      maxLength={80}
                      onChange={(e) => setName(e.target.value)}
                      placeholder="例如：小鼠攻击行为试验"
                    />
                  </label>
                  <label>
                    项目用途
                    <select
                      value={mode}
                      onChange={(e) =>
                        setMode(e.target.value as "mock" | "offline")
                      }
                    >
                      <option value="mock">离线演示 · 可载入样例并演练</option>
                      <option value="offline">
                        真实素材登记 · 在对话中启动分析
                      </option>
                    </select>
                  </label>
                  <button
                    className="primary"
                    disabled={busy || !name.trim()}
                    onClick={create}
                  >
                    <Plus size={16} />
                    创建项目
                  </button>
                </Card>
                <Card
                  title="样例与流程验证"
                  subtitle="使用内置样例检查配置和任务操作"
                >
                  <div className="sample-intro">
                    <div className="sample-icon">
                      <Layers3 size={31} />
                    </div>
                    <div>
                      <strong>方案包内置轨迹样例</strong>
                      <p>
                        tracks.json + metadata.json + annotation.json
                        <br />
                        载入后可验证格式、修改提示词和运行离线演练。
                      </p>
                      <span className="tag amber-tag">
                        包内不含对应 clip.mp4
                      </span>
                    </div>
                  </div>
                  <button
                    disabled={busy || !pid || project?.mode !== "mock"}
                    onClick={() =>
                      act(async () => {
                        setReport(
                          await api<InputReport>(
                            `/projects/${pid}/sample`,
                            "POST",
                          ),
                        );
                        notify("样例结构已读取；未继承旧人工审核");
                      })
                    }
                  >
                    <FileJson size={16} />
                    载入方案样例
                  </button>
                  {!pid && <p className="muted">先在左侧创建一个演示项目。</p>}
                </Card>
              </div>
              <Card
                title="导入你的素材"
                subtitle="一组素材由原始视频、tracks.json 与 metadata.json 组成；所有选择与检查均在本机进行"
              >
                {project?.mode !== "offline" && (
                  <p className="muted" style={{ marginBottom: 16 }}>
                    演示项目只使用方案样例。导入自己的素材前，请创建或选择“真实素材登记”项目；该模式暂不执行分析。
                  </p>
                )}
                <InputUpload
                  key={pid}
                  projectId={pid}
                  disabled={!pid || busy || project?.mode !== "offline"}
                  onBusy={setBusy}
                  onImported={setReport}
                  notify={notify}
                />
                <details>
                  <summary>按本机绝对路径登记原视频与 JSON</summary>
                  <p className="muted">
                    每行一个完整路径，无需引号。请同时列出视频及匹配
                    JSON；视频只登记并计算哈希，大文件可能需要等待。
                  </p>
                  <textarea
                    rows={4}
                    value={paths}
                    onChange={(e) => setPaths(e.target.value)}
                    placeholder={
                      "D:\\实验\\clip.mp4\nD:\\实验\\tracks.json\nD:\\实验\\metadata.json"
                    }
                  />
                  <button
                    disabled={
                      !pid ||
                      busy ||
                      project?.mode !== "offline" ||
                      !paths.trim()
                    }
                    onClick={() =>
                      act(async () => {
                        setReport(
                          await api<InputReport>(
                            `/projects/${pid}/inputs`,
                            "POST",
                            {
                              paths: paths
                                .split(/\r?\n/)
                                .map((x) => x.trim())
                                .filter(Boolean),
                            },
                          ),
                        );
                        notify("素材已登记；解码与真实识别尚未验证");
                      })
                    }
                  >
                    <FolderOpen size={15} />
                    只读登记并预检
                  </button>
                </details>
              </Card>
              {report && (
                <Card
                  title="输入预检报告"
                  subtitle={
                    report.is_reference_sample
                      ? "方案样例 · 保留原始来源，旧审核不继承"
                      : "当前项目最近一次输入版本"
                  }
                  action={
                    <span
                      className={`tag ${report.valid ? "green-tag" : "amber-tag"}`}
                    >
                      {report.valid ? "JSON 结构通过" : "需要补充或修正"}
                    </span>
                  }
                >
                  <div className="input-report-summary">
                    <div>
                      <span>素材组成</span>
                      <strong>
                        {report.input_complete
                          ? "3 类文件齐全"
                          : "待补充原始素材"}
                      </strong>
                    </div>
                    <div>
                      <span>轨迹结构</span>
                      <strong>
                        {report.track_format === "yolo_pose"
                          ? "YOLO · 7 关键点"
                          : report.track_format === "legacy"
                            ? "方案样例格式"
                            : report.track_format === "mixed"
                              ? "混合轨迹格式"
                              : "待核验"}
                      </strong>
                    </div>
                    <div>
                      <span>视频来源配对</span>
                      <strong>
                        {report.video_binding_verified
                          ? "SHA-256 匹配"
                          : "尚未确认"}
                      </strong>
                    </div>
                    <div>
                      <span>解码与时间对齐</span>
                      <strong>
                        {report.media_verified ? "已验证" : "尚未验证"}
                      </strong>
                    </div>
                  </div>
                  <div className="file-list">
                    {report.files.map((f) => (
                      <div key={f.name}>
                        <FileJson size={20} />
                        <div>
                          <strong>{f.name}</strong>
                          <small>
                            SHA-256 {f.sha256.slice(0, 20)}… ·{" "}
                            {(f.bytes / 1024).toFixed(1)} KiB
                          </small>
                        </div>
                        <CheckCircle2 size={17} className="teal-text" />
                      </div>
                    ))}
                  </div>
                  {report.track_format === "yolo_pose" && (
                    <p className="identity-note">
                      visual_track_id
                      为视觉跟踪编号，不代表已确认的生物学身份。权重与来源信息按
                      metadata 原样登记；文件配对不等同于身份或行为识别通过。
                    </p>
                  )}
                  <div className="warning-list">
                    {report.warnings.map((w) => (
                      <p key={w}>
                        <Info size={15} />
                        {w}
                      </p>
                    ))}
                  </div>
                  <button onClick={() => setPage(1)}>
                    下一步：定义行为与提示词
                    <ArrowRight size={15} />
                  </button>
                </Card>
              )}
            </>
          )}

          {page === 1 && behavior && (
            <>
              <BehaviorLibrary
                presets={boot.behavior_presets || []}
                saved={boot.saved_behaviors || []}
                current={behavior.behavior_id}
                onApply={(value) => {
                  setBehavior(value);
                  notify(
                    value.display_name
                      ? `已载入${value.display_name}定义草案，请审阅后保存或发布`
                      : "已新建自定义行为，请填写类别 ID、名称、定义、参与数量和裁剪设置",
                  );
                  document
                    .getElementById("behavior-editor")
                    ?.scrollIntoView({ behavior: "smooth", block: "start" });
                }}
              />
              <div id="behavior-editor" className="editor-anchor" />
              <Card
                title="目标行为定义"
                subtitle="每个任务选择一个目标行为，包含全部相关参与者；发布后的版本会冻结进新任务快照"
                action={
                  <span className="tag green-tag">
                    v{boot.behavior.version}
                  </span>
                }
              >
                <div className="editor-summary">
                  <span>
                    正在编辑{" "}
                    <strong>
                      {behavior.display_name || "未命名自定义行为"}
                    </strong>
                  </span>
                  <span className="tag">判据待实验确认</span>
                </div>
                <div className="field-grid">
                  <label>
                    行为类别 ID
                    <input
                      value={behavior.behavior_id}
                      maxLength={80}
                      placeholder="例如 CustomContact"
                      onChange={(e) =>
                        setBehavior({
                          ...behavior,
                          behavior_id: e.target.value,
                        })
                      }
                    />
                  </label>
                  <label>
                    显示名称
                    <input
                      value={behavior.display_name}
                      maxLength={80}
                      placeholder="例如 接触探索"
                      onChange={(e) =>
                        setBehavior({
                          ...behavior,
                          display_name: e.target.value,
                        })
                      }
                    />
                  </label>
                </div>
                <label>
                  判定定义
                  <textarea
                    rows={3}
                    value={behavior.definition}
                    onChange={(e) =>
                      setBehavior({
                        ...behavior,
                        definition: e.target.value,
                        definition_status: "user_edited_unvalidated",
                      })
                    }
                  />
                </label>
                <div className="field-grid">
                  <label>
                    必要证据（每行一条）
                    <textarea
                      rows={3}
                      value={behavior.required_evidence.join("\n")}
                      onChange={(e) =>
                        setBehavior({
                          ...behavior,
                          required_evidence: e.target.value.split("\n"),
                        })
                      }
                    />
                  </label>
                  <label>
                    排除条件（每行一条）
                    <textarea
                      rows={3}
                      value={behavior.exclusions.join("\n")}
                      onChange={(e) =>
                        setBehavior({
                          ...behavior,
                          exclusions: e.target.value.split("\n"),
                        })
                      }
                    />
                  </label>
                  <label>
                    开始边界
                    <textarea
                      rows={2}
                      value={behavior.onset_rule}
                      onChange={(e) =>
                        setBehavior({ ...behavior, onset_rule: e.target.value })
                      }
                    />
                  </label>
                  <label>
                    结束边界
                    <textarea
                      rows={2}
                      value={behavior.offset_rule}
                      onChange={(e) =>
                        setBehavior({
                          ...behavior,
                          offset_rule: e.target.value,
                        })
                      }
                    />
                  </label>
                </div>
                <BehaviorParameters
                  behavior={behavior}
                  onChange={setBehavior}
                />
                <BehaviorPromptEditor
                  behavior={behavior}
                  defaults={boot.behavior_prompt_defaults || {}}
                  onChange={setBehavior}
                />
                <div className="threshold-note">
                  <Info size={16} />
                  <span>
                    行为持续时间、合并间隔、距离与群体数量条件需按实验方案标定。未设定的数值保持为空，不按
                    0 处理。
                  </span>
                </div>
                <VersionActions
                  kind="behavior"
                  id="default"
                  published={boot.behavior}
                  value={behavior}
                  onChange={setBehavior}
                  onPublished={reload}
                  notify={notify}
                />
              </Card>
              <fieldset disabled style={{ border: 0, padding: 0, margin: 0 }}>
                <Card
                  title="历史阶段模板（只读）"
                  subtitle="本次执行提示词请在对话页的 LangGraph 工作流中编辑；下方仅保留历史模板查阅"
                >
                  <div className="prompt-tabs">
                    {boot.prompts.map((p) => (
                      <button
                        key={p.entity_id}
                        className={promptId === p.entity_id ? "selected" : ""}
                        onClick={() => {
                          if (p.entity_id !== promptId) {
                            setPrompt(p.content);
                            setPromptId(p.entity_id);
                          }
                        }}
                      >
                        {PROMPT_NAMES[p.entity_id]}
                      </button>
                    ))}
                  </div>
                  <div className="prompt-layout">
                    <div>
                      <textarea
                        ref={promptRef}
                        aria-label="阶段提示词正文"
                        className="prompt-editor"
                        rows={18}
                        value={prompt}
                        onChange={(e) => setPrompt(e.target.value)}
                      />
                      <VersionActions
                        key={promptId}
                        kind="prompt"
                        id={promptId}
                        published={currentPrompt}
                        value={prompt}
                        onChange={setPrompt}
                        onPublished={reload}
                        notify={notify}
                      />
                    </div>
                    <aside className="variable-panel">
                      <h4>插入系统变量</h4>
                      <p>
                        行为定义可在下方实际预览；媒体与身份由后续真实任务提供。
                      </p>
                      {Object.entries(boot.variables).map(
                        ([key, description]) => (
                          <button
                            title={description}
                            key={key}
                            onClick={() => {
                              const pos =
                                promptRef.current?.selectionStart ??
                                prompt.length;
                              setPrompt(
                                (p) =>
                                  p.slice(0, pos) + `{{${key}}}` + p.slice(pos),
                              );
                              promptRef.current?.focus();
                            }}
                          >
                            {"{{ " + key + " }}"}
                          </button>
                        ),
                      )}
                    </aside>
                  </div>
                  <PromptPreview
                    behavior={behavior}
                    template={prompt}
                    stageId={promptId}
                    notify={notify}
                  />
                </Card>
              </fieldset>
            </>
          )}

          {page === 2 && (
            <fieldset disabled style={{ border: 0, padding: 0, margin: 0 }}>
              <p>
                历史演练图仅供查阅。可执行的流程请在对话页的 LangGraph
                工作流中指定。
              </p>
              <WorkflowEditor boot={boot} reload={reload} notify={notify} />
            </fieldset>
          )}

          {page === 3 && (
            <>
              <div className="two-cols">
                <Card
                  title="历史固定演练（已停用）"
                  subtitle="演练使用已发布配置；未发布的编辑不会影响任务"
                >
                  <div className="run-definition">
                    <div>
                      <span className="muted">目标行为</span>
                      <strong>
                        {boot.behavior.content.display_name}
                        <small>{boot.behavior.content.behavior_id}</small>
                      </strong>
                    </div>
                    <span className="tag">工作流 v{boot.workflow.version}</span>
                  </div>
                  <label>
                    模拟预算上限（USD，仅测试预算控制）
                    <input
                      type="number"
                      min="0.0001"
                      max="100"
                      step="0.001"
                      value={budget}
                      onChange={(e) => setBudget(e.target.value)}
                    />
                  </label>
                  <p className="muted">
                    每个模拟模型步骤记账 $0.001，整轮
                    $0.002；这不是模型报价，实际费用始终 $0。
                  </p>
                  <button
                    className="primary"
                    disabled={
                      busy ||
                      !pid ||
                      !report?.valid ||
                      project?.mode !== "mock" ||
                      !health?.worker_alive
                    }
                    onClick={run}
                  >
                    <Play size={16} />
                    启动离线演练
                  </button>
                  {!health?.worker_alive && (
                    <p className="amber-text">
                      Worker 尚未在线，请通过一键启动入口启动服务。
                    </p>
                  )}
                </Card>
                <Card
                  title="派发边界"
                  subtitle="后端控制状态，刷新页面不改变任务"
                >
                  <div className="check-row">
                    <Check size={16} />
                    API 真实派发关闭
                  </div>
                  <div className="check-row">
                    <Check size={16} />
                    任务冻结输入与配置版本
                  </div>
                  <div className="check-row">
                    <Check size={16} />
                    暂停、取消和账本持久化
                  </div>
                  <div className="check-row">
                    <Check size={16} />
                    未处理与预算暂停保留未决
                  </div>
                  <div className="info-box">
                    <Wallet size={18} />
                    <span>
                      真实已消费 $0.00
                      <br />
                      <small>模拟金额与供应商账单无关</small>
                    </span>
                  </div>
                </Card>
              </div>
              <Card
                title="任务监视器"
                subtitle="模拟身份 → 模拟行为 → 保留未决；不执行真实分析"
                action={
                  job && (
                    <span className="tag amber-tag">{states[job.state]}</span>
                  )
                }
              >
                {!job ? (
                  <Empty icon={<Activity size={30} />} title="还没有演练任务">
                    完成输入结构检查后，启动一次离线演练。
                  </Empty>
                ) : (
                  <>
                    <div className="job-select">
                      <select
                        aria-label="选择任务"
                        value={job.id}
                        onChange={(e) => setJobId(e.target.value)}
                      >
                        {jobs.map((j) => (
                          <option key={j.id} value={j.id}>
                            {time(j.created_at)} · {states[j.state]} ·{" "}
                            {j.id.slice(0, 8)}
                          </option>
                        ))}
                      </select>
                      <div className="editor-actions">
                        <button
                          disabled={
                            busy || !["queued", "running"].includes(job.state)
                          }
                          onClick={() => control("pause")}
                        >
                          <Pause size={14} />
                          暂停新派发
                        </button>
                        <button
                          disabled={busy || job.state !== "paused"}
                          onClick={() => control("resume")}
                        >
                          <Play size={14} />
                          继续
                        </button>
                        <button
                          disabled={
                            busy ||
                            ["cancelled", "completed_mock"].includes(job.state)
                          }
                          onClick={() => control("cancel")}
                        >
                          <Square size={14} />
                          取消
                        </button>
                      </div>
                    </div>
                    <div className="progress">
                      <i style={{ width: `${(job.step / 6) * 100}%` }} />
                    </div>
                    <div className="job-metrics">
                      <span>流程检查点 {job.step} / 6</span>
                      <span>
                        模拟记账 ${job.simulated_usd.toFixed(3)} / $
                        {job.snapshot.budget_usd}
                      </span>
                      <span>真实覆盖 0 秒</span>
                    </div>
                    {job.state === "budget_paused" && (
                      <div className="callout">
                        <Info size={18} />
                        <div>
                          <strong>模拟上限不足，旧任务保持未决</strong>
                          <p>
                            此任务预算和调用上限已冻结。请在上方调整设置并创建新演练；旧账本保留，不能直接继续。
                          </p>
                        </div>
                      </div>
                    )}
                    <div className="terminal">
                      <div className="terminal-head">
                        <Terminal size={14} />
                        离线 Worker 日志 <span>MOCK</span>
                      </div>
                      {logs.length ? (
                        logs.map((l) => (
                          <div className="log" key={l.seq}>
                            <time>
                              {new Date(l.created_at).toLocaleTimeString()}
                            </time>
                            <code>{l.node}</code>
                            <span>{l.message}</span>
                          </div>
                        ))
                      ) : (
                        <p>等待 Worker 获取任务…</p>
                      )}
                    </div>
                    <p className="muted">
                      任务快照：行为 v{job.snapshot.behavior.version} · 工作流 v
                      {job.snapshot.workflow.version} ·{" "}
                      {job.snapshot.prompts.length} 份提示词。任务 {job.id}
                    </p>
                  </>
                )}
              </Card>
            </>
          )}

          {page === 4 && (
            <>
              <div className="callout">
                <Info size={20} />
                <div>
                  <strong>尚无可供科研复核的结果</strong>
                  <p>
                    演练只验证软件操作路径。未处理、未知和预算暂停都不代表“未发生行为”。
                  </p>
                </div>
              </div>
              <div className="two-cols">
                <Card
                  title="原视频与证据"
                  subtitle="正式接入后显示连续视频、源帧和 ROI"
                >
                  <Empty
                    icon={<Video size={35} />}
                    title={
                      report?.video_available
                        ? "原视频已登记，证据播放器待接入"
                        : "尚未提供对应原视频"
                    }
                  >
                    片段工具可另行核验并裁剪帧段；框与七点叠加、身份版本和证据复核播放器仍待接入。
                  </Empty>
                </Card>
                <Card
                  title="事件账本"
                  subtitle="真实事件数量未计算；不把空结果当作阴性"
                >
                  <Empty
                    icon={<ClipboardCheck size={35} />}
                    title="等待真实模型分析"
                  >
                    当前没有真实身份或行为事件，也没有可提交人工确认的对象。
                  </Empty>
                </Card>
              </div>
              <Card title="这份结果需要哪些证据？">
                <div className="checklist">
                  {[
                    "匹配的原视频、轨迹与来源元数据",
                    "局部身份版本及当前证据确认",
                    "行为、角色和边界的证据引用",
                    "真实用户的审核动作及版本记录",
                  ].map((x, i) => (
                    <div key={x}>
                      <span>{i + 1}</span>
                      {x}
                      <span className="tag amber-tag">待接入</span>
                    </div>
                  ))}
                </div>
                <button onClick={() => setPage(0)}>
                  返回素材准备
                  <ArrowRight size={15} />
                </button>
              </Card>
            </>
          )}

          {page === 5 && (
            <>
              <ClipExport
                key={`${pid}-${report?.id || "none"}`}
                projectId={pid}
                offline={project?.mode === "offline"}
                report={report}
                behavior={boot.behavior.content}
                behaviorVersion={boot.behavior.version}
                notify={notify}
                onBusy={setBusy}
              />
              <CloudFileStatus notify={notify} />
              <div className="two-cols">
                <Card
                  title="自动分析结果导出 · 待接入"
                  subtitle="上方工具可生成待复核材料；确认过的行为结果还需要身份、行为证据和人工复核"
                >
                  <button
                    disabled={!pid || busy}
                    onClick={() =>
                      act(async () => {
                        setPreflight(
                          await api(`/projects/${pid}/export/preflight`),
                        );
                        notify("预检完成，正式导出条件尚未满足");
                      })
                    }
                  >
                    <ShieldCheck size={16} />
                    执行导出预检
                  </button>
                  {preflight ? (
                    <div className="warning-list">
                      {preflight.blockers.map((b) => (
                        <p key={b}>
                          <Info size={15} />
                          {b}
                        </p>
                      ))}
                    </div>
                  ) : (
                    <p className="muted">
                      自动分析结果尚未生成。手动材料包请使用上方四文件工具，审核状态会明确保留。
                    </p>
                  )}
                  <button disabled title="尚无可导出的真实事件">
                    <Download size={15} />
                    自动结果导出 · 待接入
                  </button>
                </Card>
                <Card
                  title="本地交付与排错"
                  subtitle="配置快照可以复用，诊断包默认排除原视频、源路径和提示词正文"
                >
                  <div className="download-row">
                    <FileJson size={23} />
                    <div>
                      <strong>配置快照</strong>
                      <p>项目、已发布行为、Prompt 和工作流版本</p>
                    </div>
                    <button
                      disabled={!pid || busy}
                      onClick={() =>
                        act(() =>
                          download(
                            `/projects/${pid}/snapshot`,
                            "harness-config.json",
                          ),
                        )
                      }
                    >
                      下载
                    </button>
                  </div>
                  <div className="download-row">
                    <Settings2 size={23} />
                    <div>
                      <strong>脱敏诊断包</strong>
                      <p>服务状态与离线任务摘要，不包含凭据</p>
                    </div>
                    <button
                      disabled={!pid || busy}
                      onClick={() =>
                        act(() =>
                          download(
                            `/projects/${pid}/diagnostics`,
                            "harness-diagnostics.zip",
                            "POST",
                          ),
                        )
                      }
                    >
                      下载
                    </button>
                  </div>
                </Card>
              </div>
              <Card
                title="下一阶段需要你准备的内容"
                subtitle="现在无需提供 Key；准备素材不会触发模型调用"
              >
                <div className="checklist">
                  {[
                    [
                      "对应原视频和推理文件",
                      "同一段素材的原视频、tracks.json、metadata.json；annotation.json 可选。",
                    ],
                    [
                      "确认目标行为判据",
                      "在“行为与提示词”浏览行为规范库，确认必要证据、排除条件、参与者及起止边界后发布版本。",
                    ],
                    [
                      "正式分析范围与预算",
                      "检查上方视频文件接口状态，确认需要上传的片段范围和小额试跑预算；请勿在聊天中粘贴密钥。",
                    ],
                    [
                      "兼容输出的接收程序",
                      "如需送回旧程序，提供实际读取代码或契约，确认审核状态、角色和范围字段。",
                    ],
                  ].map(([title, description], i) => (
                    <div key={title}>
                      <span>{i + 1}</span>
                      <section>
                        <strong>{title}</strong>
                        <p>{description}</p>
                      </section>
                    </div>
                  ))}
                </div>
              </Card>
              <Card
                title="本机环境状态"
                subtitle="依赖可用不等于真实媒体或模型已验证"
              >
                <div className="environment-grid">
                  {[
                    ["FastAPI / SQLite", health ? "在线" : "未连接"],
                    ["离线 Worker", health?.worker_alive ? "在线" : "未启动"],
                    [
                      "FFmpeg / ffprobe",
                      health?.ffmpeg && health?.ffprobe
                        ? "本地裁剪工具就绪"
                        : "未发现 · 媒体模块待接入",
                    ],
                    ["视频文件调用", "独立验证记录见上方"],
                    ["自动身份与行为分析", "尚未启用"],
                    ["Ubuntu 验证", "尚未实测"],
                  ].map(([k, v]) => (
                    <div key={k}>
                      <span>{k}</span>
                      <strong>{v}</strong>
                    </div>
                  ))}
                </div>
              </Card>
            </>
          )}
          <footer>
            Mouse Harness · 小鼠行为研究工作台{" "}
            <span>来源可查 · 版本可溯 · 证据先行</span>
          </footer>
        </div>
      </main>
      {toast && (
        <div
          className={`toast ${toast.error ? "error" : ""}`}
          role={toast.error ? "alert" : "status"}
        >
          {toast.error ? <Info size={19} /> : <CheckCircle2 size={19} />}
          <span>{toast.text}</span>
          <button aria-label="关闭提示" onClick={() => setToast(null)}>
            <X size={16} />
          </button>
        </div>
      )}
      {busy && (
        <div className="busy-indicator">
          <LoaderCircle className="spin" size={16} />
          正在处理本地操作…
        </div>
      )}
    </div>
  );
}

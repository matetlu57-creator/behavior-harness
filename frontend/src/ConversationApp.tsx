import {
  lazy,
  Suspense,
  useCallback,
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
} from "react";
import {
  ArrowUp,
  CheckCircle2,
  ChevronDown,
  CircleAlert,
  CircleHelp,
  Download,
  FileJson,
  Files,
  HardDrive,
  LoaderCircle,
  Menu,
  MessageSquare,
  Paperclip,
  Plus,
  RefreshCw,
  Search,
  Settings2,
  ShieldCheck,
  Square,
  Video,
  Workflow,
  X,
} from "lucide-react";
import { api, download, isAbortError } from "./api";
import { DeliveryArchivePanel } from "./DeliveryArchivePanel";
import { AutonomousAgentPanel } from "./AutonomousAgentPanel";
import type { InputReport } from "./types";
import type { ProviderFailure } from "./graph-types";
import "./conversation.css";
import { AnalysisStart, HarnessMark } from "./AnalysisStart";
import {
  HarnessSystemPrompts,
  type SystemPromptPack,
} from "./HarnessSystemPrompts";

const GraphWorkspace = lazy(async () => ({
  default: (await import("./GraphWorkspace")).GraphWorkspace,
}));
const BatchWorkspace = lazy(async () => ({
  default: (await import("./BatchWorkspace")).BatchWorkspace,
}));

type ConversationSummary = {
  id: string;
  title: string;
  project_id: string;
  created_at: string;
  updated_at: string;
};
type Message = {
  id: string;
  role: "user" | "assistant";
  content: string;
  created_at: string;
  request_id?: string;
  metadata?: Record<string, unknown>;
};
type Plan = {
  id: string;
  identity_policy?: "repair" | "preserve_visual_ids";
  input_id: string;
  behavior_names: string[];
  source_start_seconds: number;
  source_end_seconds: number;
  chunk_count: number;
  sampling_fps: number | null;
  preflight_sampling_fps?: number;
  provider_profile?: {
    api_version: string;
    media_processing: string;
    model: string;
  };
  tracking_max_frames: number;
  workflow?: { version: string; limits: { calls_per_chunk: number } };
  system_prompts?: SystemPromptPack;
  max_generation_calls?: number | null;
  execution_policy?: "completion_driven_v1";
  status: "ready" | "needs_input";
  summary: string;
  upload_destination: string;
  default_budget_usd: number;
  created_at: string;
  behaviors: {
    content: {
      display_name: string;
      definition: string;
      participant_count?: { min: number | null; max: number | null };
      min_duration_s?: number | null;
      clip_duration_s?: number | null;
      behavior_prompts?: { detect: string; refine: string };
    };
  }[];
};
type Artifact = {
  id: string;
  behavior_name: string;
  behavior_id: string;
  start_seconds: number;
  end_seconds: number;
  duration_seconds: number;
  preview_url: string;
  download_url: string;
  status: string;
  execution_mode?: string;
  summary: string;
};
type Run = {
  id: string;
  plan_id?: string;
  request_id?: string;
  execution_mode?: string;
  budget_policy?: "capped" | "unbounded_user_authorized";
  recovery_url?: string;
  workflow_version?: string;
  execution_policy?: "completion_driven_v1";
  workflow_trace_url?: string;
  identity_revisions?: number;
  tool_invocations?: number;
  stage_checkpoints?: {
    chunk_no: number;
    stage: string;
    state: string;
    created_at: string;
  }[];
  state: string;
  phase_label: string;
  analysis_progress?: {
    reviewed_until_seconds: number;
    requested_seconds: number;
    candidate_count: number;
    refined_count: number;
    pending_count?: number;
    qualified_count?: number;
  };
  provider_calls: number;
  estimated_cost_usd: number | null;
  reserved_usd: number;
  coverage_seconds: number;
  requested_seconds: number;
  error_message?: string;
  error_type?: string;
  provider_failure?: ProviderFailure;
  artifacts: Artifact[];
  provider_profile?: {
    api_version: string;
    media_processing: string;
    model: string;
  } | null;
  behavior_coverage?: {
    behavior_id: string;
    behavior_name: string;
    decisions: string[];
    notes: string[];
  }[];
};
type Conversation = ConversationSummary & {
  input: InputReport | null;
  messages: Message[];
  plans: Plan[];
  runs: Run[];
};
type PendingRequest = {
  conversation_id: string;
  request_id: string;
  kind: "message" | "run";
  text?: string;
  plan_id?: string;
  budget_usd?: number;
  file_signature?: string;
};
type UploadProgress = { percent: number | null; loaded: number; total: number };

const CURRENT_KEY = "mouse-harness-conversation-v1";
const PENDING_KEY = "mouse-harness-pending-conversation-requests-v1";
const TERMINAL_STATES = new Set([
  "completed",
  "budget_paused",
  "outcome_unknown",
  "failed",
  "cancelled",
  "interrupted",
  "blocked_unknown_scope",
]);
const WAIT_HUMAN_STATES = new Set([
  "awaiting_confirmation",
  "awaiting_human_review",
]);
const STATE_LABELS: Record<string, string> = {
  queued: "等待分析",
  validating: "检查输入",
  preparing: "准备分析片段",
  uploading: "上传已授权的片段",
  analyzing: "分析中",
  exporting: "整理候选片段",
  completed: "本次分析已结束",
  budget_paused: "达到预算，分析已暂停",
  outcome_unknown: "模型请求结果尚未确认",
  failed: "本次分析未完成",
  cancelled: "已停止后续分析",
  interrupted: "分析已中断",
  blocked_unknown_scope: "同范围的原请求待核对，当前分析已阻断",
};
const STAGE_LABELS: Record<string, string> = {
  identity_repair: "身份修正",
  identity_review: "独立身份复核",
  identity_commit: "身份版本提交",
  behavior_detect: "行为识别",
  event_refine: "裁剪精查",
  identity_guard: "新增证据与身份核验",
  export_files: "四文件导出",
  workflow: "本轮流程",
};
const CHECKPOINT_LABELS: Record<string, string> = {
  started: "开始",
  validated: "校验通过",
  committed: "已提交",
  published: "已导出",
  invalidated: "旧结果失效，返回身份阶段",
  invalidated_new_evidence: "补证后重新核验身份",
  skipped_no_candidates: "没有候选，无需精查",
  completed: "流程结束",
  failed: "未完整完成",
  budget_paused: "达到预算或调用上限",
  cancelled: "已停止",
  outcome_unknown: "请求或费用未知",
};
const COVERAGE_LABELS: Record<string, string> = {
  candidates: "有待复核候选",
  no_event_observed: "已采样证据未见候选",
  unresolved: "未决",
  needs_evidence: "需补充证据",
  identity_issue: "身份关联待核对",
};
const RUN_NOTES: Record<string, string> = {
  budget_paused:
    "未继续派发模型请求。未覆盖的区间仍待分析，不能判定为没有目标行为。",
  outcome_unknown:
    "已发送的请求可能仍在云端完成。费用与结果待核对，不会自动重试该请求。",
  failed: "请查看具体原因。失败或未处理的区间没有形成行为结论。",
  cancelled: "已停止后续派发；已发送的模型请求仍可能完成并产生费用。",
  interrupted: "本次运行未完整结束。请结合覆盖范围判断已有候选片段。",
  blocked_unknown_scope:
    "本次运行没有派发新的模型请求。同一素材与分析范围的原请求结果仍待核对，请先完成原请求的结果与费用核对。",
};

function readStored(key: string) {
  try {
    return localStorage.getItem(key);
  } catch {
    return null;
  }
}
function writeStored(key: string, value: string) {
  try {
    localStorage.setItem(key, value);
  } catch {
    // The conversation remains on the server if browser storage is unavailable.
  }
}
function readPending(): Record<string, PendingRequest> {
  try {
    const value: unknown = JSON.parse(readStored(PENDING_KEY) || "{}");
    if (!value || typeof value !== "object" || Array.isArray(value)) return {};
    return Object.fromEntries(
      Object.entries(value).filter(([id, request]) => {
        if (!request || typeof request !== "object") return false;
        const item = request as PendingRequest;
        return (
          item.conversation_id === id &&
          typeof item.request_id === "string" &&
          ((item.kind === "message" && typeof item.text === "string") ||
            (item.kind === "run" &&
              typeof item.plan_id === "string" &&
              typeof item.budget_usd === "number"))
        );
      }),
    ) as Record<string, PendingRequest>;
  } catch {
    return {};
  }
}
function messageError(error: unknown) {
  return error instanceof Error
    ? error.message
    : "请求未完成，请检查本地服务。";
}
function fileSize(bytes: number) {
  if (bytes >= 1024 ** 3) return `${(bytes / 1024 ** 3).toFixed(2)} GiB`;
  return `${(bytes / 1024 ** 2).toFixed(2)} MiB`;
}
function fileSignature(files: File[]) {
  return files
    .map((file) => `${file.name}:${file.size}:${file.lastModified}`)
    .sort()
    .join("|");
}
function isVideo(name: string) {
  return /\.(mp4|avi|mkv|mov)$/i.test(name);
}
function seconds(value: number) {
  if (!Number.isFinite(value)) return "—";
  const tenths = Math.max(0, Math.round(value * 10));
  const whole = Math.floor(tenths / 10);
  const hours = Math.floor(whole / 3600);
  const minutes = Math.floor((whole % 3600) / 60);
  const remaining = whole % 60;
  return `${hours ? `${hours}:` : ""}${String(minutes).padStart(2, "0")}:${String(remaining).padStart(2, "0")}${tenths % 10 ? `.${tenths % 10}` : ""}`;
}
function money(value: number) {
  return `$${value.toFixed(value < 0.01 && value > 0 ? 4 : 2)}`;
}
function dateLabel(value: string) {
  const date = new Date(value);
  return Number.isNaN(date.getTime())
    ? ""
    : date.toLocaleDateString("zh-CN", { month: "short", day: "numeric" });
}
function mediaUrl(path: string) {
  if (path.startsWith("/api/v1/")) return path;
  if (path.startsWith("/") && !path.startsWith("//")) return `/api/v1${path}`;
  return undefined;
}
function downloadPath(path: string) {
  if (path.startsWith("/api/v1/")) return path.slice("/api/v1".length);
  if (path.startsWith("/") && !path.startsWith("//")) return path;
  throw new Error("文件下载地址无效，请刷新对话后重试。");
}
function summaryOf(conversation: Conversation): ConversationSummary {
  const { id, title, project_id, created_at, updated_at } = conversation;
  return { id, title, project_id, created_at, updated_at };
}

export function ConversationApp({
  onOpenAdvanced,
}: {
  onOpenAdvanced: () => void;
}) {
  const [workflowOpen, setWorkflowOpen] = useState(false);
  const [batchOpen, setBatchOpen] = useState(false);
  const [conversations, setConversations] = useState<ConversationSummary[]>([]);
  const [currentId, setCurrentId] = useState("");
  const [conversation, setConversation] = useState<Conversation | null>(null);
  const [indexLoading, setIndexLoading] = useState(true);
  const [loading, setLoading] = useState(false);
  const [busy, setBusy] = useState("");
  const [error, setError] = useState("");
  const [pollError, setPollError] = useState("");
  const [draft, setDraft] = useState("");
  const [files, setFiles] = useState<File[]>([]);
  const [uploadProgress, setUploadProgress] = useState<UploadProgress | null>(
    null,
  );
  const [pending, setPending] = useState(readPending);
  const [sidebarOpen, setSidebarOpen] = useState(false);
  const [downloading, setDownloading] = useState("");
  const [stopping, setStopping] = useState("");
  const fileInput = useRef<HTMLInputElement>(null);
  const composer = useRef<HTMLTextAreaElement>(null);
  const scrollArea = useRef<HTMLDivElement>(null);
  const atBottom = useRef(true);
  const panelWasOpen = useRef(false);
  const guide = useRef<HTMLDialogElement>(null);
  const [search, setSearch] = useState("");
  const filtered = conversations.filter((item) =>
    (item.title || "新对话")
      .toLocaleLowerCase()
      .includes(search.trim().toLocaleLowerCase()),
  );
  const starting =
    !loading &&
    !indexLoading &&
    !conversation?.messages.length &&
    !conversation?.input &&
    !conversation?.runs.length;
  const panelOpen = workflowOpen || batchOpen;
  const currentIdRef = useRef("");
  const conversationRef = useRef<Conversation | null>(null);
  const busyRef = useRef(false);
  const mounted = useRef(true);
  const revision = useRef(0);
  const loadSequence = useRef(0);
  const uploadRequest = useRef<XMLHttpRequest | null>(null);
  const uploadedInput = useRef<{
    signature: string;
    input_id: string;
    conversation_id: string;
  } | null>(null);
  const pendingRef = useRef(pending);
  currentIdRef.current = currentId;
  conversationRef.current = conversation;
  useLayoutEffect(() => {
    const area = scrollArea.current;
    if (area && (panelOpen || panelWasOpen.current || starting)) {
      atBottom.current = !panelOpen && !starting;
      area.scrollTop = panelOpen || starting ? 0 : area.scrollHeight;
    }
    panelWasOpen.current = panelOpen;
  }, [workflowOpen, batchOpen, currentId, starting, panelOpen]);

  const closePanels = () => {
    setWorkflowOpen(false);
    setBatchOpen(false);
    setSidebarOpen(false);
  };

  const savePending = useCallback(
    (id: string, request: PendingRequest | null) => {
      const next = { ...pendingRef.current };
      if (request) next[id] = request;
      else delete next[id];
      pendingRef.current = next;
      writeStored(PENDING_KEY, JSON.stringify(next));
      setPending(next);
    },
    [],
  );

  const applyConversation = useCallback(
    (value: Conversation) => {
      if (!mounted.current) return;
      setConversations((old) =>
        [summaryOf(value), ...old.filter((item) => item.id !== value.id)].sort(
          (a, b) => b.updated_at.localeCompare(a.updated_at),
        ),
      );
      if (currentIdRef.current === value.id) {
        conversationRef.current = value;
        setConversation(value);
        setPollError("");
      }
      const request = pendingRef.current[value.id];
      if (request) {
        const resolved =
          request.kind === "message"
            ? value.messages.some(
                (message) =>
                  message.request_id === request.request_id ||
                  message.metadata?.request_id === request.request_id,
              )
            : value.runs.some((run) => run.request_id === request.request_id);
        if (resolved) {
          savePending(value.id, null);
          if (currentIdRef.current === value.id) {
            setError("");
            if (request.kind === "message") {
              setDraft((old) =>
                old.trim() === request.text?.trim() ? "" : old,
              );
              setFiles((old) =>
                fileSignature(old) === request.file_signature ? [] : old,
              );
              if (uploadedInput.current?.conversation_id === value.id)
                uploadedInput.current = null;
            }
          }
        }
      }
    },
    [savePending],
  );

  const refresh = useCallback(
    async (id: string, signal?: AbortSignal) => {
      const seq = ++loadSequence.current;
      const startingRevision = revision.current;
      const value = await api<Conversation>(
        `/conversations/${encodeURIComponent(id)}`,
        "GET",
        undefined,
        { signal },
      );
      if (
        seq === loadSequence.current &&
        startingRevision === revision.current
      ) {
        applyConversation(value);
      }
      return value;
    },
    [applyConversation],
  );

  useEffect(() => {
    mounted.current = true;
    let active = true;
    const controller = new AbortController();
    api<ConversationSummary[]>("/conversations", "GET", undefined, {
      signal: controller.signal,
    })
      .then((items) => {
        if (!active) return;
        setConversations(items);
        const remembered = readStored(CURRENT_KEY);
        const id = items.some((item) => item.id === remembered)
          ? remembered!
          : items[0]?.id || "";
        currentIdRef.current = id;
        setCurrentId(id);
      })
      .catch((failure) => {
        if (active && !isAbortError(failure)) setError(messageError(failure));
      })
      .finally(() => {
        if (active) setIndexLoading(false);
      });
    return () => {
      active = false;
      mounted.current = false;
      controller.abort();
      uploadRequest.current?.abort();
    };
  }, []);

  useEffect(() => {
    if (!currentId) return;
    writeStored(CURRENT_KEY, currentId);
    setError("");
    setPollError("");
    setLoading(true);
    if (conversationRef.current?.id !== currentId) setConversation(null);
    atBottom.current = true;
    let active = true;
    const controller = new AbortController();
    refresh(currentId, controller.signal)
      .catch((failure) => {
        if (active && !isAbortError(failure)) setError(messageError(failure));
      })
      .finally(() => {
        if (active) setLoading(false);
      });
    return () => {
      active = false;
      controller.abort();
    };
  }, [currentId, refresh]);

  const hasPollingRun = !!conversation?.runs.some(
    (run) =>
      !TERMINAL_STATES.has(run.state) && !WAIT_HUMAN_STATES.has(run.state),
  );
  useEffect(() => {
    if (!currentId || !hasPollingRun) return;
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
        if (!busyRef.current)
          await refresh(currentId, currentController.signal);
      } catch (failure) {
        if (active && !isAbortError(failure))
          setPollError(`运行状态暂未更新：${messageError(failure)}`);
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
    schedule();
    return () => {
      active = false;
      document.removeEventListener("visibilitychange", onVisibilityChange);
      clearTimer();
      controller?.abort();
    };
  }, [currentId, hasPollingRun, refresh]);

  useEffect(() => {
    if (!starting && !panelOpen && atBottom.current && scrollArea.current) {
      scrollArea.current.scrollTop = scrollArea.current.scrollHeight;
    }
  }, [conversation, busy, uploadProgress, error, starting, panelOpen]);

  useEffect(() => {
    if (!composer.current || panelOpen) return;
    composer.current.style.height = "auto";
    composer.current.style.height = `${Math.min(composer.current.scrollHeight, 180)}px`;
  }, [draft, panelOpen]);

  const currentPending = pending[currentId];
  const latestReadyPlan = conversation?.plans
    .filter((plan) => plan.status === "ready")
    .at(-1);
  const actionablePlan =
    latestReadyPlan &&
    latestReadyPlan.input_id === conversation?.input?.id &&
    !conversation?.runs.some((run) => run.plan_id === latestReadyPlan.id)
      ? latestReadyPlan
      : undefined;
  const locked = !!busy || loading || indexLoading;

  async function withAction(label: string, action: () => Promise<void>) {
    if (busyRef.current) return;
    busyRef.current = true;
    revision.current += 1;
    setBusy(label);
    setError("");
    try {
      await action();
    } catch (failure) {
      if (mounted.current) setError(messageError(failure));
    } finally {
      busyRef.current = false;
      revision.current += 1;
      if (mounted.current) setBusy("");
    }
  }

  async function ensureConversation() {
    if (currentIdRef.current) {
      if (conversationRef.current?.id === currentIdRef.current)
        return conversationRef.current;
      return refresh(currentIdRef.current);
    }
    const created = await api<ConversationSummary>(
      "/conversations",
      "POST",
      {},
    );
    const value: Conversation = {
      ...created,
      input: null,
      messages: [],
      plans: [],
      runs: [],
    };
    currentIdRef.current = created.id;
    conversationRef.current = value;
    writeStored(CURRENT_KEY, created.id);
    setCurrentId(created.id);
    applyConversation(value);
    return value;
  }

  async function newConversation() {
    if (locked) return;
    await withAction("正在创建对话", async () => {
      const created = await api<ConversationSummary>(
        "/conversations",
        "POST",
        {},
      );
      currentIdRef.current = created.id;
      writeStored(CURRENT_KEY, created.id);
      setCurrentId(created.id);
      applyConversation({
        ...created,
        input: null,
        messages: [],
        plans: [],
        runs: [],
      });
      setDraft("");
      setFiles([]);
      uploadedInput.current = null;
      closePanels();
      setSearch("");
    });
  }

  function chooseFiles(selected: FileList | null) {
    if (!selected || locked || currentPending) return;
    const accepted: File[] = [];
    const rejected: string[] = [];
    for (const file of Array.from(selected)) {
      const video = isVideo(file.name);
      const allowed =
        video ||
        ["tracks.json", "metadata.json", "annotation.json"].includes(file.name);
      const limit =
        (video ? 8192 : file.name === "tracks.json" ? 256 : 32) * 1024 ** 2;
      if (!allowed || file.size === 0 || file.size > limit)
        rejected.push(file.name);
      else accepted.push(file);
    }
    setFiles((old) => {
      const byName = new Map(old.map((file) => [file.name, file]));
      accepted.forEach((file) => byName.set(file.name, file));
      return Array.from(byName.values());
    });
    setError(
      rejected.length
        ? `以下文件名称、类型或大小不符合要求：${rejected.join("、")}`
        : "",
    );
  }

  async function uploadFiles(projectId: string, selectedFiles: File[]) {
    const request = new XMLHttpRequest();
    uploadRequest.current = request;
    setUploadProgress({
      percent: 0,
      loaded: 0,
      total: selectedFiles.reduce((sum, file) => sum + file.size, 0),
    });
    const data = new FormData();
    selectedFiles.forEach((file) => data.append("files", file));
    try {
      return await new Promise<InputReport>((resolve, reject) => {
        request.open(
          "POST",
          `/api/v1/projects/${encodeURIComponent(projectId)}/upload`,
        );
        request.upload.onprogress = (event) => {
          if (mounted.current)
            setUploadProgress({
              percent: event.lengthComputable
                ? Math.round((event.loaded / event.total) * 100)
                : null,
              loaded: event.loaded,
              total: event.total,
            });
        };
        request.onload = () => {
          try {
            const body = JSON.parse(request.responseText);
            if (
              request.status >= 200 &&
              request.status < 300 &&
              typeof body.id === "string"
            )
              resolve(body);
            else
              reject(
                new Error(body.message || `本地导入未完成 (${request.status})`),
              );
          } catch {
            reject(
              new Error(
                "本地导入结果未确认，请刷新对话核对素材。未自动重新上传。",
              ),
            );
          }
        };
        request.onerror = () =>
          reject(
            new Error(
              "本地上传连接中断，未确认导入是否完成。文件仍保留在输入框中；请先刷新核对。",
            ),
          );
        request.onabort = () =>
          reject(
            new Error(
              "已停止本地上传。若文件已传输完成，后台登记仍可能完成；请先刷新核对。",
            ),
          );
        request.send(data);
      });
    } finally {
      uploadRequest.current = null;
      if (mounted.current) setUploadProgress(null);
    }
  }

  async function send() {
    if (locked || currentPending || (!draft.trim() && !files.length)) return;
    const text = draft.trim();
    const selectedFiles = [...files];
    if (
      selectedFiles.length &&
      (selectedFiles.filter((file) => isVideo(file.name)).length !== 1 ||
        !selectedFiles.some((file) => file.name === "tracks.json") ||
        !selectedFiles.some((file) => file.name === "metadata.json"))
    ) {
      setError(
        "请一起选择一个原视频、tracks.json 和 metadata.json。可分次选择文件，annotation.json 为可选附件。",
      );
      return;
    }
    await withAction(
      selectedFiles.length ? "正在导入本地素材" : "正在保存消息",
      async () => {
        const active = await ensureConversation();
        const signature = fileSignature(selectedFiles);
        if (selectedFiles.length) {
          let inputId =
            uploadedInput.current?.conversation_id === active.id &&
            uploadedInput.current.signature === signature
              ? uploadedInput.current.input_id
              : "";
          if (!inputId) {
            const report = await uploadFiles(active.project_id, selectedFiles);
            inputId = report.id;
            uploadedInput.current = {
              signature,
              input_id: inputId,
              conversation_id: active.id,
            };
          }
          setBusy("正在将素材加入对话");
          const attached = await api<Conversation>(
            `/conversations/${encodeURIComponent(active.id)}/attachments`,
            "POST",
            { input_id: inputId },
          );
          applyConversation(attached);
        }
        if (text) {
          const request: PendingRequest = {
            conversation_id: active.id,
            request_id: crypto.randomUUID(),
            kind: "message",
            text,
            file_signature: signature,
          };
          savePending(active.id, request);
          setBusy("正在保存消息并准备分析计划");
          const updated = await api<Conversation>(
            `/conversations/${encodeURIComponent(active.id)}/messages`,
            "POST",
            { text, request_id: request.request_id },
          );
          applyConversation(updated);
          savePending(active.id, null);
        }
        setDraft("");
        setFiles([]);
        uploadedInput.current = null;
        atBottom.current = true;
      },
    );
  }

  async function retryPending() {
    if (!currentPending || locked) return;
    const request = currentPending;
    await withAction("正在核对原请求", async () => {
      const fresh = await refresh(request.conversation_id);
      if (request.kind === "run") {
        if (fresh.runs.some((item) => item.request_id === request.request_id))
          savePending(request.conversation_id, null);
        else
          setError(
            "当前为离线迁移验收，云端运行请求已暂停；可以保留记录或放弃本地重发。",
          );
        return;
      }
      const found = fresh.messages.some(
        (item) =>
          item.request_id === request.request_id ||
          item.metadata?.request_id === request.request_id,
      );
      if (!found) {
        const updated = await api<Conversation>(
          `/conversations/${encodeURIComponent(request.conversation_id)}/messages`,
          "POST",
          { text: request.text, request_id: request.request_id },
        );
        applyConversation(updated);
      }
      savePending(request.conversation_id, null);
      setDraft("");
      setFiles([]);
      uploadedInput.current = null;
      await refresh(request.conversation_id);
    });
  }

  async function stopRun(run: Run) {
    if (locked || stopping || !conversation) return;
    setStopping(run.id);
    await withAction("正在停止后续派发", async () => {
      const updated = await api<Run>(
        `/conversations/${encodeURIComponent(conversation.id)}/runs/${encodeURIComponent(run.id)}/cancel`,
        "POST",
        {},
      );
      const current = conversationRef.current;
      if (current?.id === conversation.id)
        applyConversation({
          ...current,
          runs: current.runs.map((item) =>
            item.id === updated.id ? updated : item,
          ),
        });
      await refresh(conversation.id);
    });
    setStopping("");
  }

  async function downloadArtifact(artifact: Artifact) {
    if (downloading) return;
    setDownloading(artifact.id);
    setError("");
    try {
      const name = artifact.behavior_id.replace(
        /[^a-zA-Z0-9_\-\u4e00-\u9fff]/g,
        "_",
      );
      await download(
        downloadPath(artifact.download_url),
        `${name}_${artifact.start_seconds}_${artifact.end_seconds}_四文件.zip`,
      );
    } catch (failure) {
      setError(messageError(failure));
    } finally {
      if (mounted.current) setDownloading("");
    }
  }

  async function recoverFiles(run: Run) {
    if (locked || !conversation || !run.recovery_url) return;
    const id = conversation.id;
    const recoveryUrl = run.recovery_url;
    await withAction("正在恢复已生成文件", async () => {
      await api<unknown>(downloadPath(recoveryUrl), "POST", {});
      await refresh(id);
    });
  }

  function renderPlan(plan: Plan) {
    return (
      <section
        className="conversation-plan"
        aria-label="待确认的分析计划"
        key={plan.id}
      >
        <div className="conversation-plan-heading">
          <ShieldCheck size={19} />
          <strong>确认本次分析</strong>
        </div>
        <p className="conversation-text">{plan.summary}</p>
        <dl>
          <div>
            <dt>目标行为</dt>
            <dd>{plan.behavior_names.join("、")}</dd>
          </div>
          <div>
            <dt>视频范围</dt>
            <dd>
              {seconds(plan.source_start_seconds)} –{" "}
              {seconds(plan.source_end_seconds)}
              <span> · {plan.chunk_count} 个分析区间</span>
            </dd>
          </div>
          <div>
            <dt>上传至</dt>
            <dd className="conversation-destination">
              {plan.upload_destination}
            </dd>
          </div>
          <div>
            <dt>模型接口</dt>
            <dd>
              {plan.provider_profile
                ? `${plan.provider_profile.api_version} · ${plan.provider_profile.media_processing}`
                : "历史计划：需要重新发送要求并核对配置"}
            </dd>
          </div>
          <div>
            <dt>证据采样</dt>
            <dd>
              {plan.provider_profile?.media_processing === "AGENTIC"
                ? "视频由模型动态定位与取帧（非固定FPS）"
                : `视频 ${plan.sampling_fps} FPS`}{" "}
              · 每块轨迹抽样不超过 {plan.tracking_max_frames ?? 64}{" "}
              帧；导出保留完整对应轨迹
            </dd>
          </div>
        </dl>
        {plan.execution_policy === "completion_driven_v1" ? (
          <p>
            按检索范围与候选精查完成条件继续，不设固定生成和工具调用次数；候选分批返回、逐项精查，每次模型请求单独记录耗时、token及费用，输出后等待人工审核。
          </p>
        ) : (
          plan.workflow && (
            <p>
              {plan.identity_policy === "preserve_visual_ids"
                ? "执行提示词识别与裁剪流程：有候选时每块通常2次生成，无候选时1次；含工具续接与补证最多"
                : "历史身份优先流程：每块通常3–4次生成，含工具续接与补证最多"}
              {plan.workflow.limits.calls_per_chunk}次；本轮最多
              {plan.max_generation_calls}次，仍受下方预算限制。
            </p>
          )
        )}
        {plan.system_prompts && (
          <HarnessSystemPrompts pack={plan.system_prompts} />
        )}
        <details className="conversation-plan-rules">
          <summary>查看本次行为判据、数量与裁剪要求</summary>
          {plan.behaviors.map(({ content }, index) => (
            <div key={index}>
              <strong>{content.display_name}</strong>
              <p>
                参与数量：{content.participant_count?.min ?? "未设定"}
                {content.participant_count?.min ===
                content.participant_count?.max
                  ? " 只"
                  : ` – ${content.participant_count?.max ?? "不限"} 只`}
                {" · "}最短持续：
                {content.min_duration_s == null
                  ? "未设定"
                  : `${content.min_duration_s} 秒`}
                {" · "}
                {plan.identity_policy === "preserve_visual_ids"
                  ? "默认展示建议："
                  : "裁剪展示："}
                {content.clip_duration_s == null
                  ? "按事件和前后文"
                  : plan.identity_policy === "preserve_visual_ids"
                    ? `${content.clip_duration_s} 秒，具体裁剪提示词优先`
                    : `至少 ${content.clip_duration_s} 秒，保留完整长事件`}
              </p>
              <p className="conversation-text">{content.definition}</p>
              <details>
                <summary>将发送的行为专用说明</summary>
                <p className="conversation-text">
                  {content.behavior_prompts?.detect}
                </p>
                <p className="conversation-text">
                  {content.behavior_prompts?.refine}
                </p>
              </details>
            </div>
          ))}
        </details>
        <div className="conversation-consent-row">
          <p className="conversation-note">
            当前只进行 LangGraph
            离线验收。此历史/云端计划不会在本轮上传或调用模型；请在工作流面板编辑配置并使用合成素材。
          </p>
          <button
            className="conversation-primary"
            onClick={() => setWorkflowOpen(true)}
          >
            打开 LangGraph 离线工作流
          </button>
        </div>
      </section>
    );
  }

  const planInMessages =
    !!actionablePlan &&
    !!conversation?.messages.some(
      (message) =>
        message.role === "assistant" &&
        message.metadata?.plan_id === actionablePlan.id,
    );

  return (
    <div
      className="conversation-app"
      onKeyDown={(event) => {
        if (event.key === "Escape") setSidebarOpen(false);
      }}
    >
      <dialog
        className="intake-guide"
        ref={guide}
        aria-labelledby="guide-heading"
      >
        <header>
          <h2 id="guide-heading">分析入口与素材要求</h2>
          <button
            className="conversation-icon-button"
            aria-label="关闭指南"
            onClick={() => guide.current?.close()}
          >
            <X size={19} />
          </button>
        </header>
        <h3>对话分析</h3>
        <p>
          一起添加一个原视频、tracks.json 和 metadata.json。可选的
          annotation.json
          仅用作参考。发送后先在本机登记素材，云端运行需另行确认。
        </p>
        <h3>只有原视频？</h3>
        <p>
          纯视频分析使用独立的 Gemini Helium
          脚本，不需要轨迹或标注。请查看项目中的 <code>docs/VIDEO_ONLY.md</code>{" "}
          和 <code>scripts/run_video_only_helium.py</code>。本窗口不会启动脚本。
        </p>
        <h3>批量与工作流</h3>
        <p>
          批量分析可按目录配对文件。LangGraph
          工作流用于编辑提示词和离线演练，演练结果不能代替真实视频验收。
        </p>
      </dialog>
      {sidebarOpen && (
        <button
          className="conversation-sidebar-scrim"
          aria-label="关闭对话列表"
          onClick={() => setSidebarOpen(false)}
        />
      )}
      <aside
        className={`conversation-sidebar ${sidebarOpen ? "is-open" : ""}`}
        aria-label="对话列表"
      >
        <div className="conversation-brand">
          <HarnessMark />
          <div>
            <strong>Mouse Harness</strong>
            <small>小鼠行为分析</small>
          </div>
          <button
            className="conversation-mobile-close conversation-icon-button"
            aria-label="关闭对话列表"
            onClick={() => setSidebarOpen(false)}
          >
            <X size={18} />
          </button>
        </div>
        <button
          className="conversation-new"
          disabled={locked}
          onClick={() => void newConversation()}
        >
          <Plus size={17} />
          新对话
        </button>
        <div className="history-search">
          <Search size={16} />
          <input
            type="search"
            aria-label="搜索历史对话"
            placeholder="搜索历史对话"
            value={search}
            onChange={(event) => setSearch(event.target.value)}
          />
        </div>
        <div className="conversation-history-label">
          {search.trim() ? "搜索结果" : "最近对话"}
          <span>{filtered.length}</span>
        </div>
        <nav className="conversation-history" aria-label="历史对话">
          {indexLoading && (
            <span className="conversation-sidebar-note">正在加载…</span>
          )}
          {!indexLoading && conversations.length === 0 && (
            <span className="conversation-sidebar-note">
              开始后，对话会保存在这里。
            </span>
          )}
          {filtered.length === 0 && conversations.length > 0 && (
            <span role="status" className="conversation-sidebar-note">
              没有匹配的对话
            </span>
          )}
          {filtered.map((item) => (
            <button
              key={item.id}
              className={currentId === item.id ? "is-current" : ""}
              aria-current={currentId === item.id ? "page" : undefined}
              disabled={!!busy}
              onClick={() => {
                if (currentId !== item.id) {
                  currentIdRef.current = item.id;
                  setCurrentId(item.id);
                  setDraft(
                    pending[item.id]?.kind === "message"
                      ? pending[item.id].text || ""
                      : "",
                  );
                  setFiles([]);
                  uploadedInput.current = null;
                }
                closePanels();
              }}
            >
              <MessageSquare size={15} />
              <span>{item.title || "新对话"}</span>
              <small>{dateLabel(item.updated_at)}</small>
            </button>
          ))}
        </nav>
        <div className="conversation-sidebar-bottom">
          <button
            onClick={() => {
              setSidebarOpen(false);
              guide.current?.showModal();
            }}
          >
            <CircleHelp size={17} />
            使用指南
          </button>
          <button
            disabled={!!busy}
            onClick={() => {
              setSidebarOpen(false);
              onOpenAdvanced();
            }}
          >
            <Settings2 size={16} />
            高级设置
          </button>
          <span>
            <HardDrive size={15} /> 对话与原始素材保存在本机
          </span>
        </div>
      </aside>

      <main className="conversation-main">
        <header className="conversation-header">
          <div>
            <button
              className="conversation-mobile-menu conversation-icon-button"
              aria-label="打开对话列表"
              onClick={() => setSidebarOpen(true)}
            >
              <Menu size={20} />
            </button>
            <span className="workspace-crumb">
              工作台 <b>/</b>
            </span>
            <span>
              {batchOpen
                ? "批量分析"
                : workflowOpen
                  ? "离线工作流"
                  : conversation?.title || "新对话"}
            </span>
          </div>
          <div className="conversation-header-actions">
            <button
              className="conversation-workflow-button"
              aria-expanded={batchOpen}
              onClick={() => {
                setBatchOpen((value) => !value);
                setWorkflowOpen(false);
              }}
            >
              <Files size={16} />
              批量分析
            </button>
            <button
              className="conversation-workflow-button"
              aria-label="LangGraph 工作流"
              aria-expanded={workflowOpen}
              onClick={() => {
                setWorkflowOpen((value) => !value);
                setBatchOpen(false);
              }}
            >
              <Workflow size={16} />
              <span>LangGraph </span>工作流
            </button>
            <button
              className="conversation-icon-button"
              aria-label="刷新对话"
              title="刷新已保存的对话"
              disabled={locked}
              onClick={() => {
                setError("");
                if (currentId)
                  void refresh(currentId).catch((failure) =>
                    setError(messageError(failure)),
                  );
                else location.reload();
              }}
            >
              <RefreshCw size={17} />
            </button>
          </div>
        </header>

        <div
          className="conversation-scroll"
          ref={scrollArea}
          onScroll={(event) => {
            const element = event.currentTarget;
            atBottom.current =
              element.scrollHeight - element.scrollTop - element.clientHeight <
              120;
          }}
        >
          <div className="conversation-content">
            {starting && !panelOpen && (
              <AnalysisStart
                files={files}
                isVideo={isVideo}
                disabled={locked || !!currentPending}
                onPick={() => fileInput.current?.click()}
                onFiles={chooseFiles}
                onPrompt={(value) => {
                  setDraft((old) =>
                    old.trim() ? old.trimEnd() + "\n" + value : value,
                  );
                  composer.current?.focus();
                }}
              />
            )}
            {currentId && !loading && (
              <div hidden={panelOpen || starting}>
                <AutonomousAgentPanel
                  key={`${currentId}:${conversation?.input?.id ?? "no-input"}`}
                  conversationId={currentId}
                  inputId={conversation?.input?.id}
                  inputReady={
                    !!conversation?.input?.valid &&
                    !!conversation.input.input_complete
                  }
                  disabled={locked}
                  onRefresh={async () => {
                    await refresh(currentId);
                  }}
                />
              </div>
            )}
            <Suspense
              fallback={
                <div className="conversation-loading" role="status">
                  正在加载工具…
                </div>
              }
            >
              {batchOpen && (
                <BatchWorkspace
                  key={conversation?.project_id || "no-project"}
                  projectId={conversation?.project_id}
                  onEditWorkflow={() => {
                    setBatchOpen(false);
                    setWorkflowOpen(true);
                  }}
                  onOpenConversation={(id) => {
                    setCurrentId(id);
                    setBatchOpen(false);
                    setWorkflowOpen(true);
                  }}
                />
              )}
              {workflowOpen && (
                <GraphWorkspace
                  conversationId={currentId}
                  onRefresh={async () => {
                    if (currentId) await refresh(currentId);
                  }}
                />
              )}
            </Suspense>
            {(indexLoading || loading) && (
              <div className="conversation-loading" role="status">
                <LoaderCircle size={19} className="conversation-spin" />
                正在读取已保存的对话…
              </div>
            )}
            <div hidden={panelOpen}>
              {conversation?.messages.map((message) => (
                <article
                  key={message.id}
                  className={`conversation-message conversation-message-${message.role}`}
                >
                  <div className="conversation-message-avatar">
                    {message.role === "assistant" ? <HarnessMark /> : "我"}
                  </div>
                  <div className="conversation-message-body">
                    <div className="conversation-message-label">
                      {message.role === "assistant" ? "Mouse Harness" : "你"}
                    </div>
                    <div className="conversation-text">{message.content}</div>
                    {message.role === "assistant" &&
                      actionablePlan &&
                      message.metadata?.plan_id === actionablePlan.id &&
                      renderPlan(actionablePlan)}
                  </div>
                </article>
              ))}
              {actionablePlan && !planInMessages && (
                <div className="conversation-inline-card">
                  {renderPlan(actionablePlan)}
                </div>
              )}

              {conversation?.input && (
                <details className="conversation-input-details">
                  <summary>
                    <Paperclip size={15} />
                    <span>
                      当前对话素材 · {conversation.input.files.length} 个文件
                    </span>
                    <ChevronDown size={14} />
                  </summary>
                  <div className="conversation-input-files">
                    {conversation.input.files.map((file) => (
                      <span key={file.name}>
                        {isVideo(file.name) ? (
                          <Video size={14} />
                        ) : (
                          <FileJson size={14} />
                        )}
                        <span>{file.name}</span>
                        <small>{fileSize(file.bytes)}</small>
                      </span>
                    ))}
                  </div>
                  <p>
                    {conversation.input.valid
                      ? "本地结构预检已通过；配对检查与人工复核仍以实际证据为准。"
                      : "素材已登记，输入预检仍有问题，请按下方提示处理。"}
                  </p>
                  {conversation.input.warnings.map((warning, index) => (
                    <p
                      className="conversation-input-warning"
                      key={`${index}-${warning}`}
                    >
                      {warning}
                    </p>
                  ))}
                </details>
              )}

              {conversation?.runs.map((run, runIndex) => (
                <details
                  key={run.id}
                  className={`conversation-run-group ${runIndex === conversation.runs.length - 1 ? "is-current" : ""}`}
                  open={runIndex === conversation.runs.length - 1}
                >
                  <summary>
                    历史运行 {runIndex + 1} ·{" "}
                    {STATE_LABELS[run.state] || run.state} ·{" "}
                    {run.artifacts.length} 个片段
                  </summary>
                  <section
                    className={`conversation-run ${TERMINAL_STATES.has(run.state) && run.state !== "completed" ? "is-incomplete" : ""}`}
                    aria-label="分析运行状态"
                  >
                    <div className="conversation-run-heading">
                      {run.state === "completed" ? (
                        <CheckCircle2 size={18} />
                      ) : TERMINAL_STATES.has(run.state) ? (
                        <CircleAlert size={18} />
                      ) : (
                        <LoaderCircle className="conversation-spin" size={18} />
                      )}
                      <strong>{STATE_LABELS[run.state] || run.state}</strong>
                      {!TERMINAL_STATES.has(run.state) && (
                        <button
                          disabled={locked || !!stopping}
                          onClick={() => void stopRun(run)}
                        >
                          <Square size={12} />
                          {stopping === run.id ? "正在停止…" : "停止后续分析"}
                        </button>
                      )}
                    </div>
                    {(run.execution_mode === "test_transport" ||
                      run.execution_mode === "offline_fixture") && (
                      <p className="conversation-execution-note" role="note">
                        软件验收：模拟供应商，不是模型或动物行为结论
                      </p>
                    )}
                    <p className="conversation-phase">{run.phase_label}</p>
                    {run.analysis_progress && (
                      <p>
                        模型已报告检索到{" "}
                        {run.analysis_progress.reviewed_until_seconds.toFixed(
                          2,
                        )}{" "}
                        / {run.analysis_progress.requested_seconds.toFixed(2)}{" "}
                        秒 · 候选 {run.analysis_progress.candidate_count} 段 ·
                        已精查 {run.analysis_progress.refined_count} 段
                        {run.analysis_progress.pending_count
                          ? ` · 待决 ${run.analysis_progress.pending_count} 段`
                          : ""}
                      </p>
                    )}
                    {run.budget_policy === "unbounded_user_authorized" && (
                      <p className="conversation-note">
                        {run.execution_policy === "completion_driven_v1"
                          ? "本次已授权不设模型总预算，按任务完成条件续接；逐次记录耗时、token和费用。"
                          : "本次已授权不设模型总预算；仍记录费用并遵守冻结的调用次数上限。"}
                      </p>
                    )}
                    <p className="conversation-note">
                      {run.execution_mode === "offline_fixture"
                        ? "本次为本地合成协议验收，不发送供应商API请求。"
                        : run.provider_profile
                          ? `本次配置：${run.provider_profile.api_version} · ${run.provider_profile.media_processing}`
                          : "历史运行未记录API版本；保留原结果，不按当前配置重新标注。"}
                    </p>
                    {run.workflow_version && (
                      <details className="conversation-plan-rules">
                        <summary>执行步骤、身份与工具记录</summary>
                        <p>
                          已提交局部身份版本 {run.identity_revisions ?? 0} 个 ·
                          工具记录 {run.tool_invocations ?? 0}{" "}
                          条。身份范围以各证据块为准，AI复核不等于人审。
                        </p>
                        {run.stage_checkpoints?.map((item, index) => (
                          <p key={index}>
                            证据块{" "}
                            {item.chunk_no < 0 ? "全轮" : item.chunk_no + 1} ·{" "}
                            {STAGE_LABELS[item.stage] ?? item.stage} ·{" "}
                            {CHECKPOINT_LABELS[item.state] ?? item.state}
                          </p>
                        ))}
                        {run.workflow_trace_url && (
                          <button
                            onClick={() =>
                              void download(
                                run.workflow_trace_url!,
                                `harness-trace-${run.id}.json`,
                              )
                            }
                          >
                            下载工作流与上下文索引
                          </button>
                        )}
                      </details>
                    )}
                    {!!run.behavior_coverage?.length && (
                      <details className="conversation-plan-rules">
                        <summary>各行为分析说明</summary>
                        {run.behavior_coverage.map((item) => (
                          <div key={item.behavior_id}>
                            <strong>
                              {item.behavior_name} ·{" "}
                              {item.decisions
                                .map(
                                  (decision) =>
                                    COVERAGE_LABELS[decision] || decision,
                                )
                                .join("、")}
                            </strong>
                            {item.notes.map((note, index) => (
                              <p key={index} className="conversation-text">
                                {note}
                              </p>
                            ))}
                          </div>
                        ))}
                        <p>
                          上述状态仅对应已处理的采样证据；模型说明按原文保留，未经过人工行为确认。
                        </p>
                      </details>
                    )}
                    <progress
                      aria-label={
                        run.workflow_version === "langgraph_behavior_test_v1"
                          ? "已完成含人审的流程范围"
                          : "已覆盖的视频范围"
                      }
                      value={Math.min(
                        run.coverage_seconds,
                        run.requested_seconds || 1,
                      )}
                      max={run.requested_seconds || 1}
                    />
                    <p className="conversation-run-facts">
                      {run.workflow_version === "langgraph_behavior_test_v1"
                        ? "流程完成（含人审）"
                        : "已覆盖"}{" "}
                      {seconds(run.coverage_seconds)} /{" "}
                      {seconds(run.requested_seconds)} ·{" "}
                      {run.execution_mode === "test_transport"
                        ? "模拟供应商请求"
                        : "模型请求"}{" "}
                      {run.provider_calls} 次 ·{" "}
                      {run.estimated_cost_usd === null
                        ? "费用待确认"
                        : `已估算 ${money(run.estimated_cost_usd)}`}
                      {run.reserved_usd > 0
                        ? ` · 待结算预留 ${money(run.reserved_usd)}`
                        : ""}
                    </p>
                    {!TERMINAL_STATES.has(run.state) && (
                      <p className="conversation-note">
                        停止后不再派发新请求，已经发送的请求仍可能完成。
                      </p>
                    )}
                    {RUN_NOTES[run.state] && (
                      <p className="conversation-run-note">
                        {RUN_NOTES[run.state]}
                      </p>
                    )}
                    {run.provider_failure ? (
                      <section aria-label="供应商失败摘要">
                        <p className="conversation-run-error">
                          {run.provider_failure.origin === "gcs_metadata"
                            ? "云端素材核验"
                            : "Google供应商状态"}
                          ：{run.provider_failure.status}
                        </p>
                        <ul className="conversation-run-error">
                          {run.provider_failure.errors.map((error, index) => (
                            <li key={`${error.code}:${index}`}>
                              <strong>{error.code}</strong>：{error.message}
                            </li>
                          ))}
                        </ul>
                        <p className="conversation-note">
                          原调用费用状态：
                          {run.provider_failure.billing_state ===
                          "not_dispatched"
                            ? "尚未派发视频模型生成；读取和诊断分别记录。"
                            : run.provider_failure.billing_state === "unknown"
                              ? "未知；原未知账本和费用预留保留。"
                              : "已记录估算；金额见逐次账本，云账单另行核对。"}
                        </p>
                        {run.error_type === "USAGE_SETTLEMENT_CONFLICT" &&
                          run.error_message && (
                            <p className="conversation-run-error">
                              {run.error_message}
                            </p>
                          )}
                      </section>
                    ) : run.error_message ? (
                      <p className="conversation-run-error">
                        {run.error_message}
                      </p>
                    ) : null}
                    {run.recovery_url && (
                      <div className="conversation-recovery-actions">
                        <button
                          disabled={locked}
                          onClick={() => void recoverFiles(run)}
                        >
                          <RefreshCw size={14} />
                          恢复已生成文件
                        </button>
                        <span>从已保存结果恢复本地片段与导出文件。</span>
                      </div>
                    )}
                    <DeliveryArchivePanel
                      conversationId={conversation.id}
                      runId={run.id}
                      revision={`${run.state}:${run.phase_label}:${run.artifacts.length}`}
                    />
                    {run.artifacts.length > 0 && (
                      <div className="conversation-artifacts">
                        {run.artifacts.map((artifact) => (
                          <article
                            className="conversation-artifact"
                            key={artifact.id}
                          >
                            <div className="conversation-artifact-title">
                              <strong>{artifact.behavior_name}</strong>
                              <span>
                                {run.execution_mode === "test_transport" ||
                                artifact.execution_mode === "test_transport"
                                  ? "验收样例 · 待复核"
                                  : "候选 · 待复核"}
                              </span>
                            </div>
                            {(run.execution_mode === "test_transport" ||
                              artifact.execution_mode === "test_transport") && (
                              <p
                                className="conversation-execution-note"
                                role="note"
                              >
                                软件验收：模拟供应商，不是模型或动物行为结论
                              </p>
                            )}
                            {mediaUrl(artifact.preview_url) ? (
                              <video
                                controls
                                preload="none"
                                playsInline
                                src={mediaUrl(artifact.preview_url)}
                                aria-label={`${artifact.behavior_name}候选片段`}
                              />
                            ) : (
                              <p className="conversation-note">
                                预览地址暂不可用，请刷新后重试。
                              </p>
                            )}
                            <div className="conversation-artifact-meta">
                              <span>
                                {seconds(artifact.start_seconds)} –{" "}
                                {seconds(artifact.end_seconds)}
                                <small>
                                  {" "}
                                  · {artifact.duration_seconds.toFixed(2)} 秒
                                </small>
                              </span>
                              <button
                                disabled={!!downloading}
                                onClick={() => void downloadArtifact(artifact)}
                              >
                                {downloading === artifact.id ? (
                                  <LoaderCircle
                                    size={14}
                                    className="conversation-spin"
                                  />
                                ) : (
                                  <Download size={14} />
                                )}
                                下载四文件 ZIP
                              </button>
                            </div>
                            {artifact.summary && (
                              <p className="conversation-text">
                                {artifact.summary}
                              </p>
                            )}
                          </article>
                        ))}
                      </div>
                    )}
                    {run.state === "completed" &&
                      run.artifacts.length === 0 && (
                        <p className="conversation-run-note">
                          本次没有生成可展示的候选片段。请结合覆盖范围与助手说明判断，不能据此推断视频中不存在该行为。
                        </p>
                      )}
                  </section>
                </details>
              ))}
            </div>
            {busy && !uploadProgress && (
              <div className="conversation-saving" role="status">
                <LoaderCircle size={15} className="conversation-spin" />
                {busy}…
              </div>
            )}
          </div>
        </div>

        <div className="conversation-composer-area" hidden={panelOpen}>
          <div className="conversation-composer-width">
            {pollError && (
              <div className="conversation-alert" role="status">
                {pollError}
              </div>
            )}
            {error && (
              <div
                className="conversation-alert conversation-alert-error"
                role="alert"
              >
                <span>{error}</span>
                <button
                  className="conversation-icon-button"
                  aria-label="关闭错误提示"
                  onClick={() => setError("")}
                >
                  <X size={14} />
                </button>
              </div>
            )}
            {currentPending && (
              <div className="conversation-pending" role="status">
                <strong>
                  {currentPending.kind === "run"
                    ? "启动结果待核对"
                    : "消息保存结果待核对"}
                </strong>
                <p>
                  连接中断时，服务器可能已接收原请求。请先刷新核对；继续时会复用同一个请求编号，避免重复执行。
                </p>
                <div>
                  <button
                    disabled={locked}
                    onClick={() =>
                      void refresh(currentId).catch((failure) =>
                        setError(messageError(failure)),
                      )
                    }
                  >
                    <RefreshCw size={14} />
                    刷新核对
                  </button>
                  <button disabled={locked} onClick={() => void retryPending()}>
                    核对并继续原请求
                  </button>
                </div>
              </div>
            )}
            {uploadProgress && (
              <div className="conversation-upload-progress" role="status">
                <div>
                  <span>
                    {uploadProgress.percent === 100
                      ? "已传到本机，正在校验并保存素材…"
                      : `正在上传至本机 · ${uploadProgress.percent === null ? fileSize(uploadProgress.loaded) : `${uploadProgress.percent}%`}`}
                  </span>
                  <button onClick={() => uploadRequest.current?.abort()}>
                    <X size={13} />
                    取消上传
                  </button>
                </div>
                <progress
                  max={100}
                  value={uploadProgress.percent ?? undefined}
                />
                <small>此进度仅表示文件传输，尚未发送至云端。</small>
              </div>
            )}
            <div className={`conversation-composer ${locked ? "is-busy" : ""}`}>
              {files.length > 0 && (
                <div className="conversation-selected-files">
                  {files.map((file) => (
                    <div className="conversation-file-chip" key={file.name}>
                      {isVideo(file.name) ? (
                        <Video size={16} />
                      ) : (
                        <FileJson size={16} />
                      )}
                      <span title={file.name}>
                        {file.name}
                        <small>{fileSize(file.size)}</small>
                      </span>
                      <button
                        className="conversation-icon-button"
                        aria-label={`移除 ${file.name}`}
                        disabled={locked || !!currentPending}
                        onClick={() =>
                          setFiles((old) =>
                            old.filter((item) => item.name !== file.name),
                          )
                        }
                      >
                        <X size={13} />
                      </button>
                    </div>
                  ))}
                </div>
              )}
              <textarea
                ref={composer}
                aria-label="发送消息"
                placeholder={
                  conversation?.input
                    ? "告诉我你想寻找哪些行为，或调整分析要求…"
                    : "描述你想寻找的行为…"
                }
                rows={1}
                value={
                  draft ||
                  (currentPending?.kind === "message"
                    ? currentPending.text || ""
                    : "")
                }
                disabled={locked || !!currentPending}
                onChange={(event) => setDraft(event.target.value)}
                onKeyDown={(event) => {
                  if (
                    event.key === "Enter" &&
                    !event.shiftKey &&
                    !event.nativeEvent.isComposing &&
                    event.keyCode !== 229
                  ) {
                    event.preventDefault();
                    void send();
                  }
                }}
              />
              <div className="conversation-composer-toolbar">
                <input
                  className="conversation-hidden-input"
                  type="file"
                  ref={fileInput}
                  multiple
                  accept=".mp4,.avi,.mkv,.mov,.json"
                  aria-label="添加视频和推理文件"
                  disabled={locked || !!currentPending}
                  onChange={(event) => {
                    chooseFiles(event.target.files);
                    event.target.value = "";
                  }}
                />
                <button
                  className="conversation-attach-button"
                  title="可分次添加文件"
                  disabled={locked || !!currentPending}
                  onClick={() => fileInput.current?.click()}
                >
                  <Paperclip size={18} />
                  <span>添加文件</span>
                </button>
                <span className="conversation-composer-hint">
                  Enter 发送 · Shift + Enter 换行
                </span>
                <button
                  className="conversation-send-button"
                  aria-label="发送"
                  disabled={
                    locked ||
                    !!currentPending ||
                    (!draft.trim() && !files.length)
                  }
                  onClick={() => void send()}
                >
                  {busy ? (
                    <LoaderCircle className="conversation-spin" size={18} />
                  ) : (
                    <ArrowUp size={20} />
                  )}
                </button>
              </div>
            </div>
            <p className="conversation-file-limits">
              原视频 ≤ 8 GiB · tracks.json ≤ 256 MiB · metadata.json ≤ 32 MiB ·
              可选 annotation.json ≤ 32 MiB
            </p>
            {starting && (
              <button
                className="guide-link"
                onClick={() => guide.current?.showModal()}
              >
                <CircleHelp size={14} />
                只有原视频？查看纯视频入口
              </button>
            )}
          </div>
        </div>
        {panelOpen && (
          <footer className="return-chat">
            <button onClick={closePanels}>返回分析对话</button>
          </footer>
        )}
      </main>
    </div>
  );
}

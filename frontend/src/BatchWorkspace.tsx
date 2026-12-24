import { useCallback, useEffect, useRef, useState } from "react";
import { Download, FolderOpen, Plus, RefreshCw, Square } from "lucide-react";
import { api, download, isAbortError } from "./api";
import {
  groupBatchFiles,
  uploadBatchGroup,
  UploadUncertain,
  type UploadGroup,
} from "./batch-files";
import type { Batch, BatchIndex, BatchRound } from "./batch-types";
import "./batch-workspace.css";

const stateNames: Record<string, string> = {
  queued: "排队中",
  running: "执行中",
  completed: "已完成",
  prepared: "已准备",
  awaiting_batch: "等待批处理回执",
  awaiting_confirmation: "等待人工确认",
  outcome_unknown: "结果未知，禁止重发",
  failed: "失败，待核对",
  cancelled: "已取消",
  interrupted: "已中断，待确认",
  budget_paused: "达到调用或预算上限",
  needs_attention: "需要核对",
};
const stages: Record<string, string> = {
  identity_repair: "身份修正",
  identity_review: "身份复核",
  behavior_detect: "行为识别",
  event_refine: "裁剪精查",
};
const message = (failure: unknown) =>
  failure instanceof Error ? failure.message : "操作失败，请核对后再试。";

export function BatchWorkspace({
  projectId,
  onEditWorkflow,
  onOpenConversation,
}: {
  projectId?: string;
  onEditWorkflow: () => void;
  onOpenConversation: (id: string) => void;
}) {
  const [index, setIndex] = useState<BatchIndex[]>([]);
  const [batchId, setBatchId] = useState("");
  const [batch, setBatch] = useState<Batch | null>(null);
  const [name, setName] = useState("批量行为分析");
  const [busy, setBusy] = useState("");
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [groups, setGroups] = useState<UploadGroup[]>([]);
  const [selectedGroups, setSelectedGroups] = useState<string[]>([]);
  const [uploadStates, setUploadStates] = useState<Record<string, string>>({});
  const [registered, setRegistered] = useState<Record<string, string>>({});
  const [ignored, setIgnored] = useState(0);
  const [samples, setSamples] = useState<string[]>([]);
  const [text, setText] = useState(
    "识别理毛、站立和追逐，分析前20秒，每段至少5秒",
  );
  const [budget, setBudget] = useState("10");
  const [sampleConfirmed, setSampleConfirmed] = useState(false);
  const [scaleConfirmed, setScaleConfirmed] = useState(false);
  const [reviewConfirmed, setReviewConfirmed] = useState(false);
  const [reviewDecision, setReviewDecision] = useState("passed");
  const [reviewNote, setReviewNote] = useState("");
  const uploader = useRef<AbortController | null>(null);
  const requestIds = useRef<Record<string, string>>({});
  const fixture = batch?.items.length
    ? batch.items.every((i) => i.kind === "offline_fixture")
    : false;
  const plan = batch?.plan;
  const sample = batch?.rounds.find((r) => r.phase === "sample");
  const scaled = batch?.rounds.find((r) => r.phase === "scale");
  const acceptance = batch?.acceptances.find(
    (a) =>
      a.plan_sha256 === plan?.sha256 &&
      a.results_sha256 === sample?.results_sha256,
  );
  const approved = acceptance?.decision === "passed";
  const remaining = plan
    ? batch!.items.length - plan.sample_item_ids.length
    : 0;
  const active = batch?.rounds.some((r) =>
    r.runs.some((run) =>
      ["queued", "running", "validating", "awaiting_batch"].includes(run.state),
    ),
  );

  const refresh = useCallback(async (id: string) => {
    const value = await api<Batch>(`/batches/${id}`);
    setBatch(value);
    return value;
  }, []);
  const act = async (label: string, operation: () => Promise<void>) => {
    setBusy(label);
    setError("");
    setNotice("");
    try {
      await operation();
    } catch (failure) {
      setError(message(failure));
    } finally {
      setBusy("");
    }
  };
  useEffect(() => {
    setIndex([]);
    setBatch(null);
    setBatchId("");
    let stale = false;
    if (projectId)
      void api<BatchIndex[]>(`/projects/${projectId}/batches`)
        .then((value) => {
          if (stale) return;
          setIndex(value);
          const saved = localStorage.getItem(`batch-current-${projectId}`);
          setBatchId(
            value.find((b) => b.id === saved)?.id || value[0]?.id || "",
          );
        })
        .catch((failure) => {
          if (!stale) setError(message(failure));
        });
    return () => {
      stale = true;
    };
  }, [projectId]);
  useEffect(() => {
    setBatch(null);
    setGroups([]);
    setSelectedGroups([]);
    setUploadStates({});
    setRegistered({});
    setError("");
    setNotice("");
    setReviewNote("");
    let stale = false;
    if (batchId) {
      localStorage.setItem(`batch-current-${projectId}`, batchId);
      void api<Batch>(`/batches/${batchId}`)
        .then((value) => {
          if (!stale) setBatch(value);
        })
        .catch((failure) => {
          if (!stale) setError(message(failure));
        });
    }
    return () => {
      stale = true;
    };
  }, [batchId, projectId]);
  useEffect(() => {
    const ids = batch?.items.map((i) => i.id) || [];
    setSamples((old) =>
      old.filter((id) => ids.includes(id)).length
        ? old.filter((id) => ids.includes(id))
        : ids.slice(0, 2),
    );
  }, [batch?.items.map((i) => i.id).join(",")]);
  useEffect(() => {
    setSampleConfirmed(false);
    setScaleConfirmed(false);
    setReviewConfirmed(false);
  }, [plan?.sha256, sample?.results_sha256, batchId]);
  useEffect(() => {
    if (!active || !batchId || busy) return;
    let stopped = false;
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
      if (stopped || inFlight || document.hidden || timer !== undefined) return;
      timer = setTimeout(() => {
        timer = undefined;
        void poll();
      }, 2000);
    };

    const poll = async () => {
      if (stopped || inFlight || document.hidden) return;
      inFlight = true;
      const currentController = new AbortController();
      controller = currentController;
      try {
        const value = await api<Batch>(
          `/batches/${batchId}`,
          "GET",
          undefined,
          {
            signal: currentController.signal,
          },
        );
        if (!stopped) setBatch(value);
      } catch (failure) {
        if (!stopped && !isAbortError(failure))
          setError("状态读取失败，未重新提交任务。" + message(failure));
      } finally {
        if (controller === currentController) controller = null;
        inFlight = false;
        if (!stopped && !document.hidden) schedule();
      }
    };

    const onVisibilityChange = () => {
      if (stopped) return;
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
      stopped = true;
      document.removeEventListener("visibilitychange", onVisibilityChange);
      clearTimer();
      controller?.abort();
    };
  }, [active, batchId, busy]);
  useEffect(() => () => uploader.current?.abort(), []);

  function chooseFiles(files: File[]) {
    setError("");
    try {
      const value = groupBatchFiles(files);
      setGroups(value.groups);
      setIgnored(value.ignored);
      setUploadStates({});
      setRegistered({});
      setSelectedGroups(
        value.groups
          .filter(
            (g) =>
              !g.errors.length &&
              !batch?.items.some((i) => i.label === g.label),
          )
          .map((g) => g.label),
      );
    } catch (failure) {
      setError(message(failure));
    }
  }

  async function uploadSelected() {
    if (!batch || !projectId) return;
    const controller = new AbortController();
    uploader.current = controller;
    try {
      for (const group of groups.filter((g) =>
        selectedGroups.includes(g.label),
      )) {
        if (controller.signal.aborted) break;
        if (
          batch.items.some((i) => i.label === group.label) ||
          uploadStates[group.label] === "已登记"
        )
          continue;
        if (uploadStates[group.label]?.includes("未知")) continue;
        setNotice(`正在上传并核验：${group.label}；每组独立保存，未上传云端。`);
        try {
          let inputId = registered[group.label];
          if (!inputId) {
            const report = await uploadBatchGroup(
              projectId,
              group.files,
              (percent) =>
                setUploadStates((old) => ({
                  ...old,
                  [group.label]:
                    percent === null ? "上传中" : `上传 ${percent}%`,
                })),
              controller.signal,
            );
            if (!report.valid || !report.input_complete)
              throw new Error("文件预检未通过，请核对视频、轨迹和元数据配对。");
            inputId = report.id;
            setRegistered((old) => ({ ...old, [group.label]: inputId }));
          }
          const value = await api<Batch>(`/batches/${batch.id}/items`, "POST", {
            input_id: inputId,
            label: group.label,
          });
          setBatch(value);
          setUploadStates((old) => ({ ...old, [group.label]: "已登记" }));
        } catch (failure) {
          setUploadStates((old) => ({
            ...old,
            [group.label]:
              failure instanceof UploadUncertain
                ? "结果未知，待核对"
                : "未完成：" + message(failure),
          }));
          if (failure instanceof UploadUncertain) {
            setError(message(failure));
            break;
          }
        }
      }
      await refresh(batch.id);
      setNotice("本轮本地上传结束。请核对各组状态、选择样本，再冻结分析计划。");
    } finally {
      uploader.current = null;
    }
  }

  async function runPhase(phase: "sample" | "scale") {
    if (!batch || !plan) return;
    const current = await api<Batch>(`/batches/${batch.id}`);
    if (
      current.plan?.sha256 !== plan.sha256 ||
      (phase === "scale" &&
        current.rounds.find((r) => r.phase === "sample")?.results_sha256 !==
          sample?.results_sha256)
    ) {
      setBatch(current);
      throw new Error("计划或样本结果已变化，请重新查看并确认。");
    }
    const key = `batch-request-${batch.id}-${phase}`;
    const requestId =
      requestIds.current[key] ||
      localStorage.getItem(key) ||
      `batch-${crypto.randomUUID()}`;
    requestIds.current[key] = requestId;
    localStorage.setItem(key, requestId);
    try {
      setBatch(
        await api<Batch>(`/batches/${batch.id}/start`, "POST", {
          phase,
          mode: plan.mode,
          confirm: true,
          plan_sha256: plan.sha256,
          budget_usd: plan.budget_usd,
          request_id: requestId,
        }),
      );
      setSampleConfirmed(false);
      setScaleConfirmed(false);
    } catch (failure) {
      await refresh(batch.id);
      throw failure;
    }
  }

  function roundResults(round: BatchRound) {
    return (
      <section
        className="batch-results"
        aria-label={round.phase === "sample" ? "样本结果" : "剩余素材结果"}
      >
        <h3>
          {round.phase === "sample" ? "样本结果" : "剩余素材结果"} ·{" "}
          {stateNames[round.status] || round.status}
        </h3>
        {round.runs.map((run) => (
          <details key={run.id} open={round.phase === "sample"}>
            <summary>
              {batch?.items.find((i) => i.id === run.item_id)?.label} ·{" "}
              {stateNames[run.state] || run.state} · {run.artifacts.length}{" "}
              个片段
            </summary>
            <p>
              {run.phase_label} · {run.graph_model_calls || 0} 次模拟生成
            </p>
            {run.error_message && (
              <p className="batch-error">{run.error_message}</p>
            )}
            <button
              type="button"
              onClick={() => onOpenConversation(run.conversation_id)}
            >
              {run.state === "awaiting_confirmation" ||
              run.state === "interrupted"
                ? "打开此素材的流程确认点"
                : "查看此素材的对话和执行图"}
            </button>
            {run.state === "completed" && run.artifacts.length === 0 && (
              <p>本范围已处理，未生成候选片段；不代表全视频阴性。</p>
            )}
            <div className="batch-clips">
              {run.artifacts.map((artifact) => (
                <article key={artifact.id}>
                  <strong>
                    {artifact.behavior_name} ·{" "}
                    {artifact.start_seconds.toFixed(2)}–
                    {artifact.end_seconds.toFixed(2)} 秒
                  </strong>
                  <video
                    controls
                    preload="none"
                    playsInline
                    src={`/api/v1${artifact.preview_url}`}
                    aria-label={`${artifact.behavior_name}合成验收片段`}
                  />
                  <button
                    type="button"
                    disabled={!!busy}
                    onClick={() =>
                      void act("下载四文件包", () =>
                        download(
                          artifact.download_url,
                          `${artifact.behavior_name}_${artifact.id.slice(0, 8)}.zip`,
                        ),
                      )
                    }
                  >
                    <Download size={14} /> 下载三个 JSON + clip.mp4
                  </button>
                </article>
              ))}
            </div>
          </details>
        ))}
      </section>
    );
  }

  return (
    <section className="batch-workspace" aria-label="批量分析">
      <header>
        <div>
          <h2>批量分析</h2>
          <p>按目录配对素材，先验收样本，再确认剩余批次。</p>
        </div>
        <span className="batch-tag">Vertex Batch + 私有 Cloud Storage</span>
      </header>
      <ol className="batch-flow" aria-label="批量分析流程">
        {[
          "上传与配对",
          "冻结行为和流程",
          "先跑样本",
          "人工验收",
          "确认整批运行",
        ].map((label, i) => (
          <li key={label}>
            <span>{i + 1}</span>
            {label}
          </li>
        ))}
      </ol>
      <p className="batch-boundary">
        当前仅离线测试。真实素材可批量登记并准备计划；真实 Batch +
        动态视频浏览需小样本兼容验收后接通。不会自动改走实时 API。Google Batch
        为异步推理，通常按实时模型标价约五折；存储、网络和账单赠金另行核对。
      </p>
      {error && (
        <p role="alert" className="batch-error">
          {error}
        </p>
      )}
      {notice && (
        <p role="status" className="batch-notice">
          {notice}
        </p>
      )}
      {busy && <p role="status">{busy}…</p>}
      {!projectId ? (
        <p>请先新建或打开一个对话，使用其项目管理素材批次。</p>
      ) : (
        <>
          <div className="batch-toolbar">
            <label>
              当前批次
              <select
                aria-label="当前批次"
                disabled={!!busy}
                value={batchId}
                onChange={(e) => setBatchId(e.target.value)}
              >
                <option value="">请选择批次</option>
                {index.map((entry) => (
                  <option key={entry.id} value={entry.id}>
                    {entry.name}
                  </option>
                ))}
              </select>
            </label>
            <label>
              新批次名称
              <input
                value={name}
                maxLength={100}
                disabled={!!busy}
                onChange={(e) => setName(e.target.value)}
              />
            </label>
            <button
              type="button"
              disabled={!!busy || !name.trim()}
              onClick={() =>
                void act("创建批次", async () => {
                  const value = await api<Batch>("/batches", "POST", {
                    project_id: projectId,
                    name,
                  });
                  setIndex((old) => [value, ...old]);
                  setBatchId(value.id);
                })
              }
            >
              <Plus size={15} /> 新建批次
            </button>
            <button
              type="button"
              disabled={!!busy || !batchId}
              onClick={() =>
                void act("读取批次", async () => {
                  await refresh(batchId);
                })
              }
            >
              <RefreshCw size={15} /> 刷新
            </button>
            {batch && (
              <button
                type="button"
                disabled={!!busy}
                onClick={() =>
                  void act("复用素材新建批次", async () => {
                    const value = await api<Batch>(
                      `/batches/${batch.id}/clone`,
                      "POST",
                      { name: `${batch.name.slice(0, 86)} · 新版本` },
                    );
                    if (batch.plan) {
                      setText(batch.plan.text);
                      setBudget(String(batch.plan.budget_usd));
                    }
                    setIndex((old) => [value, ...old]);
                    setBatchId(value.id);
                  })
                }
              >
                复用素材新建批次
              </button>
            )}
          </div>
          {batch && (
            <>
              {batch.cancel_requested && (
                <p className="batch-boundary">
                  此批次已停止，不会再继续样本或整批运行。历史结果保留；新测试可复用素材新建批次。
                </p>
              )}
              {!plan && (
                <section className="batch-section">
                  <h3>1. 批量上传与本地核验</h3>
                  <p>
                    每个子目录放一个原视频、tracks.json、metadata.json，可附
                    annotation.json。按所在目录分组，缺文件或一个目录含多个视频时不自动猜配对。最多
                    1000 组，逐组上传以控制本机资源。
                  </p>
                  <div className="batch-actions">
                    <label className="batch-file-button">
                      <FolderOpen size={15} /> 选择素材总目录
                      <input
                        type="file"
                        multiple
                        {...{ webkitdirectory: "", directory: "" }}
                        disabled={!!busy || fixture}
                        onChange={(e) => {
                          chooseFiles(Array.from(e.target.files || []));
                          e.target.value = "";
                        }}
                      />
                    </label>
                    <label className="batch-file-button">
                      选择一组文件
                      <input
                        type="file"
                        multiple
                        accept=".mp4,.avi,.mkv,.mov,.json"
                        disabled={!!busy || fixture}
                        onChange={(e) => {
                          chooseFiles(Array.from(e.target.files || []));
                          e.target.value = "";
                        }}
                      />
                    </label>
                    <button
                      type="button"
                      disabled={!!busy || (batch.items.length > 0 && !fixture)}
                      onClick={() =>
                        void act("生成三组合成验收素材", async () => {
                          setBatch(
                            await api<Batch>(
                              `/batches/${batch.id}/fixtures`,
                              "POST",
                              { count: 3 },
                            ),
                          );
                          setText("找理毛和追逐，前2秒，每段1秒");
                        })
                      }
                    >
                      添加三组合成测试素材
                    </button>
                  </div>
                  {ignored > 0 && (
                    <p>
                      已忽略 {ignored} 个非素材文件；下表仅列出视频与指定 JSON
                      所在目录。
                    </p>
                  )}
                  {groups.length > 0 && (
                    <>
                      <div className="batch-table-wrap">
                        <table>
                          <thead>
                            <tr>
                              <th>上传</th>
                              <th>目录 / 素材组</th>
                              <th>文件数</th>
                              <th>检查与上传状态</th>
                            </tr>
                          </thead>
                          <tbody>
                            {groups.map((group) => {
                              const exists = batch.items.some(
                                (i) => i.label === group.label,
                              );
                              return (
                                <tr key={group.label}>
                                  <td>
                                    <input
                                      type="checkbox"
                                      aria-label={`上传 ${group.label}`}
                                      checked={selectedGroups.includes(
                                        group.label,
                                      )}
                                      disabled={
                                        !!busy ||
                                        !!group.errors.length ||
                                        exists
                                      }
                                      onChange={(e) =>
                                        setSelectedGroups((old) =>
                                          e.target.checked
                                            ? [...old, group.label]
                                            : old.filter(
                                                (label) =>
                                                  label !== group.label,
                                              ),
                                        )
                                      }
                                    />
                                  </td>
                                  <td>{group.label}</td>
                                  <td>{group.files.length}</td>
                                  <td>
                                    {exists
                                      ? "已登记同名素材组；不会自动替换"
                                      : uploadStates[group.label] ||
                                        group.errors.join("；") ||
                                        "配对完整，待本地预检"}
                                  </td>
                                </tr>
                              );
                            })}
                          </tbody>
                        </table>
                      </div>
                      <div className="batch-actions">
                        <button
                          type="button"
                          disabled={!!busy || !selectedGroups.length}
                          onClick={() =>
                            void act("逐组上传到本机", uploadSelected)
                          }
                        >
                          上传所选 {selectedGroups.length} 组到本机
                        </button>
                        {uploader.current && (
                          <button
                            type="button"
                            onClick={() => uploader.current?.abort()}
                          >
                            <Square size={14} /> 停止后续上传
                          </button>
                        )}
                      </div>
                    </>
                  )}
                </section>
              )}
              <section className="batch-section">
                <h3>
                  {plan ? "已冻结的素材与范围" : "2. 选择样本，指定行为与流程"}
                </h3>
                <p>
                  已登记 {batch.items.length} 组 ·{" "}
                  {fixture
                    ? "合成协议测试，不能评价识别准确率"
                    : "真实素材登记，不会自动送到谷歌"}
                </p>
                {batch.items.length > 0 && (
                  <div className="batch-table-wrap">
                    <table>
                      <thead>
                        <tr>
                          <th>样本测试</th>
                          <th>素材组</th>
                          <th>分析范围 / 预检说明</th>
                        </tr>
                      </thead>
                      <tbody>
                        {batch.items.map((item) => {
                          const scope = plan?.scope.find(
                            (s) => s.item_id === item.id,
                          );
                          return (
                            <tr key={item.id}>
                              <td>
                                <input
                                  type="checkbox"
                                  aria-label={`样本 ${item.label}`}
                                  checked={(
                                    plan?.sample_item_ids || samples
                                  ).includes(item.id)}
                                  disabled={!!busy || !!plan}
                                  onChange={(e) =>
                                    setSamples((old) =>
                                      e.target.checked
                                        ? [...old, item.id]
                                        : old.filter((id) => id !== item.id),
                                    )
                                  }
                                />
                              </td>
                              <td>{item.label}</td>
                              <td>
                                {scope
                                  ? `${scope.start_seconds.toFixed(2)}–${scope.end_seconds.toFixed(2)} 秒 · ${scope.chunk_count} 块 · ${scope.max_generation_calls == null ? "按任务完成续接" : `最多 ${scope.max_generation_calls} 次生成`}`
                                  : item.warnings.length
                                    ? item.warnings.join("；")
                                    : "文件结构预检通过；尚未验证身份与行为"}
                              </td>
                            </tr>
                          );
                        })}
                      </tbody>
                    </table>
                  </div>
                )}
                {!plan ? (
                  <>
                    <p>
                      请选择 1–10
                      组先行测试。真实样本应覆盖目标行为、易混淆片段和阴性片段，人工确认后再决定是否规模化。
                    </p>
                    <label className="batch-wide-label">
                      本批次统一分析要求
                      <textarea
                        rows={3}
                        value={text}
                        maxLength={8000}
                        disabled={!!busy}
                        onChange={(e) => setText(e.target.value)}
                      />
                    </label>
                    {!fixture && (
                      <label>
                        整批模型估算预算上限（美元，尚不授权支付）
                        <input
                          type="number"
                          min="0.01"
                          max="1000"
                          step="0.01"
                          value={budget}
                          disabled={!!busy}
                          onChange={(e) => setBudget(e.target.value)}
                        />
                      </label>
                    )}
                    <div className="batch-actions">
                      <button
                        type="button"
                        disabled={!!busy}
                        onClick={onEditWorkflow}
                      >
                        编辑系统提示词与 LangGraph 流程
                      </button>
                      <button
                        type="button"
                        disabled={
                          !!busy ||
                          !batch.items.length ||
                          !text.trim() ||
                          samples.length < 1 ||
                          samples.length > 10 ||
                          (!fixture && !(Number(budget) > 0))
                        }
                        onClick={() =>
                          void act("冻结批量计划", async () => {
                            const cfg = await api<{ revision: number }>(
                              "/graph/config",
                            );
                            setBatch(
                              await api<Batch>(
                                `/batches/${batch.id}/plan`,
                                "POST",
                                {
                                  expected_revision: batch.revision,
                                  expected_graph_revision: cfg.revision,
                                  text,
                                  sample_item_ids: samples,
                                  budget_usd: fixture ? 0 : Number(budget),
                                },
                              ),
                            );
                          })
                        }
                      >
                        准备并冻结计划
                      </button>
                    </div>
                  </>
                ) : (
                  <>
                    <p>{plan.text}</p>
                    <p>
                      目标：{plan.behavior_names.join("、")} · 工作流版本{" "}
                      {plan.graph_revision} ·{" "}
                      {plan.max_generation_calls == null
                        ? "样本及全批按任务完成续接，每次生成单独记账"
                        : `样本最多 ${plan.sample_max_generation_calls} 次 / 全批最多 ${plan.max_generation_calls} 次生成（含补证和工具续接）`}{" "}
                      · 模型预算 ${plan.budget_usd.toFixed(2)}
                    </p>
                    <details>
                      <summary>查看不可变计划与提示词校验值</summary>
                      <p className="batch-hash">
                        计划：{plan.sha256}
                        <br />
                        流程：{plan.graph_digest}
                        <br />
                        提示词：{plan.prompt_sha256}
                      </p>
                      <p>
                        每个片段仍导出
                        annotation.json、metadata.json、tracks.json 和
                        clip.mp4；样本通过不等于未测试素材的科学准确率已得到保证。
                      </p>
                    </details>
                    {!sample && fixture && (
                      <div className="batch-confirm">
                        <label>
                          <input
                            type="checkbox"
                            disabled={
                              !!busy || !fixture || batch.cancel_requested
                            }
                            checked={sampleConfirmed}
                            onChange={(e) =>
                              setSampleConfirmed(e.target.checked)
                            }
                          />{" "}
                          我确认样本、行为、范围与冻结流程；仅进行本机合成素材
                          Batch 演练，费用为 $0。
                        </label>
                        <button
                          type="button"
                          disabled={
                            !!busy ||
                            !fixture ||
                            batch.cancel_requested ||
                            !sampleConfirmed
                          }
                          onClick={() =>
                            void act("确认样本离线批处理", () =>
                              runPhase("sample"),
                            )
                          }
                        >
                          确认并先跑样本
                        </button>
                      </div>
                    )}
                    {!fixture && (
                      <p className="batch-boundary">
                        {batch.capabilities.blocking_reason}{" "}
                        当前已保存计划，云端提交按钮保持关闭。
                      </p>
                    )}
                  </>
                )}
              </section>
              {sample && roundResults(sample)}
              {sample?.status === "completed" && !acceptance && (
                <section className="batch-section">
                  <h3>
                    4. {fixture ? "离线软件验收" : "样本行为效果人工验收"}
                  </h3>
                  <p>
                    {fixture
                      ? "这些片段来自合成协议夹具。通过此项仅能继续剩余合成素材，不能放行真实云端分析。"
                      : "请检查目标行为、视觉 ID 与裁剪边界，确认后再开放整批运行。"}
                  </p>
                  <label>
                    验收决定
                    <select
                      value={reviewDecision}
                      disabled={!!busy}
                      onChange={(e) => setReviewDecision(e.target.value)}
                    >
                      <option value="passed">通过</option>
                      <option value="rejected">不通过，停止扩大分析</option>
                    </select>
                  </label>
                  <label className="batch-wide-label">
                    验收说明
                    <textarea
                      value={reviewNote}
                      minLength={5}
                      maxLength={4000}
                      rows={2}
                      disabled={!!busy}
                      placeholder={
                        fixture
                          ? "记录软件流程检查，不作行为准确率结论"
                          : "记录行为、身份和裁剪效果，含发现的问题"
                      }
                      onChange={(e) => setReviewNote(e.target.value)}
                    />
                  </label>
                  <label>
                    <input
                      type="checkbox"
                      checked={reviewConfirmed}
                      disabled={!!busy}
                      onChange={(e) => setReviewConfirmed(e.target.checked)}
                    />{" "}
                    我已查看本次样本结果，确认记录上述决定。
                  </label>
                  <button
                    type="button"
                    disabled={
                      !!busy || !reviewConfirmed || reviewNote.trim().length < 5
                    }
                    onClick={() =>
                      void act("保存人工验收记录", async () => {
                        setBatch(
                          await api<Batch>(
                            `/batches/${batch.id}/review`,
                            "POST",
                            {
                              plan_sha256: plan!.sha256,
                              results_sha256: sample.results_sha256,
                              decision: reviewDecision,
                              review_kind: fixture
                                ? "offline_software"
                                : "human_behavior",
                              note: reviewNote,
                            },
                          ),
                        );
                        setReviewConfirmed(false);
                      })
                    }
                  >
                    保存本次验收决定
                  </button>
                </section>
              )}
              {acceptance && (
                <p className="batch-boundary">
                  已记录{fixture ? "离线软件" : "人工效果"}验收：
                  {approved ? "通过" : "不通过"}。{acceptance.note}
                </p>
              )}
              {approved && !scaled && remaining > 0 && (
                <section className="batch-section batch-confirm">
                  <h3>5. 确认处理剩余 {remaining} 组</h3>
                  <p>
                    已完成的样本不重复分析；继续使用该计划冻结的行为、提示词和流程。
                  </p>
                  <label>
                    <input
                      type="checkbox"
                      checked={scaleConfirmed}
                      disabled={!!busy || !fixture || batch.cancel_requested}
                      onChange={(e) => setScaleConfirmed(e.target.checked)}
                    />{" "}
                    我确认对剩余 {remaining} 组合成素材继续离线批处理，费用为
                    $0。
                  </label>
                  <button
                    type="button"
                    disabled={
                      !!busy ||
                      !fixture ||
                      batch.cancel_requested ||
                      !scaleConfirmed
                    }
                    onClick={() =>
                      void act("确认剩余素材离线批处理", () =>
                        runPhase("scale"),
                      )
                    }
                  >
                    确认运行剩余批次
                  </button>
                </section>
              )}
              {scaled && roundResults(scaled)}
              {batch.jobs.length > 0 && (
                <details className="batch-section">
                  <summary>批处理传输收据 · {batch.jobs.length} 轮</summary>
                  <p>
                    按同一处理阶段汇总就绪请求；行数表示本轮包含的素材请求。以下均为本机离线模拟收据。
                  </p>
                  <table>
                    <thead>
                      <tr>
                        <th>阶段</th>
                        <th>行数</th>
                        <th>状态</th>
                      </tr>
                    </thead>
                    <tbody>
                      {batch.jobs.map((job) => (
                        <tr key={job.id}>
                          <td>{stages[job.stage] || job.stage}</td>
                          <td>{job.row_count}</td>
                          <td>{stateNames[job.state] || job.state}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </details>
              )}
              <footer className="batch-actions">
                <button
                  type="button"
                  disabled={!!busy}
                  onClick={() =>
                    void act("下载批次清单", () =>
                      download(
                        `/batches/${batch.id}/manifest`,
                        `batch_${batch.id}_manifest.json`,
                      ),
                    )
                  }
                >
                  <Download size={15} /> 下载批次与结果清单
                </button>
                {batch.rounds.length > 0 && (
                  <button
                    type="button"
                    disabled={
                      !!busy ||
                      !batch.rounds.some((r) =>
                        r.runs.some(
                          (run) =>
                            ![
                              "completed",
                              "failed",
                              "cancelled",
                              "outcome_unknown",
                            ].includes(run.state),
                        ),
                      )
                    }
                    onClick={() =>
                      void act("停止批次后续执行", async () => {
                        setBatch(
                          await api<Batch>(
                            `/batches/${batch.id}/cancel`,
                            "POST",
                            {},
                          ),
                        );
                      })
                    }
                  >
                    <Square size={14} /> 停止后续处理
                  </button>
                )}
                <span>
                  真实云端调用 {batch.actual_cloud_calls} · 模型费用 $
                  {batch.actual_model_usd.toFixed(2)}
                </span>
              </footer>
            </>
          )}
        </>
      )}
    </section>
  );
}

import { useCallback, useEffect, useRef, useState } from "react";
import { FlaskConical, Play, RefreshCw, Square } from "lucide-react";
import { api, download, isAbortError } from "./api";
import type {
  FrozenGraphRequest,
  GraphConfiguration,
  GraphConversation,
  GraphTrace,
  OfflineGraphRun,
} from "./graph-types";
import {
  interruptSignature,
  confirmableOfflineState,
  messageError,
  offlineConfirmationIssue,
  TERMINAL_STATES,
} from "./graph-utils";
import { GraphRunDetails } from "./GraphRunDetails";
import { OutputReviewPanel } from "./OutputReviewPanel";
import { DeliveryArchivePanel } from "./DeliveryArchivePanel";
import { AutonomousAgentGate } from "./AutonomousAgentGate";

const WAIT_HUMAN_STATES = new Set([
  "awaiting_confirmation",
  "awaiting_human_review",
]);

function storageKey(conversationId: string, kind: string) {
  return `mouse-harness-langgraph-${kind}-v1:${conversationId}`;
}
function readStored(key: string) {
  try {
    return sessionStorage.getItem(key);
  } catch {
    return null;
  }
}
function store(key: string, value: string | null) {
  try {
    if (value === null) sessionStorage.removeItem(key);
    else sessionStorage.setItem(key, value);
  } catch {
    /* The server still owns the frozen plan if browser storage is unavailable. */
  }
}
function readPending(conversationId: string): FrozenGraphRequest | null {
  try {
    const value = JSON.parse(
      readStored(storageKey(conversationId, "request")) ?? "null",
    );
    if (
      value &&
      typeof value.text === "string" &&
      typeof value.request_id === "string" &&
      Number.isInteger(value.expected_config_revision)
    )
      return value;
  } catch {
    /* Ignore an incomplete local recovery record. */
  }
  return null;
}

export function GraphRunPanel({
  conversationId,
  configuration,
  configurationReady,
  onRefresh,
}: {
  conversationId: string;
  configuration: GraphConfiguration | null;
  configurationReady: boolean;
  onRefresh: () => Promise<void> | void;
}) {
  const [conversation, setConversation] = useState<GraphConversation | null>(
    null,
  );
  const [selectedId, setSelectedId] = useState("");
  const [trace, setTrace] = useState<GraphTrace | null>(null);
  const [requirement, setRequirement] = useState("");
  const [fixtureId, setFixtureId] = useState(
    () => readStored(storageKey(conversationId, "fixture")) ?? "",
  );
  const [pending, setPending] = useState(() => readPending(conversationId));
  const [acknowledged, setAcknowledged] = useState(false);
  const [busy, setBusy] = useState("");
  const [downloading, setDownloading] = useState("");
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [pollError, setPollError] = useState("");
  const [loading, setLoading] = useState(true);
  const mounted = useRef(true);
  const selectedRef = useRef(selectedId);
  const busyRef = useRef(false);
  const pendingRef = useRef(pending);
  const conversationSequence = useRef(0);
  const traceSequence = useRef(0);
  const refreshParent = useRef(onRefresh);
  refreshParent.current = onRefresh;

  const rememberPending = useCallback(
    (request: FrozenGraphRequest | null) => {
      pendingRef.current = request;
      setPending(request);
      store(
        storageKey(conversationId, "request"),
        request ? JSON.stringify(request) : null,
      );
    },
    [conversationId],
  );

  const loadConversation = useCallback(
    async (signal?: AbortSignal) => {
      const sequence = ++conversationSequence.current;
      const value = await api<GraphConversation>(
        `/conversations/${encodeURIComponent(conversationId)}`,
        "GET",
        undefined,
        { signal },
      );
      if (!mounted.current || sequence !== conversationSequence.current)
        return value;
      setConversation(value);
      setFixtureId((old) => {
        if (old && old !== value.input?.id) {
          store(storageKey(conversationId, "fixture"), null);
          return "";
        }
        return old;
      });
      const offline = value.runs.filter(
        (run) =>
          run.execution_mode === "offline_fixture" ||
          run.workflow_version === "langgraph_behavior_test_v1",
      );
      const recovered = pendingRef.current
        ? offline.find(
            (run) => run.request_id === pendingRef.current?.request_id,
          )
        : undefined;
      if (recovered) rememberPending(null);
      const next =
        recovered?.id ??
        (offline.some((run) => run.id === selectedRef.current)
          ? selectedRef.current
          : (offline[offline.length - 1]?.id ?? ""));
      selectedRef.current = next;
      setSelectedId(next);
      return value;
    },
    [conversationId, rememberPending],
  );

  const loadTrace = useCallback(
    async (runId: string, signal?: AbortSignal) => {
      const sequence = ++traceSequence.current;
      const value = await api<GraphTrace>(
        `/conversations/${encodeURIComponent(conversationId)}/runs/${encodeURIComponent(runId)}/graph`,
        "GET",
        undefined,
        { signal },
      );
      if (
        mounted.current &&
        sequence === traceSequence.current &&
        selectedRef.current === runId
      )
        setTrace(value);
      return value;
    },
    [conversationId],
  );

  useEffect(() => {
    mounted.current = true;
    const controller = new AbortController();
    void loadConversation(controller.signal)
      .catch((failure) => {
        if (mounted.current && !isAbortError(failure))
          setError(messageError(failure));
      })
      .finally(() => {
        if (mounted.current) setLoading(false);
      });
    return () => {
      mounted.current = false;
      controller.abort();
      conversationSequence.current++;
      traceSequence.current++;
    };
  }, [loadConversation]);

  useEffect(() => {
    setTrace(null);
    setAcknowledged(false);
    if (!selectedId) return;
    let active = true;
    const controller = new AbortController();
    void loadTrace(selectedId, controller.signal).catch((failure) => {
      if (active && !isAbortError(failure)) setPollError(messageError(failure));
    });
    return () => {
      active = false;
      controller.abort();
    };
  }, [selectedId, loadTrace]);

  const offlineRuns =
    conversation?.runs.filter(
      (run) =>
        run.execution_mode === "offline_fixture" ||
        run.workflow_version === "langgraph_behavior_test_v1",
    ) ?? [];
  const selectedRun = offlineRuns.find((run) => run.id === selectedId);
  const realTest =
    selectedRun?.workflow_version === "langgraph_behavior_test_v1";
  const activeRun =
    conversation?.runs.some((run) => !TERMINAL_STATES.has(run.state)) ?? false;
  const selectedActive =
    !!selectedRun && !TERMINAL_STATES.has(selectedRun.state);
  const selectedPolling =
    selectedActive && !WAIT_HUMAN_STATES.has(selectedRun!.state);
  const confirmationKey = interruptSignature(trace);
  useEffect(() => {
    setAcknowledged(false);
  }, [confirmationKey]);

  useEffect(() => {
    if (!selectedId || !selectedPolling) return;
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
        if (!busyRef.current) {
          await loadConversation(currentController.signal);
          if (
            active &&
            !currentController.signal.aborted &&
            selectedRef.current === selectedId
          )
            await loadTrace(selectedId, currentController.signal);
          if (active) setPollError("");
        }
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
  }, [selectedId, selectedPolling, loadConversation, loadTrace]);

  async function parentRefresh() {
    try {
      await refreshParent.current();
    } catch (failure) {
      if (mounted.current)
        setPollError(`操作已保存，主对话刷新失败：${messageError(failure)}`);
    }
  }
  async function act(label: string, action: () => Promise<void>) {
    if (busyRef.current) return;
    busyRef.current = true;
    conversationSequence.current++;
    traceSequence.current++;
    setBusy(label);
    setError("");
    setNotice("");
    try {
      await action();
    } catch (failure) {
      if (mounted.current) setError(messageError(failure));
    } finally {
      busyRef.current = false;
      if (mounted.current) setBusy("");
    }
  }
  async function refreshAll() {
    await loadConversation();
    if (selectedRef.current) await loadTrace(selectedRef.current);
  }
  async function attachFixture() {
    await act("正在创建合成验收素材", async () => {
      const value = await api<GraphConversation>(
        `/conversations/${encodeURIComponent(conversationId)}/graph-fixture`,
        "POST",
        {},
      );
      if (!mounted.current) return;
      if (!value.input?.id)
        throw new Error("服务端未返回合成素材编号，请刷新核对。");
      setConversation(value);
      setFixtureId(value.input.id);
      store(storageKey(conversationId, "fixture"), value.input.id);
      setNotice("合成验收素材已载入。填写要求后冻结计划，随后单独确认执行。");
      await parentRefresh();
    });
  }
  async function freezePlan() {
    if (
      !pendingRef.current &&
      (!configurationReady ||
        !configuration ||
        !fixtureId ||
        !requirement.trim())
    )
      return;
    await act("正在冻结离线计划", async () => {
      const request: FrozenGraphRequest = pendingRef.current ?? {
        text: requirement.trim(),
        expected_config_revision: configuration!.revision,
        request_id: crypto.randomUUID(),
      };
      rememberPending(request);
      const value = await api<{
        run: OfflineGraphRun;
        conversation: GraphConversation;
      }>(
        `/conversations/${encodeURIComponent(conversationId)}/graph-plan`,
        "POST",
        request,
      );
      if (!mounted.current) return;
      if (value.run.execution_mode !== "offline_fixture")
        throw new Error("返回的运行不是离线合成验收，请停止并检查服务端配置。");
      rememberPending(null);
      setConversation(value.conversation);
      selectedRef.current = value.run.id;
      setSelectedId(value.run.id);
      setAcknowledged(false);
      await loadTrace(value.run.id);
      setNotice("计划与提示词已冻结，执行仍在等待确认。请核对下方版本与哈希。");
      await parentRefresh();
    });
  }
  async function confirmRun() {
    if (
      !selectedRun ||
      !trace ||
      !acknowledged ||
      !confirmableOfflineState(trace.state)
    )
      return;
    const shownTrace = trace;
    const runId = selectedRun.id;
    await act("正在核对中断并确认离线执行", async () => {
      const fresh = await loadTrace(runId);
      if (!mounted.current || selectedRef.current !== runId) return;
      const issue = offlineConfirmationIssue(shownTrace, fresh);
      if (issue) {
        setAcknowledged(false);
        throw new Error(issue);
      }
      await api(
        `/conversations/${encodeURIComponent(conversationId)}/runs/${encodeURIComponent(runId)}/graph/confirm`,
        "POST",
        {
          graph_digest: fresh.graph_digest,
          confirm_offline: true,
          interrupt_id: fresh.interrupts[0].id,
        },
      );
      if (!mounted.current) return;
      setAcknowledged(false);
      await refreshAll();
      setNotice("已确认继续离线流程；后续进度以节点轨迹和实际产物为准。");
      await parentRefresh();
    });
  }
  async function cancelRun() {
    if (!selectedRun) return;
    const runId = selectedRun.id;
    await act("正在停止离线流程", async () => {
      await api(
        `/conversations/${encodeURIComponent(conversationId)}/runs/${encodeURIComponent(runId)}/cancel`,
        "POST",
        {},
      );
      if (!mounted.current) return;
      setAcknowledged(false);
      await refreshAll();
      await parentRefresh();
    });
  }
  async function downloadArtifact(artifactId: string) {
    setDownloading(artifactId);
    try {
      await download(
        `/conversations/${encodeURIComponent(conversationId)}/artifacts/${encodeURIComponent(artifactId)}/download`,
        `${realTest ? "real-candidate" : "offline-fixture"}-${artifactId.slice(0, 12)}.zip`,
      );
    } catch (failure) {
      if (mounted.current) setError(messageError(failure));
    } finally {
      if (mounted.current) setDownloading("");
    }
  }
  const fixtureReady = !!fixtureId && fixtureId === conversation?.input?.id;
  const hasInterrupt = !!trace?.interrupts.length;
  const accountingMismatch =
    selectedRun &&
    !realTest &&
    (selectedRun.provider_calls !== 0 ||
      (trace && (trace.cloud_calls !== 0 || trace.billed_usd !== 0)));

  return (
    <section
      className="graph-run-panel"
      aria-label={realTest ? "当前对话真实行为测试" : "当前对话离线验收"}
    >
      <div className="graph-section-heading">
        <div>
          <h3>{realTest ? "真实行为测试与逐片审核" : "在当前对话验收"}</h3>
          <p>
            {realTest
              ? "已单独授权的真实视频范围；行为判断依据视频，JSON读取权限以各自冻结计划为准。结果待你逐片确认。"
              : "使用本机生成的固定合成素材，冻结要求后再确认执行。"}
          </p>
        </div>
        <button
          type="button"
          disabled={!!busy || loading}
          onClick={() => void act("正在刷新离线记录", refreshAll)}
        >
          <RefreshCw size={15} aria-hidden="true" />
          {realTest ? "刷新真实测试记录" : "刷新离线记录"}
        </button>
      </div>
      {error && (
        <p className="graph-error" role="alert">
          {error}
        </p>
      )}
      {pollError && (
        <p className="graph-error" role="status">
          {pollError}
        </p>
      )}
      {notice && (
        <p className="graph-notice" role="status">
          {notice}
        </p>
      )}
      {busy && <p role="status">{busy}…</p>}
      {loading && <p role="status">正在读取当前对话…</p>}
      {!loading && conversation && !realTest && (
        <>
          <div className="graph-fixture-row">
            <button
              type="button"
              disabled={!!busy || activeRun || !!pending}
              onClick={() => void attachFixture()}
            >
              <FlaskConical size={16} aria-hidden="true" />
              载入合成验收素材
            </button>
            <span>
              {fixtureReady ? "已载入本次合成素材" : "请先载入合成素材"}
            </span>
          </div>
          <p className="graph-hint">
            该操作会切换本对话的当前输入。原素材保留；服务端只允许已登记且哈希匹配的合成素材进入本离线图。
          </p>
          <label className="graph-requirement">
            离线验收要求
            <textarea
              rows={3}
              maxLength={8000}
              placeholder="例如：在前2秒合成片段中验证追逐候选、按提示词确定裁剪边界并导出四文件。"
              value={pending?.text ?? requirement}
              disabled={!!busy || !!pending || activeRun}
              onChange={(event) => setRequirement(event.target.value)}
            />
          </label>
          {!configurationReady && (
            <p className="graph-hint">
              新计划需要使用已发布且没有待发布修改的配置。先在上方校验并发布当前配置。
            </p>
          )}
          <div className="graph-actions">
            <button
              type="button"
              className="primary"
              disabled={
                !!busy ||
                activeRun ||
                (!pending &&
                  (!configurationReady || !fixtureReady || !requirement.trim()))
              }
              onClick={() => void freezePlan()}
            >
              {pending ? "重试同一冻结请求" : "冻结离线计划"}
            </button>
            {pending && (
              <button
                type="button"
                disabled={!!busy}
                onClick={() => void act("正在核对上次冻结结果", refreshAll)}
              >
                核对上次冻结结果
              </button>
            )}
            {pending && (
              <button
                type="button"
                disabled={!!busy}
                onClick={() => {
                  rememberPending(null);
                  setNotice(
                    "已清除本地重试记录。若服务器已保存运行，它仍会显示并等待单独确认。",
                  );
                }}
              >
                清除本地重试记录
              </button>
            )}
          </div>
          <p className="graph-hint">
            冻结操作不会执行流程。连接中断后可用同一请求编号核对或重试，不会自动确认运行。
          </p>
        </>
      )}
      {!!offlineRuns.length && (
        <>
          <label className="graph-run-selector">
            {realTest ? "真实测试记录" : "离线运行记录"}
            <select
              disabled={!!busy}
              value={selectedId}
              onChange={(event) => {
                selectedRef.current = event.target.value;
                setSelectedId(event.target.value);
                setTrace(null);
                setAcknowledged(false);
                setError("");
              }}
            >
              {[...offlineRuns].reverse().map((run) => (
                <option key={run.id} value={run.id}>
                  {run.id.slice(0, 12)} · {run.phase_label ?? run.state}
                </option>
              ))}
            </select>
          </label>
          {accountingMismatch && (
            <p className="graph-error" role="alert">
              本记录出现非零云端调用或费用，已阻止离线确认，请核对服务端账本。
            </p>
          )}
          {selectedRun && (
            <>
              <AutonomousAgentGate
                key={selectedRun.id}
                conversationId={conversationId}
                run={selectedRun}
                trace={trace}
                disabled={!!busy}
                onQueued={async () => {
                  await refreshAll();
                  await parentRefresh();
                }}
              />
              {hasInterrupt &&
                trace &&
                !realTest &&
                !trace.interrupts.some(
                  (i) => i.value.kind === "human_event_review",
                ) && (
                  <div className="graph-confirmation">
                    <strong>
                      {trace.interrupts.some(
                        (item) => item.value.kind === "human_review",
                      )
                        ? "流程正在等待人工继续确认"
                        : "离线计划正在等待执行确认"}
                    </strong>
                    {trace.interrupts.map((item) => (
                      <div key={item.id}>
                        <p>{item.value.message}</p>
                        <p className="graph-hash">
                          冻结提示词 SHA-256：
                          <code>{item.value.prompt_sha256}</code>
                        </p>
                      </div>
                    ))}
                    <p className="graph-hash">
                      冻结图 SHA-256：<code>{trace.graph_digest}</code>
                    </p>
                    <label className="graph-checkbox">
                      <input
                        type="checkbox"
                        checked={acknowledged}
                        disabled={!!busy || !!accountingMismatch}
                        onChange={(event) =>
                          setAcknowledged(event.target.checked)
                        }
                      />
                      <span>
                        我确认仅继续此合成素材的离线流程，云端调用与计费均为
                        0。此操作不确认身份或行为准确性。
                      </span>
                    </label>
                    <button
                      type="button"
                      className="primary"
                      disabled={
                        !!busy ||
                        !acknowledged ||
                        !!accountingMismatch ||
                        !confirmableOfflineState(trace.state)
                      }
                      onClick={() => void confirmRun()}
                    >
                      <Play size={15} aria-hidden="true" />
                      {trace.interrupts.some(
                        (item) => item.value.kind === "human_review",
                      )
                        ? "确认继续离线流程"
                        : "确认运行离线验收"}
                    </button>
                  </div>
                )}
              {selectedActive && (
                <button
                  type="button"
                  disabled={!!busy}
                  onClick={() => void cancelRun()}
                >
                  <Square size={14} aria-hidden="true" />
                  {realTest ? "停止后续步骤" : "停止此离线流程"}
                </button>
              )}
              <GraphRunDetails
                conversationId={conversationId}
                run={selectedRun}
                trace={trace}
                downloading={downloading}
                onDownload={(id) => void downloadArtifact(id)}
              />
              <DeliveryArchivePanel
                conversationId={conversationId}
                runId={selectedRun.id}
                revision={`${selectedRun.state}:${trace?.nodes.length ?? 0}`}
              />
              <OutputReviewPanel
                conversationId={conversationId}
                runId={selectedRun.id}
                trace={trace}
                onSubmitted={refreshAll}
              />
            </>
          )}
        </>
      )}
    </section>
  );
}

import { memo, useCallback, useEffect, useRef, useState } from "react";
import type { GraphTrace } from "./graph-types";
import { OutputReviewVideo } from "./OutputReviewVideo";

type Role = { role_name: string; track_ids: number[] };
type Target = {
  output_id: string;
  behavior: string;
  mouse_ids: number[];
  participants: Role[];
  preview_url: string;
  audit: {
    passed: boolean;
    sha256: string;
    frame_count: number;
    checks: string[];
    clip_overlap?: { status: string; participants_complete: boolean };
  };
  publication: { decision: string; training_ready: boolean } | null;
};
type ReviewData = {
  outputs: Target[];
  review_kind: "offline_software" | "human_behavior";
  role_names: Record<string, string[]>;
};
type Choice = {
  decision: "" | "accept" | "reject";
  ids: string;
  roleIds: Record<string, string>;
  directionUnresolved: boolean;
};

const API_BASE = "/api/v1";
const EMPTY_ROLE_NAMES: string[] = [];
export const REVIEW_LOAD_TIMEOUT_MS = 15_000;
export const REVIEW_SUBMIT_TIMEOUT_MS = 30_000;
export const REVIEW_REFRESH_TIMEOUT_MS = 15_000;
export const AUTO_OPEN_LIMIT = 6;

function isAbortError(error: unknown): boolean {
  return error instanceof Error && error.name === "AbortError";
}

export async function fetchReviewJson<T>(
  path: string,
  options: {
    method?: "GET" | "POST";
    body?: unknown;
    signal?: AbortSignal;
    timeoutMs?: number;
    fetchImpl?: typeof fetch;
  } = {},
): Promise<T> {
  const {
    method = "GET",
    body,
    signal: externalSignal,
    timeoutMs = method === "POST"
      ? REVIEW_SUBMIT_TIMEOUT_MS
      : REVIEW_LOAD_TIMEOUT_MS,
    fetchImpl = fetch,
  } = options;
  const maxAttempts = method === "GET" ? 2 : 1;

  for (let attempt = 0; attempt < maxAttempts; attempt += 1) {
    if (externalSignal?.aborted) {
      const abortErr = new Error("Aborted");
      abortErr.name = "AbortError";
      throw abortErr;
    }
    const controller = new AbortController();
    let timedOut = false;
    const onExternalAbort = () => controller.abort();
    externalSignal?.addEventListener("abort", onExternalAbort, { once: true });
    const timer = globalThis.setTimeout(() => {
      timedOut = true;
      controller.abort();
    }, timeoutMs);
    try {
      const response = await fetchImpl(`${API_BASE}${path}`, {
        method,
        headers:
          body !== undefined
            ? { "Content-Type": "application/json" }
            : undefined,
        body: body === undefined ? undefined : JSON.stringify(body),
        signal: controller.signal,
        cache: "no-store",
      });
      if (!response.ok) {
        const data = await response
          .json()
          .catch(() => ({ message: `服务请求失败 (${response.status})` }));
        throw new Error(data.message || "请求失败");
      }
      return (await response.json()) as T;
    } catch (error) {
      if (externalSignal?.aborted) {
        const abortErr = new Error("Aborted");
        abortErr.name = "AbortError";
        throw abortErr;
      }
      if (timedOut) {
        throw new Error(
          method === "POST"
            ? "提交审核超时，请先刷新核对服务端是否已记录，再决定是否重试。"
            : "读取审核列表超时，本地服务可能处于空闲断连状态，请重试。",
        );
      }
      if (attempt === 0 && method === "GET" && error instanceof TypeError) {
        continue;
      }
      throw error;
    } finally {
      globalThis.clearTimeout(timer);
      externalSignal?.removeEventListener("abort", onExternalAbort);
    }
  }
  throw new Error("请求未完成，请重试。");
}

export async function awaitWithTimeout<T>(
  promise: Promise<T>,
  timeoutMs: number,
  timeoutMessage: string,
): Promise<T> {
  let timer: ReturnType<typeof setTimeout> | undefined;
  try {
    return await Promise.race([
      promise,
      new Promise<never>((_resolve, reject) => {
        timer = globalThis.setTimeout(
          () => reject(new Error(timeoutMessage)),
          timeoutMs,
        );
      }),
    ]);
  } finally {
    if (timer !== undefined) {
      globalThis.clearTimeout(timer);
    }
  }
}

export function buildInitialOpenMap(
  outputs: Pick<Target, "output_id">[],
  hasGate: boolean,
): Record<string, boolean> {
  if (!hasGate) return {};
  const openAll = outputs.length <= AUTO_OPEN_LIMIT;
  return Object.fromEntries(
    outputs.map((item, index) => [item.output_id, openAll || index === 0]),
  );
}

function buildDefaultChoice(target: Target): Choice {
  return {
    decision: "",
    ids: target.mouse_ids.join(", "),
    directionUnresolved: target.participants.some(
      (p) => p.role_name === "ContactPairParticipant_DirectionUnresolved",
    ),
    roleIds: Object.fromEntries(
      target.participants.map((r) => [r.role_name, String(r.track_ids[0])]),
    ),
  };
}

const OutputReviewCard = memo(function OutputReviewCard({
  target,
  base,
  choice,
  hasGate,
  busy,
  roleNames,
  isOpen,
  onToggleOpen,
  onChangeChoice,
}: {
  target: Target;
  base: string;
  choice: Choice | undefined;
  hasGate: boolean;
  busy: boolean;
  roleNames: string[];
  isOpen: boolean;
  onToggleOpen: (outputId: string, open: boolean) => void;
  onChangeChoice: (outputId: string, next: Partial<Choice>) => void;
}) {
  return (
    <details
      className="graph-prompt-stage"
      open={isOpen}
      onToggle={(event) =>
        onToggleOpen(target.output_id, event.currentTarget.open)
      }
    >
      <summary>
        {target.behavior} · 程序审核 {target.audit.passed ? "通过" : "失败"} ·{" "}
        {target.audit.frame_count}帧
      </summary>
      {isOpen && (
        <OutputReviewVideo
          previewUrl={target.preview_url}
          overlayUrl={`${base}/${target.output_id}/overlay`}
        />
      )}
      <p className="graph-hash">审核SHA-256：{target.audit.sha256}</p>
      {target.audit.clip_overlap && (
        <p className="graph-hint">
          裁剪重叠：
          {target.audit.clip_overlap.participants_complete
            ? "已按已知参与ID检查，发布前再次核验"
            : "参与ID未完整，需补齐后才能核验并发布正式版本"}
          。
        </p>
      )}
      <p>
        <a
          href={`${API_BASE}${base}/${target.output_id}/json-preview`}
          target="_blank"
          rel="noreferrer"
        >
          查看三个JSON代码块
        </a>
        {" · "}
        <a href={`${API_BASE}${base}/${target.output_id}/download`}>
          下载待审四文件
        </a>
      </p>
      {hasGate && !target.publication && choice && (
        <fieldset className="graph-fields" disabled={busy}>
          <label>
            本片段审核决定
            <select
              value={choice.decision}
              onChange={(e) =>
                onChangeChoice(target.output_id, {
                  decision: e.target.value as Choice["decision"],
                })
              }
            >
              <option value="">请选择</option>
              <option value="accept">通过</option>
              <option value="reject">拒绝</option>
            </select>
          </label>
          {choice.decision === "accept" && (
            <>
              <label>
                参与者视觉ID（逗号分隔）
                <input
                  value={choice.ids}
                  onChange={(e) =>
                    onChangeChoice(target.output_id, { ids: e.target.value })
                  }
                />
              </label>
              {target.behavior === "Snout-head_contact" && (
                <label className="graph-checkbox">
                  <input
                    type="checkbox"
                    checked={choice.directionUnresolved}
                    onChange={(e) =>
                      onChangeChoice(target.output_id, {
                        directionUnresolved: e.target.checked,
                      })
                    }
                  />
                  面对面互嗅，方向无法区分
                </label>
              )}
              {!choice.directionUnresolved &&
                roleNames.map((name) => (
                  <label key={name}>
                    {name} 对应的视觉ID
                    <select
                      value={choice.roleIds[name] ?? ""}
                      onChange={(e) =>
                        onChangeChoice(target.output_id, {
                          roleIds: {
                            ...choice.roleIds,
                            [name]: e.target.value,
                          },
                        })
                      }
                    >
                      <option value="">请核对</option>
                      {choice.ids
                        .split(/[,，\s]+/)
                        .filter(Boolean)
                        .map((id) => (
                          <option key={id} value={id}>
                            {id}
                          </option>
                        ))}
                    </select>
                  </label>
                ))}
            </>
          )}
        </fieldset>
      )}
      {target.publication && (
        <p>
          {target.publication.decision === "rejected" ? (
            "此样本已拒绝"
          ) : (
            <>
              {target.publication.training_ready
                ? "真实人审通过"
                : "软件验收版本，仍待真实人审"}
              {" · "}
              <a
                href={`${API_BASE}${base}/${target.output_id}/download?version=reviewed`}
              >
                下载审核版本四文件
              </a>
              {" · "}
              <a
                href={`${API_BASE}${base}/${target.output_id}/json-preview?version=reviewed`}
                target="_blank"
                rel="noreferrer"
              >
                查看审核版JSON
              </a>
            </>
          )}
        </p>
      )}
    </details>
  );
});

export function OutputReviewPanel({
  conversationId,
  runId,
  trace,
  onSubmitted,
}: {
  conversationId: string;
  runId: string;
  trace: GraphTrace | null;
  onSubmitted: () => Promise<void>;
}) {
  const [data, setData] = useState<ReviewData | null>(null);
  const [choices, setChoices] = useState<Record<string, Choice>>({});
  const [openIds, setOpenIds] = useState<Record<string, boolean>>({});
  const [reviewer, setReviewer] = useState("");
  const [note, setNote] = useState("");
  const [acknowledged, setAcknowledged] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [reloadNonce, setReloadNonce] = useState(0);

  const mountedRef = useRef(true);
  const busyRef = useRef(false);
  const loadedScopeRef = useRef("");
  const loadedBaseRef = useRef("");

  const base = `/conversations/${conversationId}/runs/${runId}/output-review`;
  const gate = trace?.interrupts.find(
    (i) => i.value.kind === "human_event_review",
  );
  const gateId = gate?.id ?? "";
  const scopeKey = `${base}|${gateId}`;

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    let active = true;
    if (loadedBaseRef.current !== base) {
      loadedBaseRef.current = base;
      loadedScopeRef.current = "";
      setData(null);
      setChoices({});
      setOpenIds({});
      setAcknowledged(false);
      setError("");
    }
    void fetchReviewJson<ReviewData>(base, {
      method: "GET",
      signal: controller.signal,
    })
      .then((value) => {
        if (!active || controller.signal.aborted) return;
        const sameScope = loadedScopeRef.current === scopeKey;
        loadedScopeRef.current = scopeKey;
        setError("");
        setData(value);
        setChoices((prev) =>
          Object.fromEntries(
            value.outputs.map((t) => [
              t.output_id,
              sameScope && prev[t.output_id]
                ? prev[t.output_id]
                : buildDefaultChoice(t),
            ]),
          ),
        );
        if (!sameScope) {
          setOpenIds(buildInitialOpenMap(value.outputs, Boolean(gateId)));
          setAcknowledged(false);
        }
      })
      .catch((e) => {
        if (!active || controller.signal.aborted || isAbortError(e)) return;
        setError(e instanceof Error ? e.message : String(e));
      });
    return () => {
      active = false;
      controller.abort();
    };
  }, [base, trace?.state, gateId, scopeKey, reloadNonce]);

  const handleToggleOpen = useCallback((outputId: string, open: boolean) => {
    setOpenIds((prev) => {
      if (Boolean(prev[outputId]) === open) return prev;
      return { ...prev, [outputId]: open };
    });
  }, []);

  const handleChangeChoice = useCallback(
    (outputId: string, next: Partial<Choice>) => {
      setChoices((old) => {
        const current = old[outputId];
        if (!current) return old;
        return {
          ...old,
          [outputId]: { ...current, ...next },
        };
      });
    },
    [],
  );

  if (!data?.outputs.length) {
    return error ? (
      <div className="graph-error" role="alert">
        <p>{error}</p>
        <button
          type="button"
          onClick={() => setReloadNonce((value) => value + 1)}
        >
          重试加载审核列表
        </button>
      </div>
    ) : null;
  }

  const pendingTargets = data.outputs.filter((t) => !t.publication);

  async function submit() {
    if (!data || !gate || !trace || busyRef.current) return;
    busyRef.current = true;
    setBusy(true);
    setError("");
    let submitted = false;
    try {
      const decisions = pendingTargets.map((t) => {
        const choice = choices[t.output_id];
        if (!choice) {
          throw new Error(`片段 ${t.output_id} 缺少审核决定，请重新核对。`);
        }
        const ids = choice.ids
          .split(/[,，\s]+/)
          .filter(Boolean)
          .map(Number);
        const names = data.role_names[t.behavior] ?? [];
        return {
          output_id: t.output_id,
          audit_sha256: t.audit.sha256,
          decision: choice.decision,
          mouse_ids: choice.decision === "reject" ? [] : ids,
          participants:
            choice.decision === "reject"
              ? []
              : t.behavior === "Together"
                ? [{ role_name: "TogetherPairParticipant", track_ids: ids }]
                : t.behavior === "Snout-head_contact" &&
                    choice.directionUnresolved
                  ? [
                      {
                        role_name: "ContactPairParticipant_DirectionUnresolved",
                        track_ids: ids,
                      },
                    ]
                  : names.map((name) => ({
                      role_name: name,
                      track_ids: [Number(choice.roleIds[name])],
                    })),
        };
      });
      await fetchReviewJson(base, {
        method: "POST",
        body: {
          graph_digest: trace.graph_digest,
          interrupt_id: gate.id,
          review_kind: data.review_kind,
          reviewer_label: reviewer,
          note,
          confirm_review: acknowledged,
          decisions,
        },
      });
      submitted = true;
      await awaitWithTimeout(
        Promise.resolve(onSubmitted()),
        REVIEW_REFRESH_TIMEOUT_MS,
        "审核决定已提交，但刷新运行状态超时，请点击上方刷新核对。",
      );
    } catch (e) {
      if (!mountedRef.current) return;
      const message = e instanceof Error ? e.message : String(e);
      setError(
        submitted && !message.includes("审核决定已提交")
          ? `审核决定已提交，但刷新运行状态失败：${message}`
          : message,
      );
    } finally {
      busyRef.current = false;
      if (mountedRef.current) {
        setBusy(false);
      }
    }
  }

  return (
    <section className="graph-confirmation" aria-label="逐片输出审核">
      <h3>
        输出审核 ·{" "}
        {data.review_kind === "offline_software"
          ? "合成素材软件验收"
          : "真实行为人工复核"}
      </h3>
      <p>
        逐片核对行为、边界和参与者。拒绝的样本保留候选与记录，不进入审核通过版本。
      </p>
      <p className="graph-hint">
        审核人标记和确认属于本机用户提交的声明；系统记录操作与版本，不认证审核人身份，也不自动证明行为结论正确。
      </p>
      {data.review_kind === "offline_software" && (
        <p>
          本轮确认仅验证软件流程，输出仍 requires_review=true，不会标记
          human_confirmed。
        </p>
      )}
      {gate && data.outputs.length > AUTO_OPEN_LIMIT && (
        <p className="graph-hint">
          共 {data.outputs.length}{" "}
          个片段，默认仅展开首片以节省视频解码资源；点击各片段标题可按需展开核对。
        </p>
      )}
      {data.outputs.map((t) => (
        <OutputReviewCard
          key={t.output_id}
          target={t}
          base={base}
          choice={choices[t.output_id]}
          hasGate={Boolean(gate)}
          busy={busy}
          roleNames={data.role_names[t.behavior] ?? EMPTY_ROLE_NAMES}
          isOpen={Boolean(openIds[t.output_id])}
          onToggleOpen={handleToggleOpen}
          onChangeChoice={handleChangeChoice}
        />
      ))}
      {gate && (
        <fieldset className="graph-fields" disabled={busy}>
          <label>
            审核人标记
            <input
              value={reviewer}
              maxLength={100}
              onChange={(e) => setReviewer(e.target.value)}
            />
          </label>
          <label>
            审核说明
            <textarea
              value={note}
              maxLength={1600}
              onChange={(e) => setNote(e.target.value)}
            />
          </label>
          <label className="graph-checkbox">
            <input
              type="checkbox"
              checked={acknowledged}
              onChange={(e) => setAcknowledged(e.target.checked)}
            />
            我已核对上述片段、边界及角色，并确认所选决定。
          </label>
          <button
            type="button"
            disabled={
              busy ||
              !acknowledged ||
              !reviewer.trim() ||
              !note.trim() ||
              pendingTargets.some(
                (t) => !choices[t.output_id]?.decision || !t.audit.passed,
              )
            }
            onClick={() => void submit()}
          >
            {busy ? "正在记录决定…" : "记录逐片决定并继续"}
          </button>
        </fieldset>
      )}
      {error && (
        <p className="graph-error" role="alert">
          {error}
        </p>
      )}
    </section>
  );
}

import { useEffect, useRef, useState } from "react";
import { Play } from "lucide-react";
import { api } from "./api";
import type { GraphTrace, OfflineGraphRun } from "./graph-types";
import { interruptSignature, messageError } from "./graph-utils";

type AgentRun = OfflineGraphRun & {
  agent_runtime?: string;
  cancel_requested?: boolean;
};
const WAITING = new Set([
  "awaiting_confirmation",
  "awaiting_human_review",
  "interrupted",
]);

export function AutonomousAgentGate({
  conversationId,
  run,
  trace,
  disabled,
  onQueued,
}: {
  conversationId: string;
  run: AgentRun;
  trace: GraphTrace | null;
  disabled: boolean;
  onQueued: () => Promise<void> | void;
}) {
  const [consent, setConsent] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [queued, setQueued] = useState(false);
  const mounted = useRef(true);
  const busyRef = useRef(false);
  const signature = interruptSignature(trace);
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);
  useEffect(() => {
    setConsent(false);
    setError("");
    setQueued(false);
  }, [run.id, signature]);
  if (
    run.agent_runtime !== "google_sdk_interactions_v1" ||
    run.execution_mode !== "vertex_ai" ||
    run.cancel_requested ||
    !WAITING.has(run.state) ||
    !trace ||
    !WAITING.has(trace.state) ||
    trace.run_id !== run.id ||
    trace.interrupts.length !== 1 ||
    trace.interrupts[0].value.kind !== "human_review"
  )
    return null;
  const shown = trace;

  async function continueGate() {
    if (!consent || disabled || busyRef.current || queued) return;
    busyRef.current = true;
    setBusy(true);
    setError("");
    try {
      const fresh = await api<GraphTrace>(
        `/conversations/${encodeURIComponent(conversationId)}/runs/${encodeURIComponent(run.id)}/graph`,
      );
      if (!mounted.current) return;
      if (interruptSignature(fresh) !== signature) {
        setConsent(false);
        throw new Error("当前人工确认点已改变，请刷新并核对新停点。");
      }
      await api(
        `/conversations/${encodeURIComponent(conversationId)}/runs/${encodeURIComponent(run.id)}/autonomous-agent/continue-gate`,
        "POST",
        {
          graph_digest: fresh.graph_digest,
          interrupt_id: fresh.interrupts[0].id,
          confirm_gate: true,
        },
      );
      if (!mounted.current) return;
      setConsent(false);
      setQueued(true);
      await Promise.resolve()
        .then(onQueued)
        .catch((failure) => {
          if (mounted.current)
            setError(`已确认排队，状态刷新失败：${messageError(failure)}`);
        });
    } catch (failure) {
      if (mounted.current) setError(messageError(failure));
    } finally {
      busyRef.current = false;
      if (mounted.current) setBusy(false);
    }
  }

  return (
    <div className="graph-confirmation" aria-label="Gemini流程人工继续确认">
      <strong>Gemini流程正在等待人工继续确认</strong>
      <p>{shown.interrupts[0].value.message}</p>
      <p className="graph-hash">
        冻结图 SHA-256：<code>{shown.graph_digest}</code>
      </p>
      <p className="graph-hash">
        冻结提示词 SHA-256：
        <code>{shown.interrupts[0].value.prompt_sha256}</code>
      </p>
      <label className="graph-checkbox">
        <input
          type="checkbox"
          checked={consent}
          disabled={disabled || busy || queued}
          onChange={(event) => setConsent(event.target.checked)}
        />
        <span>
          我确认放行当前流程人工节点，继续本轮已授权的Gemini云端范围和费用策略；此操作不代替逐片人工审核，也不确认行为或身份准确性。
        </span>
      </label>
      <button
        type="button"
        className="primary"
        disabled={!consent || disabled || busy || queued}
        onClick={() => void continueGate()}
      >
        <Play size={15} aria-hidden="true" />
        继续本轮Gemini流程
      </button>
      {queued && <p role="status">当前人工节点已确认，等待后台继续。</p>}
      {error && (
        <p role="alert" className="graph-error">
          {error}
        </p>
      )}
    </div>
  );
}

import { useEffect, useState } from "react";
import { ArrowRight, RefreshCw, X } from "lucide-react";
import { api } from "./api";
import "./harness-workflow.css";
import { HarnessSystemPrompts } from "./HarnessSystemPrompts";

type Profile = { api_version: string; media_processing: string; model: string };
type Stage = { id: string; title: string; status: string; detail: string };
type Workflow = {
  identity_policy?: "repair" | "preserve_visual_ids";
  configured_profile: Profile;
  native_agentic_live_runs_completed: number;
  full_identity_workflow_ready: boolean;
  multi_turn_video_continuation_ready: boolean;
  target_stages: Stage[];
  return_rules: string[];
  candidate_path: string[];
  last_run: null | {
    identity_policy?: "repair" | "preserve_visual_ids";
    id: string;
    state: string;
    phase_label: string;
    execution_mode: string;
    provider_profile: Profile | null;
    profile_recorded: boolean;
    provider_calls: number;
    coverage_seconds: number;
    requested_seconds: number;
    estimated_cost_usd: number | null;
    reserved_usd: number;
    artifacts: number;
    stages: Stage[];
    workflow_version?: string | null;
    identity_repaired: boolean;
    application_refine_loop_executed: boolean;
    error_message?: string;
  };
};

const LABELS: Record<string, string> = {
  implemented: "模块已接通",
  partial: "部分接通",
  not_implemented: "尚未接通",
  passed: "有完成记录",
  running: "进行中",
  failed: "未通过",
  pending: "无完成记录",
  unknown: "结果待核对",
  skipped: "已跳过",
};

function StageRow({ stages }: { stages: Stage[] }) {
  return (
    <ol className="harness-workflow-row">
      {stages.map((stage, index) => (
        <li key={stage.id}>
          <div className={`harness-workflow-node is-${stage.status}`}>
            <span>
              {String(index + 1).padStart(2, "0")} ·{" "}
              {LABELS[stage.status] || stage.status}
            </span>
            <strong>{stage.title}</strong>
            <p>{stage.detail}</p>
          </div>
          {index < stages.length - 1 && (
            <ArrowRight size={16} aria-hidden="true" />
          )}
        </li>
      ))}
    </ol>
  );
}

export function HarnessWorkflow({
  conversationId,
  refreshKey,
  onClose,
}: {
  conversationId: string;
  refreshKey?: string;
  onClose: () => void;
}) {
  const [data, setData] = useState<Workflow | null>(null);
  const [error, setError] = useState("");
  const [revision, setRevision] = useState(0);
  useEffect(() => {
    let active = true;
    setError("");
    void api<Workflow>(
      `/harness/workflow${conversationId ? `?conversation_id=${encodeURIComponent(conversationId)}` : ""}`,
    )
      .then((value) => {
        if (active) setData(value);
      })
      .catch((failure) => {
        if (active) setError((failure as Error).message);
      });
    return () => {
      active = false;
    };
  }, [conversationId, refreshKey, revision]);
  return (
    <section
      className="harness-workflow-panel"
      aria-label="Harness目标流程与实际运行"
    >
      <div className="harness-workflow-heading">
        <div>
          <strong>Harness 工作流</strong>
          <p>
            目标主链、当前执行路径和运行账本分别展示。横向阅读，可左右滚动。
          </p>
        </div>
        <div>
          <button
            aria-label="刷新工作流"
            onClick={() => setRevision((value) => value + 1)}
          >
            <RefreshCw size={16} />
          </button>
          <button aria-label="关闭工作流" onClick={onClose}>
            <X size={17} />
          </button>
        </div>
      </div>
      {error && <p role="alert">{error}</p>}
      {!data && !error && <p role="status">正在读取工作流与运行记录…</p>}
      {data && (
        <>
          <p className="harness-workflow-profile">
            新计划配置：
            <b>
              {data.configured_profile.api_version} ·{" "}
              {data.configured_profile.media_processing}
            </b>{" "}
            · {data.configured_profile.model}
          </p>
          <p className="harness-workflow-note">
            {data.identity_policy === "preserve_visual_ids"
              ? "当前采用提示词识别与裁剪流程，保留原始跟踪ID，不执行身份修正和复核。LangGraph页面当前进行离线软件验收，结果仍需人工复核。"
              : `历史身份优先模式：身份提案、独立复核、行为识别和裁剪精查。真实动态云端验收完成 ${data.native_agentic_live_runs_completed} 次，结果仍需人工复核。`}
          </p>
          <h3>当前主流程</h3>
          <StageRow stages={data.target_stages} />
          <HarnessSystemPrompts />
          <p className="harness-workflow-return">
            回退规则：{data.return_rules.join(" ")}
          </p>
          <h3>新计划的实际执行路径</h3>
          <p className="harness-workflow-path">
            {data.candidate_path.join(" → ")}
          </p>
          <p>
            {data.identity_policy === "preserve_visual_ids"
              ? "逐行为的识别与裁剪说明进入系统提示词。精查给出明确起止边界，工具按对应源帧裁剪，输出保留原始ID。新增证据后重新识别行为。"
              : "历史运行继续使用已冻结的身份优先流程与提示词，不按当前设置重写。"}
          </p>
          <h3>
            {conversationId ? "当前对话最近一次运行" : "工作空间最近一次运行"}
          </h3>
          {!data.last_run ? (
            <p>尚无运行记录；上面的配置不代表已经执行。</p>
          ) : (
            <>
              <p className="harness-workflow-run-title">
                {data.last_run.phase_label} ·{" "}
                {data.last_run.coverage_seconds.toFixed(2)} /{" "}
                {data.last_run.requested_seconds.toFixed(2)} 秒 ·{" "}
                {data.last_run.provider_calls} 次生成 ·{" "}
                {data.last_run.artifacts} 个片段
              </p>
              <p>
                {data.last_run.provider_profile
                  ? `本次记录的配置：${data.last_run.provider_profile.api_version} · ${data.last_run.provider_profile.media_processing}`
                  : "历史运行未记录API配置，不能按当前设置反推为v1beta1。"}
              </p>
              {data.last_run.execution_mode === "test_transport" && (
                <p className="harness-workflow-note">
                  这是模拟供应商软件验收记录，不是模型或动物行为结论。
                </p>
              )}
              <StageRow stages={data.last_run.stages} />
              <p>
                节点表示已有的阶段证据；整体完成范围以覆盖时间和运行终态为准。
                {data.last_run.identity_policy === "preserve_visual_ids"
                  ? ` 本次保留原始ID；裁剪精查：${data.last_run.application_refine_loop_executed ? "有记录" : "未执行或未完成"}。`
                  : data.last_run.workflow_version
                    ? ` 本次身份提交：${data.last_run.identity_repaired ? "有记录" : "未完成"}；裁剪精查：${data.last_run.application_refine_loop_executed ? "有记录" : "未完成"}。`
                    : " 这是旧候选路径记录，没有执行AI身份修复和独立精查。"}
              </p>
              {data.last_run.error_message && (
                <p role="status">{data.last_run.error_message}</p>
              )}
              <details>
                <summary>运行标识与费用</summary>
                <p>运行 {data.last_run.id}</p>
                <p>
                  状态 {data.last_run.state} · 模型估算{" "}
                  {data.last_run.estimated_cost_usd === null
                    ? "未知"
                    : `$${data.last_run.estimated_cost_usd.toFixed(6)}`}{" "}
                  · 预留 ${data.last_run.reserved_usd.toFixed(6)}
                </p>
              </details>
            </>
          )}
        </>
      )}
    </section>
  );
}

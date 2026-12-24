import { useEffect, useRef, useState } from "react";
import { Sparkles } from "lucide-react";
import { api } from "./api";
import type { AgentDiagnosticScope } from "./graph-types";

type AgentPreview = {
  plan_id: string;
  preview_sha256: string;
  input_files: { name: string; sha256: string }[];
  configuration_revision: number;
  graph_sha256: string;
  prompt_sha256: string;
  model: string;
  thinking_level: "LOW" | "MEDIUM" | "HIGH";
  range_seconds: [number, number];
  frame_count: number;
  output_layout: "behavior_clip_folders_v1";
  behaviors: { id: string; name: string }[];
  cloud_destination: { project_id: string; bucket_name: string };
  budget_usd: number | null;
  pricing: { input_per_million_usd: number; output_per_million_usd: number };
  recovery_rules: string[];
  agent_fault_policy?: "gemini_supervisor_v1";
  sdk_protocol?: "typed_tool_content_v1";
  diagnostic_scope?: AgentDiagnosticScope;
  unknown_calls: {
    table: string;
    call_id: string;
    run_id: string;
    request_sha256: string | null;
    source_video_sha256: string;
    start_frame: number;
    end_frame: number;
    reserved_usd: number;
  }[];
  independent_retest: boolean;
  acknowledged_unknown_calls: unknown[];
  acknowledged_unknown_calls_sha256: string | null;
  can_confirm: boolean;
};

function errorMessage(failure: unknown) {
  return failure instanceof Error
    ? failure.message
    : "操作未完成，请刷新后核对。";
}

export function AutonomousAgentPanel({
  conversationId,
  inputId,
  inputReady,
  disabled,
  onRefresh,
}: {
  conversationId: string;
  inputId?: string;
  inputReady: boolean;
  disabled: boolean;
  onRefresh: () => Promise<void> | void;
}) {
  const [budget, setBudget] = useState("");
  const [thinkingLevel, setThinkingLevel] =
    useState<AgentPreview["thinking_level"]>("MEDIUM");
  const [enableGeminiSupervisor, setEnableGeminiSupervisor] = useState(true);
  const [enableProtocolRepair, setEnableProtocolRepair] = useState(true);
  const [preview, setPreview] = useState<AgentPreview | null>(null);
  const [consent, setConsent] = useState(false);
  const [riskConsent, setRiskConsent] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [queued, setQueued] = useState("");
  const mounted = useRef(true);
  const busyRef = useRef(false);
  const requestId = useRef("");
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);

  async function prepare(independentRetest = false) {
    if (!inputId || !inputReady || disabled || busyRef.current) return;
    busyRef.current = true;
    setBusy(true);
    setError("");
    setConsent(false);
    setRiskConsent(false);
    setPreview(null);
    try {
      const amount = budget.trim() ? Number(budget) : null;
      if (
        amount !== null &&
        (!Number.isFinite(amount) || amount <= 0 || amount > 5)
      )
        throw new Error(
          "模型预算请填写大于0且不超过5美元的金额，或留空表示不设总额上限。",
        );
      const config = await api<{ revision: number }>("/graph/config");
      if (!config.revision)
        throw new Error("请先在工作流编辑器发布Flash整片八类配置。");
      const value = await api<AgentPreview>(
        `/conversations/${encodeURIComponent(conversationId)}/autonomous-agent/preview`,
        "POST",
        {
          input_id: inputId,
          expected_config_revision: config.revision,
          budget_usd: amount,
          independent_retest: independentRetest,
          enable_gemini_supervisor: enableGeminiSupervisor,
          enable_protocol_repair:
            enableGeminiSupervisor && enableProtocolRepair && amount === null,
          thinking_level: thinkingLevel,
        },
      );
      if (!mounted.current) return;
      requestId.current = crypto.randomUUID();
      setPreview(value);
    } catch (failure) {
      if (mounted.current) setError(errorMessage(failure));
    } finally {
      busyRef.current = false;
      if (mounted.current) setBusy(false);
    }
  }

  async function confirm() {
    if (
      !preview ||
      !consent ||
      !preview.can_confirm ||
      (preview.acknowledged_unknown_calls.length > 0 && !riskConsent) ||
      disabled ||
      busyRef.current ||
      queued
    )
      return;
    busyRef.current = true;
    setBusy(true);
    setError("");
    try {
      const value = await api<{ run: { id: string; state: string } }>(
        `/conversations/${encodeURIComponent(conversationId)}/autonomous-agent/confirm`,
        "POST",
        {
          plan_id: preview.plan_id,
          preview_sha256: preview.preview_sha256,
          authorize_cloud: true,
          request_id: requestId.current,
          accept_duplicate_charge_risk: riskConsent,
        },
      );
      if (!mounted.current) return;
      setQueued(value.run.id);
      setConsent(false);
      setRiskConsent(false);
      await Promise.resolve()
        .then(onRefresh)
        .catch((failure) => {
          if (mounted.current)
            setError(`本轮已排队，状态刷新失败：${errorMessage(failure)}`);
        });
    } catch (failure) {
      if (mounted.current) setError(errorMessage(failure));
    } finally {
      busyRef.current = false;
      if (mounted.current) setBusy(false);
    }
  }

  return (
    <section className="conversation-plan" aria-label="Gemini云端智能体">
      <div className="conversation-plan-heading">
        <Sparkles size={18} />
        <strong>Gemini云端智能体 · 预览版</strong>
      </div>
      <p className="conversation-text">
        Gemini理解本轮视频并选择已声明工具，服务器执行读取、裁剪和打包。先核对冻结计划，再单独确认本轮云端运行。
      </p>
      {!inputReady && (
        <p className="conversation-note">
          先在当前对话登记原视频、tracks.json和metadata.json。
        </p>
      )}
      {!queued && (
        <div className="conversation-consent-row">
          <label>
            思考等级
            <select
              aria-label="Gemini思考等级"
              value={thinkingLevel}
              disabled={busy || disabled}
              onChange={(event) => {
                setThinkingLevel(
                  event.target.value as AgentPreview["thinking_level"],
                );
                setPreview(null);
                setConsent(false);
                setRiskConsent(false);
              }}
            >
              <option value="LOW">LOW</option>
              <option value="MEDIUM">自动（官方默认 MEDIUM）</option>
              <option value="HIGH">HIGH（最高）</option>
            </select>
          </label>
          <label>
            模型总预算（美元；留空为无总额上限）
            <input
              aria-label="Gemini模型总预算"
              type="number"
              min="0.01"
              max="5"
              step="0.1"
              value={budget}
              disabled={busy || disabled}
              onChange={(event) => {
                setBudget(event.target.value);
                setPreview(null);
                setConsent(false);
                setRiskConsent(false);
              }}
            />
          </label>
          <label style={{ display: "flex", gap: 8, alignItems: "center" }}>
            <input
              type="checkbox"
              checked={enableGeminiSupervisor}
              disabled={busy || disabled}
              onChange={(event) => {
                setEnableGeminiSupervisor(event.target.checked);
                setPreview(null);
                setConsent(false);
                setRiskConsent(false);
              }}
            />
            启用Gemini故障诊断与受限恢复
          </label>
          <label style={{ display: "flex", gap: 8, alignItems: "center" }}>
            <input
              type="checkbox"
              checked={
                enableProtocolRepair && enableGeminiSupervisor && !budget.trim()
              }
              disabled={
                busy || disabled || !enableGeminiSupervisor || !!budget.trim()
              }
              onChange={(event) => {
                setEnableProtocolRepair(event.target.checked);
                setPreview(null);
                setConsent(false);
                setRiskConsent(false);
              }}
            />
            Gemini检查协议并恢复明确失败的任务（无总预算时；旧费用未知也可能新增计费）
          </label>
          <button
            type="button"
            disabled={!inputReady || disabled || busy}
            onClick={() => void prepare()}
          >
            {busy ? "正在处理…" : "生成本轮云端计划"}
          </button>
        </div>
      )}
      {preview && (
        <>
          <dl style={{ marginTop: 16 }}>
            <div>
              <dt>模型</dt>
              <dd>{preview.model} · 官方Interactions SDK</dd>
            </div>
            <div>
              <dt>思考等级</dt>
              <dd>
                {preview.thinking_level}
                {preview.thinking_level === "HIGH"
                  ? "（最高）"
                  : preview.thinking_level === "MEDIUM"
                    ? "（官方默认）"
                    : ""}
              </dd>
            </div>
            <div>
              <dt>范围</dt>
              <dd>
                {preview.range_seconds[0].toFixed(3)}–
                {preview.range_seconds[1].toFixed(3)}秒，全片
                {preview.frame_count}帧
              </dd>
            </div>
            <div>
              <dt>八类</dt>
              <dd>{preview.behaviors.map((item) => item.name).join("、")}</dd>
            </div>
            <div>
              <dt>输出目录</dt>
              <dd>行为类别 / 片段文件夹 / 裁剪视频与三个 JSON</dd>
            </div>
            <div>
              <dt>云项目</dt>
              <dd>
                {preview.cloud_destination.project_id} · 私有gs://
                {preview.cloud_destination.bucket_name}/
              </dd>
            </div>
            <div>
              <dt>费用</dt>
              <dd>
                {preview.budget_usd === null
                  ? "不设模型总额上限"
                  : `模型预算${preview.budget_usd}美元`}
                ；输入${preview.pricing.input_per_million_usd}/百万token，输出$
                {preview.pricing.output_per_million_usd}/百万token。
              </dd>
            </div>
          </dl>
          <p className="conversation-note">
            以上是冻结的标准价估算，未核验账单、赠金或促销抵扣；存储和网络费用另计。预览尚未上传或调用模型。
          </p>
          <details>
            <summary>本轮自动续接与停止规则</summary>
            <ul>
              {preview.recovery_rules.map((rule) => (
                <li key={rule}>{rule}</li>
              ))}
            </ul>
          </details>
          {preview.agent_fault_policy === "gemini_supervisor_v1" &&
            preview.diagnostic_scope && (
              <section
                className="conversation-note"
                aria-label="本轮故障诊断计费授权范围"
              >
                <strong>本轮故障诊断</strong>
                <p>
                  发生故障时，可自动发送每次故障最多
                  {preview.diagnostic_scope.max_calls_per_fault}
                  次、单独计费的纯文本Gemini诊断。诊断请求仅使用脱敏故障文本，不重发视频或原失败请求，仍计入本轮预算。
                </p>
                {preview.diagnostic_scope.allow_when_original_cost_unknown && (
                  <p>原调用费用未知时仍允许诊断；原未知账本与预留保持不变。</p>
                )}
              </section>
            )}
          <details style={{ marginTop: 10 }}>
            <summary>核对来源、版本与哈希</summary>
            <dl style={{ marginTop: 10 }}>
              <div>
                <dt>工作流</dt>
                <dd>
                  版本{preview.configuration_revision} · {preview.graph_sha256}
                </dd>
              </div>
              <div>
                <dt>提示词</dt>
                <dd>{preview.prompt_sha256}</dd>
              </div>
              <div>
                <dt>本轮计划</dt>
                <dd>{preview.preview_sha256}</dd>
              </div>
              {preview.sdk_protocol && (
                <div>
                  <dt>SDK协议</dt>
                  <dd>{preview.sdk_protocol}</dd>
                </div>
              )}
              {preview.acknowledged_unknown_calls_sha256 && (
                <div>
                  <dt>复测提案</dt>
                  <dd>{preview.acknowledged_unknown_calls_sha256}</dd>
                </div>
              )}
              {preview.input_files.map((file) => (
                <div key={file.name}>
                  <dt>{file.name}</dt>
                  <dd>{file.sha256}</dd>
                </div>
              ))}
            </dl>
          </details>
          {preview.unknown_calls.length > 0 && (
            <div role="alert" className="conversation-note">
              {preview.independent_retest
                ? "以下旧请求的结果与费用仍未知。本预览提出新的独立分析，不重发旧请求，也不释放旧费用预留；须另行确认重复计费风险。"
                : "同一素材范围仍有未知付费请求，默认不能确认；可先准备一份新的独立复测预览，本入口不沿用旧许可。"}
              <ul>
                {preview.unknown_calls.map((call) => (
                  <li key={`${call.table}:${call.call_id}`}>
                    {call.table} / 请求{call.call_id} · 旧run {call.run_id} ·
                    保留预留${call.reserved_usd.toFixed(6)}
                    <details>
                      <summary>核对该旧请求指纹与来源范围</summary>
                      <p>请求SHA：{call.request_sha256 ?? "未记录"}</p>
                      <p>源视频SHA：{call.source_video_sha256}</p>
                      <p>
                        旧请求范围：帧{call.start_frame}–{call.end_frame}
                        （结束不含）
                      </p>
                    </details>
                  </li>
                ))}
              </ul>
              {!preview.independent_retest && !queued && (
                <button
                  type="button"
                  disabled={busy || disabled}
                  onClick={() => void prepare(true)}
                >
                  准备独立复测预览
                </button>
              )}
            </div>
          )}
          {!queued && (
            <>
              {preview.acknowledged_unknown_calls.length > 0 && (
                <label
                  style={{
                    display: "flex",
                    gap: 8,
                    marginTop: 16,
                    fontSize: 12,
                  }}
                >
                  <input
                    type="checkbox"
                    checked={riskConsent}
                    disabled={busy || disabled || !preview.can_confirm}
                    onChange={(event) => setRiskConsent(event.target.checked)}
                  />
                  <span>
                    我明确同意针对以上全部旧未知请求对应的同源范围创建新的
                    {preview.model}
                    独立分析，接受可能重复计费的风险；旧请求不重发，原未知账本和预留保持不变。
                  </span>
                </label>
              )}
              <label
                style={{ display: "flex", gap: 8, marginTop: 16, fontSize: 12 }}
              >
                <input
                  type="checkbox"
                  checked={consent}
                  disabled={busy || disabled || !preview.can_confirm}
                  onChange={(event) => setConsent(event.target.checked)}
                />
                <span>
                  我确认本轮素材、全片八类、模型、提示词版本、云项目、费用及上述自动续接规则
                  {preview.agent_fault_policy === "gemini_supervisor_v1" &&
                  preview.diagnostic_scope
                    ? "与本轮故障诊断范围"
                    : ""}
                  ，授权上传并由后台执行；输出仍须人工审核。
                </span>
              </label>
              <button
                type="button"
                className="conversation-primary"
                style={{ marginTop: 12 }}
                disabled={
                  !consent ||
                  !preview.can_confirm ||
                  (preview.acknowledged_unknown_calls.length > 0 &&
                    !riskConsent) ||
                  busy ||
                  disabled
                }
                onClick={() => void confirm()}
              >
                确认本轮并加入后台队列
              </button>
            </>
          )}
        </>
      )}
      {queued && (
        <p role="status" className="conversation-note">
          本轮已排队（{queued}
          ）。后台独立运行，进度与结果会显示在本对话；未知付费结果和人审停点不会自动越过。
        </p>
      )}
      {error && (
        <p role="alert" className="conversation-note">
          {error}
        </p>
      )}
    </section>
  );
}

import { Download } from "lucide-react";
import type { GraphTrace, OfflineGraphRun } from "./graph-types";
import { NODE_LABELS, STATE_LABELS } from "./graph-utils";

export function GraphRunDetails({
  conversationId,
  run,
  trace,
  downloading,
  onDownload,
}: {
  conversationId: string;
  run: OfflineGraphRun;
  trace: GraphTrace | null;
  downloading: string;
  onDownload: (artifactId: string) => void;
}) {
  const realTest = run.workflow_version === "langgraph_behavior_test_v1";
  const providerFailure = trace?.provider_failure ?? run.provider_failure;
  const diagnosis = trace?.agent_diagnosis ?? run.agent_diagnosis;
  const diagnosisStates = {
    pending: "等待诊断",
    running: "诊断进行中",
    preflight_pending: "诊断预检未完成",
    completed: "诊断已完成",
    failed: "诊断未完成",
  };
  const diagnosisActions: Record<string, string> = {
    stop: "停止",
    poll_known_interaction: "查询已有会话状态",
    retry_foreground: "前台请求重试",
  };
  return (
    <div className="graph-run-details">
      <p className="graph-state" role="status">
        {realTest && (trace?.state ?? run.state) === "awaiting_confirmation"
          ? "等待逐片人工审核"
          : (STATE_LABELS[trace?.state ?? run.state] ??
            trace?.state ??
            run.state)}
        {run.phase_label ? ` · ${run.phase_label}` : ""}
      </p>
      {run.error_message && (
        <p className="graph-error" role="alert">
          {run.error_message}
        </p>
      )}
      {providerFailure && (
        <section className="graph-details" aria-label="Google供应商失败回执">
          <strong>Google供应商失败回执</strong>
          <p className="graph-error">
            {providerFailure.origin === "gcs_metadata"
              ? "云端素材核验"
              : "供应商状态"}
            ：{providerFailure.status}
          </p>
          <dl className="graph-facts">
            <div>
              <dt>来源</dt>
              <dd>{providerFailure.origin}</dd>
            </div>
            <div>
              <dt>会话编号</dt>
              <dd>{providerFailure.interaction_id ?? "未返回"}</dd>
            </div>
            <div>
              <dt>调用编号</dt>
              <dd>{providerFailure.call_id}</dd>
            </div>
          </dl>
          <ul>
            {providerFailure.errors.map((error, index) => (
              <li key={`${error.code}:${index}`}>
                <strong>{error.code}</strong>：{error.message}
              </li>
            ))}
          </ul>
          <p className="graph-hint">
            原调用费用状态：
            {providerFailure.billing_state === "not_dispatched"
              ? "尚未派发视频模型生成；元数据读取与另行诊断分开记录。"
              : providerFailure.billing_state === "unknown"
                ? "未知。该调用的用量或费用尚未确定，原未知账本和预留保留。"
                : "已记录估算。具体金额见逐次账本；云账单是否确认另行核对。"}
          </p>
          <p className="graph-hash">
            请求 SHA-256：
            <code>{providerFailure.request_sha256 ?? "未记录"}</code>
          </p>
          <p className="graph-hash">
            响应 SHA-256：
            <code>{providerFailure.response_sha256 ?? "未返回"}</code>
          </p>
        </section>
      )}
      {diagnosis && (
        <section className="graph-details" aria-label="Gemini故障诊断">
          <strong>Gemini故障诊断 · {diagnosisStates[diagnosis.state]}</strong>
          <p>
            诊断模型：{diagnosis.model ?? "Gemini"}
            ；诊断采用纯文本，派发后单独计费。
          </p>
          {diagnosis.action && (
            <p>
              诊断建议：{diagnosisActions[diagnosis.action] ?? diagnosis.action}
              。实际处理以服务器策略和运行记录为准。
            </p>
          )}
          {diagnosis.diagnosis && (
            <p style={{ whiteSpace: "pre-wrap" }}>{diagnosis.diagnosis}</p>
          )}
          {(diagnosis.recovery_status || diagnosis.recovery_error) && (
            <div aria-label="恢复动作结果">
              <strong>恢复动作结果</strong>
              {diagnosis.recovery_status && (
                <p>恢复状态：{diagnosis.recovery_status}</p>
              )}
              {diagnosis.recovery_error && (
                <p className="graph-error">
                  恢复错误码：{diagnosis.recovery_error}
                </p>
              )}
            </div>
          )}
          {diagnosis.requires_user_action && (
            <p className="graph-error">
              需要用户处理：请核对诊断说明和当前运行状态。
            </p>
          )}
          {diagnosis.source?.call_id && (
            <p className="graph-hash">
              诊断调用编号：<code>{diagnosis.source.call_id}</code>
            </p>
          )}
          {diagnosis.source?.interaction_id && (
            <p className="graph-hash">
              诊断会话编号：<code>{diagnosis.source.interaction_id}</code>
            </p>
          )}
          {diagnosis.source?.request_sha256 && (
            <p className="graph-hash">
              诊断请求 SHA-256：<code>{diagnosis.source.request_sha256}</code>
            </p>
          )}
          {diagnosis.source?.response_sha256 && (
            <p className="graph-hash">
              诊断响应 SHA-256：<code>{diagnosis.source.response_sha256}</code>
            </p>
          )}
          <p className="graph-hint">
            原失败调用的计费状态继续按其独立回执显示。
          </p>
        </section>
      )}
      <dl className="graph-facts">
        <div>
          <dt>冻结配置</dt>
          <dd>
            第 {trace?.config_revision ?? run.graph_config_revision ?? "—"} 版
          </dd>
        </div>
        <div>
          <dt>云端调用</dt>
          <dd>{trace?.cloud_calls ?? run.provider_calls} 次</dd>
        </div>
        <div>
          <dt>{realTest ? "模型费用（保守估算）" : "模型计费"}</dt>
          <dd>
            {typeof trace?.billed_usd === "number"
              ? `$${trace.billed_usd.toFixed(6)}`
              : "待读取或核账"}
          </dd>
        </div>
        <div>
          <dt>{realTest ? "真实生成请求" : "进程内模拟响应"}</dt>
          <dd>{trace?.model_calls.length ?? run.graph_model_calls ?? 0} 次</dd>
        </div>
      </dl>
      {trace?.video_understanding && (
        <details className="graph-details" open>
          <summary>视频理解摘要 · 模型待审核</summary>
          <p>{trace.video_understanding.scene_summary}</p>
          <p>{trace.video_understanding.visible_subjects_summary}</p>
          {trace.video_understanding.temporal_observations.map((r, i) => (
            <p key={i}>
              {r.start_seconds.toFixed(3)}–{r.end_seconds.toFixed(3)} 秒：
              {r.description}
            </p>
          ))}
          {trace.video_understanding.visibility_limitations.map((s, i) => (
            <p className="graph-hint" key={i}>
              {s}
            </p>
          ))}
          <p className="graph-hint">
            AGENTIC自适应取样；摘要不代表均匀逐帧覆盖或科学准确率。
          </p>
        </details>
      )}
      {trace?.clip_overlap_audit && (
        <p
          className={
            trace.clip_overlap_audit.status === "conflict"
              ? "graph-error"
              : "graph-hint"
          }
        >
          裁剪区间核验：
          {trace.clip_overlap_audit.status === "verified"
            ? "通过"
            : trace.clip_overlap_audit.status === "conflict"
              ? "发现冲突，已拦截"
              : "已检查已知ID，参与者仍需补齐"}
          。共{trace.clip_overlap_audit.selection_count}段，冲突
          {trace.clip_overlap_audit.conflicts.length}组，参与ID未完整
          {trace.clip_overlap_audit.unresolved_participants.length}段。
        </p>
      )}
      {trace?.initial_video_context && (
        <details className="graph-details">
          <summary>
            共享视频上下文 · 已压缩 {trace.context_compressions ?? 0} 次
          </summary>
          <p className="graph-hash">
            初始理解 SHA-256：<code>{trace.initial_video_context.sha256}</code>
          </p>
          <p className="graph-hint">
            识别与裁剪引用同一初始理解来源。摘要由模型生成；完整原生历史、候选与覆盖进度保存在服务器。
          </p>
          {trace.context_summary && (
            <>
              <p>{trace.context_summary.summary}</p>
              {trace.context_summary.open_questions.map((question, index) => (
                <p key={index}>{question}</p>
              ))}
            </>
          )}
        </details>
      )}
      {trace?.native_context_recovery && (
        <p className="graph-hint">
          供应商工具调用未附可用签名，已重建原生会话{" "}
          {trace.native_context_recovery.recovery_count}{" "}
          次；继续使用同一原视频和已完成工具事实，保留已形成的初始理解。原始历史保留，未声称内部视频状态无损续接。
        </p>
      )}
      <p className="graph-hash">
        执行图 SHA-256：
        <code>{trace?.graph_digest ?? run.graph_digest ?? "正在读取"}</code>
      </p>
      <p className="graph-hint">
        运行编号：{run.id}
        {realTest
          ? "。模型候选待逐片人工审核；视觉编号未修复，不代表生物学身份。"
          : "。本次仅验证合成素材的软件流程；模拟身份、候选及人工继续确认均不构成动物行为或生物学身份结论。"}
      </p>
      {realTest && trace?.token_usage && (
        <details className="graph-details" open>
          <summary>逐次 token 用量与费用明细</summary>
          <p className="graph-hint">
            直接记录 API
            API原始usage（旧接口为usageMetadata）；费用按标准价保守估算，未扣缓存优惠，未核验云账单、促销返还或赠金，存储与网络另计。缺失用量保留未知。
          </p>
          <div className="graph-table-scroll">
            <table>
              <thead>
                <tr>
                  <th>调用 / 阶段</th>
                  <th>输入</th>
                  <th>输出</th>
                  <th>思考</th>
                  <th>工具输入</th>
                  <th>总 token</th>
                  <th>估算美元</th>
                </tr>
              </thead>
              <tbody>
                {trace.token_usage.calls.map((call) => (
                  <tr key={call.call_id}>
                    <td>
                      {call.ordinal} · {NODE_LABELS[call.stage] ?? call.stage}
                    </td>
                    <td>{call.prompt_tokens ?? "未知"}</td>
                    <td>{call.output_tokens ?? "未知"}</td>
                    <td>
                      {call.raw_usage?.thoughtsTokenCount ??
                        call.raw_usage?.total_thought_tokens ??
                        "未返回"}
                    </td>
                    <td>{call.tool_prompt_tokens ?? "未知"}</td>
                    <td>{call.total_tokens ?? "未知"}</td>
                    <td>
                      {typeof call.estimated_cost_usd === "number"
                        ? call.estimated_cost_usd.toFixed(6)
                        : "待核账"}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </details>
      )}
      {trace && (
        <>
          <p className="graph-next">
            下一节点：
            {trace.next.length
              ? trace.next
                  .map(
                    (node) =>
                      trace.node_labels?.[node] ?? NODE_LABELS[node] ?? node,
                  )
                  .join(" → ")
              : "无待执行节点"}
          </p>
          <details className="graph-details" open>
            <summary>实际节点轨迹（{trace.nodes.length} 条记录）</summary>
            {trace.nodes.length === 0 ? (
              <p>尚无节点执行记录，等待显式确认。</p>
            ) : (
              <div className="graph-table-scroll">
                <table>
                  <caption className="graph-sr-only">
                    服务端记录的 LangGraph 节点执行轨迹
                  </caption>
                  <thead>
                    <tr>
                      <th>阶段</th>
                      <th>范围 / 轮次</th>
                      <th>记录状态</th>
                      <th>记录时间</th>
                    </tr>
                  </thead>
                  <tbody>
                    {trace.nodes.map((item, index) => (
                      <tr key={`${item.node}-${item.created_at}-${index}`}>
                        <td>
                          {trace.node_labels?.[item.node] ??
                            NODE_LABELS[item.node] ??
                            item.node}
                        </td>
                        <td>
                          {item.scope} / {item.round}
                        </td>
                        <td>
                          {item.status === "completed"
                            ? "已完成"
                            : (STATE_LABELS[item.status] ?? item.status)}
                        </td>
                        <td>{item.created_at}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </details>
          <details className="graph-details">
            <summary>
              {realTest ? "真实调用" : "模拟调用"}与实际渲染提示词哈希（
              {trace.model_calls.length} 次）
            </summary>
            {trace.model_calls.length === 0 && <p>尚未生成模拟响应。</p>}
            <ol className="graph-call-list">
              {trace.model_calls.map((call, index) => (
                <li key={`${call.request_sha256}-${index}`}>
                  <strong>
                    {NODE_LABELS[call.stage] ?? call.stage} ·{" "}
                    {STATE_LABELS[call.state] ?? call.state}
                  </strong>
                  <p className="graph-hash">
                    请求 SHA-256：<code>{call.request_sha256}</code>
                  </p>
                  <p className="graph-hash">
                    渲染系统提示词 SHA-256：
                    <code>{call.rendered_system_sha256}</code>
                  </p>
                </li>
              ))}
            </ol>
          </details>
          <details className="graph-details">
            <summary>
              冻结配置编译结果（{trace.compiled.nodes.length} 个节点）
            </summary>
            <p>
              {trace.compiled.nodes
                .map((node) => NODE_LABELS[node] ?? node)
                .join(" · ")}
            </p>
            <p className="graph-hint">
              包括框架确认、工具续接等实际执行节点；编译连线{" "}
              {trace.compiled.edges.length} 条。
            </p>
          </details>
        </>
      )}
      <div className="graph-section-heading">
        <h3>{realTest ? "真实素材候选" : "模拟产物"}</h3>
        <span className="graph-offline-badge">
          {realTest ? "AI候选 · 待人工审核" : "合成素材 · 待核对"}
        </span>
      </div>
      {!run.artifacts.length && (
        <p>尚无四文件包。节点执行或计划冻结本身不代表已经生成产物。</p>
      )}
      <div className="graph-artifacts">
        {run.artifacts.map((artifact) => (
          <article key={artifact.id} className="graph-artifact">
            <strong>{artifact.behavior_name || "模拟候选"}</strong>
            <p>
              {artifact.start_seconds.toFixed(2)} –{" "}
              {artifact.end_seconds.toFixed(2)} 秒 ·{" "}
              {artifact.duration_seconds.toFixed(2)} 秒
            </p>
            <video
              controls
              preload="none"
              playsInline
              aria-label={`${artifact.behavior_name || "候选"}${realTest ? "真实片段" : "合成视频"}预览`}
              src={`/api/v1/conversations/${encodeURIComponent(conversationId)}/artifacts/${encodeURIComponent(artifact.id)}/video`}
            />
            <p>{artifact.summary}</p>
            <button
              type="button"
              disabled={!!downloading}
              onClick={() => onDownload(artifact.id)}
            >
              <Download size={15} aria-hidden="true" />
              {downloading === artifact.id
                ? "正在下载…"
                : realTest
                  ? "下载候选四文件包"
                  : "下载模拟四文件包"}
            </button>
            <p className="graph-hint">
              clip.mp4、annotation.json、metadata.json、tracks.json；
              {realTest
                ? "待逐片审核，标准训练格式请使用下方审核输出下载。"
                : "保留合成与未人工复核标记。"}
            </p>
          </article>
        ))}
      </div>
    </div>
  );
}

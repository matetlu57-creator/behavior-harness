import type { GraphConfig, GraphNodeType, GraphTrace } from "./graph-types";

export const NODE_LABELS: Record<string, string> = {
  video_understand: "整片动态理解",
  deliver_archive: "模型整包交付",
  __context_compress: "模型摘要与会话续接",
  prepare_evidence: "准备证据",
  identity_repair: "身份修正提案",
  identity_review: "独立身份复核",
  commit_identity: "校验并提交局部身份",
  behavior_detect: "行为识别",
  event_refine: "候选裁剪精查",
  export_files: "四文件导出",
  finish_scope: "结束当前范围",
  local_check: "本地检查",
  human_review: "人工继续确认",
  output_audit: "程序审核输出",
  human_event_review: "逐片人工审核",
  publish_training_dataset: "生成审核版本",
  confirm: "等待运行确认",
  context_memory: "上下文与任务记忆",
  tool_policy: "工具调用约束",
};
export const CONDITION_LABELS = {
  always: "始终继续",
  candidates: "有候选",
  no_candidates: "没有候选",
};
export const STATE_LABELS: Record<string, string> = {
  awaiting_confirmation: "等待离线运行确认",
  awaiting_human_review: "等待人工继续确认",
  queued: "已排队",
  running: "离线图执行中",
  preparing: "准备合成证据",
  analyzing: "执行模拟阶段",
  exporting: "整理模拟产物",
  completed: "离线流程结束",
  completed_offline: "离线流程结束",
  failed: "流程未完成",
  cancelled: "已取消",
  interrupted: "已中断",
  paused: "等待继续",
  started: "已开始",
  validated: "程序校验通过",
  committed: "已提交局部版本",
  published: "已登记产物",
  skipped_no_candidates: "没有候选，跳过精查",
  reserved: "已预留模拟调用",
  settled: "已记录模拟响应",
  simulated: "模拟响应",
  outcome_unknown: "结果待核对",
  budget_paused: "达到限制，已暂停",
};
export const TERMINAL_STATES = new Set([
  "completed",
  "completed_offline",
  "failed",
  "cancelled",
  "interrupted",
  "outcome_unknown",
  "budget_paused",
  "blocked_unknown_scope",
]);

export function optionalNode(type: GraphNodeType) {
  return type === "local_check" || type === "human_review";
}

export function messageError(error: unknown) {
  return error instanceof Error
    ? error.message
    : "请求未完成，请检查本地服务。";
}

export function interruptSignature(trace: GraphTrace | null) {
  if (!trace) return "";
  return JSON.stringify({
    run: trace.run_id,
    revision: trace.config_revision,
    graph: trace.graph_digest,
    state: trace.state,
    next: trace.next,
    interrupts: trace.interrupts.map(({ id, value }) => ({
      id,
      kind: value.kind,
      message: value.message,
      graph: value.graph_digest,
      prompts: value.prompt_sha256,
    })),
  });
}

export function confirmableOfflineState(state: string) {
  return new Set([
    "awaiting_confirmation",
    "awaiting_human_review",
    "interrupted",
  ]).has(state);
}

export function offlineConfirmationIssue(shown: GraphTrace, fresh: GraphTrace) {
  if (
    interruptSignature(fresh) !== interruptSignature(shown) ||
    !fresh.interrupts.length
  ) {
    return "运行中断记录已更新，请核对最新内容后重新勾选确认。";
  }
  if (
    fresh.cloud_calls !== 0 ||
    fresh.billed_usd !== 0 ||
    fresh.interrupts.some(
      (item) => item.value.graph_digest !== fresh.graph_digest,
    )
  ) {
    return "离线账本或冻结摘要不一致，已阻止确认，请检查服务端记录。";
  }
  return null;
}

export function horizontalPositions(config: GraphConfig) {
  const ranks = new Map(config.nodes.map((node) => [node.id, 0]));
  const indegree = new Map(config.nodes.map((node) => [node.id, 0]));
  const outgoing = new Map<string, string[]>();
  for (const edge of config.edges) {
    if (!indegree.has(edge.source) || !indegree.has(edge.target)) continue;
    indegree.set(edge.target, indegree.get(edge.target)! + 1);
    outgoing.set(edge.source, [
      ...(outgoing.get(edge.source) ?? []),
      edge.target,
    ]);
  }
  const queue = config.nodes
    .filter((node) => indegree.get(node.id) === 0)
    .map((node) => node.id);
  const visited = new Set<string>();
  for (let index = 0; index < queue.length; index++) {
    const source = queue[index];
    visited.add(source);
    for (const target of outgoing.get(source) ?? []) {
      ranks.set(target, Math.max(ranks.get(target)!, ranks.get(source)! + 1));
      indegree.set(target, indegree.get(target)! - 1);
      if (indegree.get(target) === 0) queue.push(target);
    }
  }
  const rows = new Map<number, number>();
  return Object.fromEntries(
    config.nodes.map((node, index) => {
      // Invalid drafts still need a readable layout before server validation.
      const column = visited.has(node.id) ? ranks.get(node.id)! : index;
      const row = rows.get(column) ?? 0;
      rows.set(column, row + 1);
      return [node.id, { x: column * 235, y: row * 120 }];
    }),
  );
}

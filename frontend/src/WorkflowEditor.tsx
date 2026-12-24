import { useCallback, useEffect, useState } from "react";
import {
  ReactFlow,
  Controls,
  Position,
  applyNodeChanges,
  addEdge,
  MarkerType,
  type Node,
  type Edge,
  type NodeChange,
  type Connection,
} from "@xyflow/react";
import "@xyflow/react/dist/style.css";
import {
  ShieldCheck,
  RotateCcw,
  ChevronRight,
  AlignHorizontalDistributeCenter,
} from "lucide-react";
import { api } from "./api";
import { Card, VersionActions } from "./components";
import type { Bootstrap, Workflow } from "./types";

const STAGES = [
  {
    title: "素材预检",
    detail: "检查原视频、轨迹与元数据，保留来源和帧范围。",
    nodes: ["prepare_evidence"],
  },
  {
    title: "身份核验",
    detail: "检查视觉跟踪编号，记录身份疑点；证据不足时保留未决。",
    nodes: [
      "identity_guard",
      "identity_repair",
      "identity_validate",
      "identity_review",
      "identity_commit",
      "resume_dispatch",
    ],
  },
  {
    title: "行为判断",
    detail: "按已发布定义检查动作、参与者和角色，区分必要证据与排除条件。",
    nodes: ["behavior_detect", "behavior_validate"],
  },
  {
    title: "补证与精查",
    detail: "需要时补充局部视频证据，复查开始和结束边界。",
    nodes: ["event_refine", "request_evidence"],
  },
  {
    title: "检查与复核",
    detail: "检查帧段、角色和审核状态；未知结果不当作阴性或已确认结论。",
    nodes: ["export_plan", "export_gate", "scope_pending", "export_pending"],
  },
  {
    title: "四文件输出",
    detail:
      "输出 annotation.json、metadata.json、tracks.json 和裁剪后的 clip.mp4。",
    nodes: ["export_files", "export_validate", "window_done"],
  },
];

function horizontalPositions(g: Workflow): Workflow {
  return {
    ...g,
    nodes: g.nodes.map((node) => {
      const column = STAGES.findIndex((stage) => stage.nodes.includes(node.id));
      const row = column >= 0 ? STAGES[column].nodes.indexOf(node.id) : 0;
      return {
        ...node,
        position: { x: Math.max(column, 0) * 270, y: row * 105 },
      };
    }),
  };
}

export function WorkflowEditor({
  boot,
  reload,
  notify,
}: {
  boot: Bootstrap;
  reload: () => Promise<void>;
  notify: (s: string, error?: boolean) => void;
}) {
  const [graph, setGraph] = useState<Workflow>(boot.workflow.content),
    [nodes, setNodes] = useState<Node[]>([]),
    [edges, setEdges] = useState<Edge[]>([]),
    [selected, setSelected] = useState(""),
    [stage, setStage] = useState(0),
    [advancedOpen, setAdvancedOpen] = useState(false);
  const load = useCallback(
    (g: Workflow) => {
      const positions = g.nodes.map((node) => node.position);
      const horizontal =
        Math.max(...positions.map((p) => p.x)) >
        Math.max(...positions.map((p) => p.y)) * 1.5;
      const display = horizontal ? g : horizontalPositions(g);
      setGraph(display);
      setNodes(
        display.nodes.map((n) => ({
          id: n.id,
          position: n.position,
          deletable: false,
          data: {
            label:
              boot.registry.find((r) => r.type === n.type)?.label || n.type,
          },
          className: `flow-${boot.registry.find((r) => r.type === n.type)?.kind}`,
          style: { width: 205 },
          sourcePosition: Position.Right,
          targetPosition: Position.Left,
        })),
      );
      setEdges(
        g.edges.map((e, i) => ({
          id: `e${i}`,
          source: e.source,
          target: e.target,
          label: e.outcome,
          type: "smoothstep",
          markerEnd: { type: MarkerType.ArrowClosed },
          data: { outcome: e.outcome },
        })),
      );
    },
    [boot.registry],
  );
  useEffect(() => {
    load(boot.workflow.content);
  }, [boot.workflow.version]);
  const value: Workflow = {
    ...graph,
    nodes: graph.nodes.map((n) => ({
      ...n,
      position: nodes.find((x) => x.id === n.id)?.position || n.position,
    })),
    edges: edges.map((e) => ({
      source: e.source,
      target: e.target,
      outcome: String(e.data?.outcome || "unassigned"),
    })),
  };
  const changes = useCallback(
    (cs: NodeChange[]) => setNodes((ns) => applyNodeChanges(cs, ns)),
    [],
  );
  const connect = useCallback(
    (c: Connection) =>
      setEdges((es) =>
        addEdge(
          {
            ...c,
            data: { outcome: "unassigned" },
            label: "未指定出口 · 待校验",
          },
          es,
        ),
      ),
    [],
  );
  return (
    <>
      <Card
        title="分析与交付流程"
        subtitle="离线演练与目标配置图 · 对话候选不执行此图 · 对话页“工作流”可查看实际运行与身份主链缺口"
      >
        <div className="workflow-stages" aria-label="横向工作流">
          {STAGES.map((item, index) => (
            <div className="workflow-stage-wrap" key={item.title}>
              <button
                className={
                  stage === index ? "workflow-stage selected" : "workflow-stage"
                }
                aria-pressed={stage === index}
                onClick={() => setStage(index)}
              >
                <span>{String(index + 1).padStart(2, "0")}</span>
                <strong>{item.title}</strong>
              </button>
              {index < STAGES.length - 1 && (
                <ChevronRight size={17} className="workflow-arrow" />
              )}
            </div>
          ))}
        </div>
        <div className="workflow-stage-detail">
          <strong>{STAGES[stage].title}</strong>
          <p>{STAGES[stage].detail}</p>
        </div>
        <p className="muted">
          这条主线展示流程规划。当前可用本机文件工具；模型验证、人工审核与实际执行状态分别记录。
        </p>
      </Card>
      <details
        className="workflow-advanced"
        open={advancedOpen}
        onToggle={(event) => setAdvancedOpen(event.currentTarget.open)}
      >
        <summary>高级节点编辑 · 18 个受约束节点</summary>
        <Card
          title="身份先行，行为随后"
          subtitle="横向节点布局 · 保存或发布后才写入配置版本"
          action={
            <div className="workflow-layout-actions">
              <button
                onClick={() => {
                  load(horizontalPositions(value));
                  notify("已横向整理；保存或发布后生效");
                }}
              >
                <AlignHorizontalDistributeCenter size={14} />
                横向整理
              </button>
              <button
                onClick={() => {
                  load({ ...value, edges: boot.workflow.content.edges });
                  notify("已恢复已发布版本的连线");
                }}
              >
                <RotateCcw size={14} />
                恢复连线
              </button>
            </div>
          }
        >
          <div className="flow-canvas">
            {advancedOpen && (
              <ReactFlow
                nodes={nodes}
                edges={edges}
                onNodesChange={changes}
                onEdgesChange={(cs) =>
                  setEdges((es) => {
                    let next = es;
                    for (const c of cs) {
                      if (c.type === "remove")
                        next = next.filter((e) => e.id !== c.id);
                      else if (c.type === "select")
                        next = next.map((e) =>
                          e.id === c.id ? { ...e, selected: c.selected } : e,
                        );
                    }
                    return next;
                  })
                }
                onConnect={connect}
                onNodeClick={(_, n) => setSelected(n.id)}
                fitView
                minZoom={0.18}
                maxZoom={1.8}
                deleteKeyCode={["Backspace", "Delete"]}
              >
                <Controls />
              </ReactFlow>
            )}
          </div>
          <p className="muted">
            点击节点查看说明。节点位置与执行语义分开；连线变更仍须通过后端校验。
          </p>
        </Card>
        <div className="two-cols">
          <Card title="运行边界" subtitle="仅影响新发布版本及新任务">
            <div className="field-grid">
              {Object.entries(graph.limits).map(([k, v]) => (
                <label key={k}>
                  {
                    (
                      {
                        max_model_calls_per_scope: "每范围模型调用上限",
                        max_refinement_rounds: "精查轮数上限",
                        max_total_attempts_per_logical_request:
                          "单请求尝试上限",
                        max_graph_transitions_per_scope: "节点转移上限",
                      } as Record<string, string>
                    )[k]
                  }
                  <input
                    type="number"
                    min="1"
                    value={v}
                    onChange={(e) =>
                      setGraph((g) => ({
                        ...g,
                        limits: { ...g.limits, [k]: Number(e.target.value) },
                      }))
                    }
                  />
                </label>
              ))}
            </div>
          </Card>
          <Card title="节点说明" subtitle={selected || "在画布选择一个节点"}>
            {selected ? (
              <div className="node-details">
                <strong>
                  {boot.registry.find((r) => r.type === selected)?.label}
                </strong>
                <p>
                  合法出口：
                  {boot.registry
                    .find((r) => r.type === selected)
                    ?.outcomes.join(" / ") || "终止节点"}
                </p>
                <p>
                  {boot.registry.find((r) => r.type === selected)?.kind ===
                  "model"
                    ? "预留模型适配器接口，目前仅演练模拟请求。"
                    : "系统节点由控制器执行，不能使用任意脚本替换。"}
                </p>
              </div>
            ) : (
              <p className="muted">
                布局与执行语义分开保存。当前外壳不使用 LangGraph
                执行真实身份、行为或补证。
              </p>
            )}
          </Card>
        </div>
      </details>
      <div className="card">
        <div className="editor-actions">
          <button
            onClick={async () => {
              try {
                const r = await api<{ message: string }>(
                  "/workflows/validate",
                  "POST",
                  value,
                );
                notify(r.message);
              } catch (e) {
                notify((e as Error).message, true);
              }
            }}
          >
            <ShieldCheck size={15} />
            校验工作流
          </button>
        </div>
        <VersionActions
          kind="workflow"
          id="default"
          published={boot.workflow}
          value={value}
          onChange={load}
          onPublished={reload}
          notify={notify}
        />
      </div>
    </>
  );
}

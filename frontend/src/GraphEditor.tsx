import { useEffect, useMemo, useState } from "react";
import {
  ReactFlow,
  Controls,
  Background,
  MarkerType,
  Position,
  type Connection,
  type Node,
} from "@xyflow/react";
import "@xyflow/react/dist/style.css";
import { AlignHorizontalDistributeCenter, Plus, Trash2 } from "lucide-react";
import type {
  GraphConfig,
  GraphConfiguration,
  GraphCondition,
  GraphEdge,
  GraphNodeType,
} from "./graph-types";
import {
  CONDITION_LABELS,
  NODE_LABELS,
  horizontalPositions,
  optionalNode,
} from "./graph-utils";

export function GraphEditor({
  content,
  registry,
  disabled,
  onChange,
}: {
  content: GraphConfig;
  registry: GraphConfiguration["registry"];
  disabled: boolean;
  onChange: (content: GraphConfig) => void;
}) {
  const [selected, setSelected] = useState("");
  const [insertion, setInsertion] = useState("0");
  const [optionalType, setOptionalType] =
    useState<GraphNodeType>("local_check");
  const [source, setSource] = useState("");
  const [target, setTarget] = useState("");
  const [condition, setCondition] = useState<GraphCondition>("always");
  const [error, setError] = useState("");
  const [positions, setPositions] = useState(() =>
    horizontalPositions(content),
  );
  const topology = JSON.stringify({
    nodes: content.nodes.map((node) => node.id),
    edges: content.edges.map((edge) => [edge.source, edge.target]),
  });
  useEffect(() => {
    setPositions(horizontalPositions(content));
  }, [topology]);

  const nodes = useMemo<Node[]>(
    () =>
      content.nodes.map((node) => ({
        id: node.id,
        position: positions[node.id] ?? { x: 0, y: 0 },
        // Embedded/offscreen panels can defer ResizeObserver. Explicit geometry
        // keeps nodes and their real edge handles available before measurement.
        width: 195,
        height: 56,
        handles: [
          {
            id: null,
            type: "source",
            position: Position.Right,
            x: 192,
            y: 25,
            width: 6,
            height: 6,
          },
          {
            id: null,
            type: "target",
            position: Position.Left,
            x: -3,
            y: 25,
            width: 6,
            height: 6,
          },
        ],
        data: { label: node.label || NODE_LABELS[node.type] || node.type },
        sourcePosition: Position.Right,
        targetPosition: Position.Left,
        deletable: false,
        selected: node.id === selected,
        className: optionalNode(node.type) ? "graph-optional-node" : "",
        style: { width: 195, height: 56 },
        ariaLabel: `${node.label}，${optionalNode(node.type) ? "可选节点" : "必需节点"}`,
      })),
    [content.nodes, positions, selected],
  );
  const edges = content.edges.map((edge, index) => ({
    id: `graph-edge-${index}`,
    source: edge.source,
    target: edge.target,
    label: CONDITION_LABELS[edge.condition],
    type: "smoothstep",
    markerEnd: { type: MarkerType.ArrowClosed },
    deletable: false,
  }));
  const selectedNode =
    content.nodes.find((node) => node.id === selected) ?? content.nodes[0];

  function update(next: GraphConfig) {
    setError("");
    onChange(next);
  }
  function addConnection(edge: GraphEdge) {
    if (disabled) return;
    if (edge.source === edge.target) {
      setError("起点与终点需要是不同节点。");
      return;
    }
    if (
      content.edges.some(
        (existing) =>
          existing.source === edge.source &&
          existing.target === edge.target &&
          existing.condition === edge.condition,
      )
    ) {
      setError("这条连线及条件已经存在。");
      return;
    }
    update({ ...content, edges: [...content.edges, edge] });
  }
  function connect(connection: Connection) {
    addConnection({
      source: connection.source,
      target: connection.target,
      condition: "always",
    });
  }
  function insertOptional() {
    const index = Number(insertion);
    const edge = content.edges[index];
    if (!edge) {
      setError("请选择一条现有连线，再插入可选节点。");
      return;
    }
    let suffix = 1;
    while (
      content.nodes.some((node) => node.id === `${optionalType}_${suffix}`)
    )
      suffix++;
    const id = `${optionalType}_${suffix}`;
    update({
      ...content,
      nodes: [
        ...content.nodes,
        {
          id,
          type: optionalType,
          label:
            registry.find((item) => item.type === optionalType)?.label ??
            NODE_LABELS[optionalType],
        },
      ],
      edges: content.edges.flatMap((item, edgeIndex) =>
        edgeIndex === index
          ? [
              { ...item, target: id },
              { source: id, target: item.target, condition: "always" as const },
            ]
          : [item],
      ),
    });
    setSelected(id);
  }
  function editEdge(index: number, patch: Partial<GraphEdge>) {
    update({
      ...content,
      edges: content.edges.map((edge, edgeIndex) =>
        edgeIndex === index ? { ...edge, ...patch } : edge,
      ),
    });
  }
  function nodeOptions() {
    return content.nodes.map((node) => (
      <option key={node.id} value={node.id}>
        {node.label}
      </option>
    ));
  }

  return (
    <div className="graph-editor">
      <div className="graph-section-heading">
        <div>
          <h3>执行图</h3>
          <p>节点与连线会编译为实际离线流程。可拖线，并在下方设置分支条件。</p>
        </div>
        <button
          type="button"
          onClick={() => setPositions(horizontalPositions(content))}
        >
          <AlignHorizontalDistributeCenter size={15} aria-hidden="true" />
          横向整理
        </button>
      </div>
      <div className="graph-canvas" aria-label="横向 LangGraph 执行图">
        <ReactFlow
          nodes={nodes}
          edges={edges}
          onConnect={connect}
          onNodeClick={(_, node) => setSelected(node.id)}
          onNodesChange={(changes) =>
            setPositions((old) => {
              const next = { ...old };
              for (const change of changes) {
                if (change.type === "position" && change.position)
                  next[change.id] = change.position;
              }
              return next;
            })
          }
          nodesConnectable={!disabled}
          nodesDraggable={!disabled}
          deleteKeyCode={null}
          fitView
          fitViewOptions={{ padding: 0.2, minZoom: 0.25, maxZoom: 1 }}
          minZoom={0.15}
          maxZoom={1.5}
          aria-label="离线流程画布"
        >
          <Background />
          <Controls showInteractive={false} />
        </ReactFlow>
      </div>
      <p className="graph-hint">
        布局用于阅读；发布保存执行节点、连线、条件与提示词。依赖关系和循环由服务端校验。
      </p>
      {error && (
        <p className="graph-error" role="alert">
          {error}
        </p>
      )}
      <fieldset disabled={disabled} className="graph-fields">
        <legend>节点设置</legend>
        <div className="graph-form-row">
          <label>
            当前节点
            <select
              value={selectedNode?.id ?? ""}
              onChange={(event) => setSelected(event.target.value)}
            >
              {nodeOptions()}
            </select>
          </label>
          {selectedNode && (
            <label>
              节点名称
              <input
                maxLength={80}
                value={selectedNode.label}
                onChange={(event) =>
                  update({
                    ...content,
                    nodes: content.nodes.map((node) =>
                      node.id === selectedNode.id
                        ? { ...node, label: event.target.value }
                        : node,
                    ),
                  })
                }
              />
            </label>
          )}
          {selectedNode && optionalNode(selectedNode.type) && (
            <button
              type="button"
              onClick={() => {
                update({
                  ...content,
                  nodes: content.nodes.filter(
                    (node) => node.id !== selectedNode.id,
                  ),
                  edges: content.edges.filter(
                    (edge) =>
                      edge.source !== selectedNode.id &&
                      edge.target !== selectedNode.id,
                  ),
                });
                setSelected("");
              }}
            >
              <Trash2 size={14} aria-hidden="true" />
              删除可选节点
            </button>
          )}
        </div>
        {selectedNode && (
          <p className="graph-hint">
            {registry.find((item) => item.type === selectedNode.type)
              ?.description ?? NODE_LABELS[selectedNode.type]}
            {optionalNode(selectedNode.type)
              ? " 删除节点后请重新连线。"
              : " 此节点是必需阶段。"}
          </p>
        )}
        <div className="graph-form-row">
          <label>
            可选节点类型
            <select
              value={optionalType}
              onChange={(event) =>
                setOptionalType(event.target.value as GraphNodeType)
              }
            >
              <option value="local_check">本地检查</option>
              <option value="human_review">人工继续确认</option>
            </select>
          </label>
          <label>
            插入到连线
            <select
              value={insertion}
              onChange={(event) => setInsertion(event.target.value)}
            >
              {content.edges.map((edge, index) => (
                <option key={index} value={String(index)}>
                  {content.nodes.find((node) => node.id === edge.source)?.label}{" "}
                  →{" "}
                  {content.nodes.find((node) => node.id === edge.target)?.label}
                  （{CONDITION_LABELS[edge.condition]}）
                </option>
              ))}
            </select>
          </label>
          <button
            type="button"
            disabled={!content.edges.length}
            onClick={insertOptional}
          >
            <Plus size={15} aria-hidden="true" />
            插入节点
          </button>
        </div>
      </fieldset>
      <details className="graph-details">
        <summary>编辑执行连线与分支条件（{content.edges.length} 条）</summary>
        <fieldset disabled={disabled} className="graph-fields">
          <legend>当前连线</legend>
          <div className="graph-edge-list">
            {content.edges.map((edge, index) => (
              <div key={index} className="graph-edge-row">
                <span>{index + 1}</span>
                <select
                  aria-label={`连线 ${index + 1} 的起点`}
                  value={edge.source}
                  onChange={(event) =>
                    editEdge(index, { source: event.target.value })
                  }
                >
                  {nodeOptions()}
                </select>
                <span aria-hidden="true">→</span>
                <select
                  aria-label={`连线 ${index + 1} 的终点`}
                  value={edge.target}
                  onChange={(event) =>
                    editEdge(index, { target: event.target.value })
                  }
                >
                  {nodeOptions()}
                </select>
                <select
                  aria-label={`连线 ${index + 1} 的条件`}
                  value={edge.condition}
                  onChange={(event) =>
                    editEdge(index, {
                      condition: event.target.value as GraphCondition,
                    })
                  }
                >
                  {Object.entries(CONDITION_LABELS).map(([id, label]) => (
                    <option key={id} value={id}>
                      {label}
                    </option>
                  ))}
                </select>
                <button
                  type="button"
                  aria-label={`删除连线 ${index + 1}`}
                  onClick={() =>
                    update({
                      ...content,
                      edges: content.edges.filter(
                        (_, edgeIndex) => edgeIndex !== index,
                      ),
                    })
                  }
                >
                  <Trash2 size={14} />
                </button>
              </div>
            ))}
          </div>
          <div className="graph-form-row">
            <label>
              新增连线起点
              <select
                value={source || content.nodes[0]?.id || ""}
                onChange={(event) => setSource(event.target.value)}
              >
                {nodeOptions()}
              </select>
            </label>
            <label>
              新增连线终点
              <select
                value={target || content.nodes[1]?.id || ""}
                onChange={(event) => setTarget(event.target.value)}
              >
                {nodeOptions()}
              </select>
            </label>
            <label>
              新增连线条件
              <select
                value={condition}
                onChange={(event) =>
                  setCondition(event.target.value as GraphCondition)
                }
              >
                {Object.entries(CONDITION_LABELS).map(([id, label]) => (
                  <option key={id} value={id}>
                    {label}
                  </option>
                ))}
              </select>
            </label>
            <button
              type="button"
              onClick={() =>
                addConnection({
                  source: source || content.nodes[0].id,
                  target: target || content.nodes[1]?.id || content.nodes[0].id,
                  condition,
                })
              }
            >
              <Plus size={15} aria-hidden="true" />
              添加连线
            </button>
          </div>
        </fieldset>
      </details>
    </div>
  );
}

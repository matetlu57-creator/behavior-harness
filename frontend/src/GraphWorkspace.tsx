import { useEffect, useRef, useState } from "react";
import { CheckCircle2, RefreshCw, Upload, Workflow } from "lucide-react";
import { api } from "./api";
import { GraphEditor } from "./GraphEditor";
import { GraphRunPanel } from "./GraphRunPanel";
import { ModelBehaviorPrompts } from "./ModelBehaviorPrompts";
import type {
  GraphConfig,
  GraphConfiguration,
  GraphLimits,
  GraphValidation,
  GraphPrompts,
  ModelPrompting,
  PromptBaseModel,
} from "./graph-types";
import { messageError, NODE_LABELS } from "./graph-utils";
import "./harness-workflow.css";
import "./graph-workspace.css";

const LIMIT_LABELS: Record<keyof GraphLimits, string> = {
  calls_per_chunk: "每块阶段调用上限",
  tool_calls_per_stage: "每阶段工具调用上限",
  evidence_rounds: "补证轮次上限",
  context_bytes: "上下文字节上限",
  model_read_timeout_seconds: "模型读取超时（秒）",
};

export function GraphWorkspace({
  conversationId,
  onRefresh,
}: {
  conversationId: string;
  onRefresh: () => Promise<void> | void;
}) {
  const [configuration, setConfiguration] = useState<GraphConfiguration | null>(
    null,
  );
  const [content, setContent] = useState<GraphConfig | null>(null);
  const [validation, setValidation] = useState<{
    signature: string;
    result: GraphValidation;
  } | null>(null);
  const [busy, setBusy] = useState("");
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const mounted = useRef(true);
  const busyRef = useRef(false);
  const configurationSequence = useRef(0);
  const signature = JSON.stringify(content);
  const dirty =
    !!content && signature !== JSON.stringify(configuration?.content);
  const validated = validation?.signature === signature;
  const modelPrompting = content?.model_prompting;
  const selectedProfile = modelPrompting?.profiles[modelPrompting.base_model];
  const activePrompts = selectedProfile ?? content?.prompts;

  function changePrompts(prompts: GraphPrompts) {
    if (!content) return;
    if (modelPrompting && selectedProfile) {
      change({
        ...content,
        model_prompting: {
          ...modelPrompting,
          profiles: {
            ...modelPrompting.profiles,
            [modelPrompting.base_model]: { ...selectedProfile, ...prompts },
          },
        },
      });
    } else {
      change({ ...content, prompts });
    }
  }

  function applyConfiguration(value: GraphConfiguration) {
    if (value.offline_only !== true) {
      if (mounted.current) {
        setConfiguration(null);
        setContent(null);
      }
      throw new Error("此面板只接受离线图配置，服务端返回的模式不符合要求。");
    }
    if (!mounted.current) return;
    setConfiguration(value);
    setContent(value.content);
    setValidation(null);
  }
  useEffect(() => {
    mounted.current = true;
    const sequence = ++configurationSequence.current;
    void api<GraphConfiguration>("/graph/config")
      .then((value) => {
        if (sequence === configurationSequence.current)
          applyConfiguration(value);
      })
      .catch((failure) => {
        if (mounted.current) setError(messageError(failure));
      });
    return () => {
      mounted.current = false;
      configurationSequence.current++;
    };
  }, []);

  function change(next: GraphConfig) {
    setContent(next);
    setValidation(null);
    setError("");
    setNotice("");
  }
  async function act(label: string, action: () => Promise<void>) {
    if (busyRef.current) return;
    busyRef.current = true;
    configurationSequence.current++;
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
  async function validate() {
    if (!content) return;
    await act("正在校验并编译执行图", async () => {
      const result = await api<GraphValidation>(
        "/graph/config/validate",
        "POST",
        { content },
      );
      if (!mounted.current) return;
      setValidation({ signature, result });
      setNotice(
        `执行图校验通过，编译得到 ${result.compiled_nodes.length} 个实际节点。尚未发布或执行。`,
      );
    });
  }
  async function publish() {
    if (!content || !configuration || !validated) return;
    await act("正在发布不可变版本", async () => {
      const value = await api<GraphConfiguration>("/graph/config", "PUT", {
        expected_revision: configuration.revision,
        content,
      });
      applyConfiguration(value);
      if (mounted.current)
        setNotice(
          `已发布第 ${value.revision} 版。已有运行继续使用各自冻结的图与提示词。`,
        );
    });
  }

  return (
    <section
      className="harness-workflow-panel graph-workspace"
      aria-label="LangGraph 离线工作流"
    >
      <div className="graph-section-heading">
        <div>
          <h2>
            <Workflow size={20} aria-hidden="true" />
            提示词与裁剪工作流
          </h2>
          <p>编辑提示词与执行图，在当前对话中完成合成素材的软件验收。</p>
        </div>
        <span className="graph-offline-badge">页面新建计划仅离线</span>
      </div>
      <p className="graph-boundary">
        “冻结离线计划”仅运行本机合成素材，云端调用与计费为0。
        已单独授权的真实测试在下方显示，以各自的冻结范围、调用和费用记录为准。
      </p>
      {content?.identity_policy === "preserve_visual_ids" && (
        <p className="graph-notice">
          准备视频与原始轨迹 → 按提示词识别 → 按裁剪提示词精查边界 → 工具导出。
          保留原始跟踪 ID，跳过身份修正、身份复核与身份提交。
        </p>
      )}
      {error && (
        <p className="graph-error" role="alert">
          {error}
        </p>
      )}
      {notice && (
        <p className="graph-notice" role="status">
          {notice}
        </p>
      )}
      {busy && <p role="status">{busy}…</p>}
      <div className="graph-actions">
        <button
          type="button"
          disabled={!!busy}
          onClick={() =>
            void act("正在读取已发布配置", async () => {
              applyConfiguration(
                await api<GraphConfiguration>("/graph/config"),
              );
            })
          }
        >
          <RefreshCw size={15} aria-hidden="true" />
          {dirty ? "放弃未发布修改并读取最新" : "读取最新配置"}
        </button>
        <button
          type="button"
          disabled={!!busy || !content}
          onClick={() => void validate()}
        >
          <CheckCircle2 size={15} aria-hidden="true" />
          校验执行图与提示词
        </button>
        <button
          type="button"
          className="primary"
          disabled={
            !!busy || !validated || (!dirty && configuration?.revision !== 0)
          }
          onClick={() => void publish()}
        >
          <Upload size={15} aria-hidden="true" />
          发布不可变版本
        </button>
      </div>
      {!content && !error && <p role="status">正在读取执行图和系统提示词…</p>}
      {configuration && content && activePrompts && (
        <>
          <p className="graph-config-state">
            {configuration.revision === 0
              ? "内置配置，尚未发布"
              : `当前发布版本：${configuration.revision}`}{" "}
            · {dirty ? "有未发布修改" : "与读取版本一致"} ·{" "}
            {validated ? "当前草稿已通过编译校验" : "当前草稿待校验"}
          </p>
          <p className="graph-hash">
            已读取配置 SHA-256：<code>{configuration.sha256}</code>
          </p>
          {validated && validation && (
            <p className="graph-hash">
              已校验草稿 SHA-256：<code>{validation.result.sha256}</code>
            </p>
          )}
          <fieldset className="graph-fields" disabled={!!busy}>
            <legend>流程名称</legend>
            <label>
              执行图名称
              <input
                maxLength={100}
                value={content.name}
                onChange={(event) =>
                  change({ ...content, name: event.target.value })
                }
              />
            </label>
          </fieldset>
          <details className="graph-details" open>
            <summary>编辑实际系统提示词</summary>
            <p className="graph-hint">
              这些正文与执行图一起发布，并在新计划中冻结。模拟阶段记录实际渲染后的系统提示词哈希。
            </p>
            {content.identity_policy === "preserve_visual_ids" && (
              <div className="graph-fields">
                <button
                  type="button"
                  disabled={!!busy}
                  onClick={() =>
                    void act("正在补入四阶段工作流提示词", async () => {
                      const draft = await api<{ content: GraphConfig }>(
                        "/graph/four-stage-draft",
                        "POST",
                        { content },
                      );
                      change(draft.content);
                      setNotice(
                        "已补入四阶段职责、发现与精查、工具条件及审核边界，保留现有行为正文。新输出采用训练集的时长结束边界；尚未发布或调用模型。",
                      );
                    })
                  }
                >
                  补入四阶段工作流提示词
                </button>
                {content.export_profile === "dataset_review_v2" && (
                  <p className="graph-hint">
                    四阶段输出约定：帧号末端为 N−1；结束时间为
                    N/fps。待审包经程序与逐片人工审核后，生成新版本。
                  </p>
                )}
                {content.output_layout === "behavior_clip_folders_v1" && (
                  <p className="graph-hint">
                    输出目录：行为类别 / 片段文件夹 /
                    clip.mp4、annotation.json、metadata.json、tracks.json。每段独立保存，下载包保留分类结构。
                  </p>
                )}
                <button
                  type="button"
                  disabled={!!busy}
                  onClick={() =>
                    void act("正在准备裁剪与输出审核流程", async () => {
                      const draft = await api<{ content: GraphConfig }>(
                        "/graph/output-review-draft",
                        "POST",
                        { content },
                      );
                      change(draft.content);
                      setNotice(
                        "已加入程序审核→逐片人工审核→生成审核版本。新提示词仍可编辑，校验发布后只影响新计划。",
                      );
                    })
                  }
                >
                  载入裁剪与输出审核流程
                </button>
                <button
                  type="button"
                  disabled={!!busy}
                  onClick={() =>
                    void act("正在载入双模型提示词草案", async () => {
                      const preset = await api<{
                        model_prompting: ModelPrompting;
                      }>("/graph/model-prompt-presets");
                      const next = {
                        ...content,
                        model_prompting: preset.model_prompting,
                      };
                      if (content.export_profile) {
                        const reviewed = await api<{ content: GraphConfig }>(
                          content.export_profile === "dataset_review_v2"
                            ? "/graph/four-stage-draft"
                            : "/graph/output-review-draft",
                          "POST",
                          { content: next },
                        );
                        change(reviewed.content);
                      } else change(next);
                      setNotice(
                        "已载入两套可编辑草案，尚未发布或调用模型。请核对初始身份/目的、各阶段和八类行为后校验并发布。",
                      );
                    })
                  }
                >
                  {modelPrompting
                    ? "重新载入双模型提示词草案"
                    : "载入双模型纯视觉提示词草案"}
                </button>
                {modelPrompting && (
                  <>
                    <label>
                      提示词基座模型（离线配置）
                      <select
                        disabled={!!busy}
                        value={modelPrompting.base_model}
                        onChange={(event) =>
                          change({
                            ...content,
                            model_prompting: {
                              ...modelPrompting,
                              base_model: event.target.value as PromptBaseModel,
                            },
                          })
                        }
                      >
                        <option value="gemini-3.8-flash">
                          Gemini 3.8 Flash
                        </option>
                        <option value="gemini-4-argon">Gemini 4 Argon</option>
                      </select>
                    </label>
                    <p className="graph-hint">
                      两套正文分别保留，当前显示所选模型。行为判断依据视频视觉。
                      {content.json_access === "gemini_tools_v1"
                        ? "Gemini可通过受限工具读取JSON，用于ID和时空对应；harness只传数据、执行工具与审核。"
                        : "轨迹和关键点留在本地用于对齐导出。"}
                      选择模型会冻结到新计划；本面板仍只运行离线夹具。Flash 与
                      Argon 的真实测试须分别绑定素材范围、模型和费用授权。
                    </p>
                  </>
                )}
              </div>
            )}
            <fieldset className="graph-fields" disabled={!!busy}>
              <legend>系统提示词正文</legend>
              <label>
                初始系统提示词 · 专家身份、任务目的与通用约束
                <textarea
                  rows={7}
                  maxLength={20000}
                  value={activePrompts.system}
                  onChange={(event) =>
                    changePrompts({
                      ...activePrompts,
                      system: event.target.value,
                    })
                  }
                />
              </label>
              {Object.entries(activePrompts.stages)
                .filter(
                  ([stage]) =>
                    content.identity_policy !== "preserve_visual_ids" ||
                    !["identity_repair", "identity_review"].includes(stage),
                )
                .map(([stage, text]) => (
                  <details className="graph-prompt-stage" key={stage}>
                    <summary>
                      {NODE_LABELS[stage] ?? stage} · 阶段系统提示词
                    </summary>
                    <label>
                      {NODE_LABELS[stage] ?? stage}系统提示词
                      <textarea
                        rows={7}
                        maxLength={20000}
                        value={text}
                        onChange={(event) =>
                          changePrompts({
                            ...activePrompts,
                            stages: {
                              ...activePrompts.stages,
                              [stage]: event.target.value,
                            },
                          })
                        }
                      />
                    </label>
                  </details>
                ))}
            </fieldset>
          </details>
          {content.export_profile && (
            <>
              <fieldset className="graph-fields" disabled={!!busy}>
                <legend>视频输入与裁剪核验</legend>
                <button
                  type="button"
                  onClick={() =>
                    act("补入共享上下文草案", async () => {
                      const prepared = await api<{ content: GraphConfig }>(
                        "/graph/shared-video-draft",
                        "POST",
                        { content },
                      );
                      change(prepared.content);
                    })
                  }
                >
                  补入整片共享上下文、模型摘要与整包交付草案
                </button>
                {content.video_context_policy && (
                  <p className="graph-hint">
                    整片动态理解 → 八类逐项检索 → 按提示词精查裁剪 →
                    Gemini调用四文件工具 → 程序审核 → Gemini调用整包工具 →
                    下载并人工复核。接近上下文容量时由Gemini生成摘要，完整原生历史保留。草案需保存为新版本后才用于新计划。
                  </p>
                )}
                <label>
                  视频输入方式
                  <select
                    value={content.evidence_mode ?? "windowed"}
                    onChange={(event) =>
                      change({
                        ...content,
                        evidence_mode:
                          event.target.value === "whole_video_v1"
                            ? "whole_video_v1"
                            : undefined,
                        evidence_style:
                          event.target.value === "whole_video_v1"
                            ? "original_pixels"
                            : undefined,
                        json_access:
                          event.target.value === "whole_video_v1"
                            ? "gemini_tools_v1"
                            : undefined,
                        clip_overlap_policy: "same_behavior_shared_id_v1",
                      })
                    }
                  >
                    <option value="windowed">分窗证据（保留现有模式）</option>
                    <option value="whole_video_v1">
                      整视频一次上传 · AGENTIC 先理解再识别
                    </option>
                  </select>
                </label>
                <label className="graph-checkbox">
                  <input
                    type="checkbox"
                    checked={!!content.clip_overlap_policy}
                    onChange={(event) =>
                      change({
                        ...content,
                        clip_overlap_policy: event.target.checked
                          ? "same_behavior_shared_id_v1"
                          : undefined,
                      })
                    }
                  />
                  本轮输出集合：同一源视频、同一行为、共享任一参与ID的最终裁剪区间不得重叠
                </label>
                <p className="graph-hint">
                  {content.evidence_style === "original_pixels"
                    ? "模型输入为完整原始画面：仅移除音轨，不叠ID、不重新编码视频。Gemini负责视频理解、读取JSON对应ID、行为识别与裁剪边界；harness负责工具执行和审核。"
                    : "整视频模式生成一个静音、带原始视觉ID的完整证据文件。"}
                  本机单文件限额2 GiB，时间轴保持完整。
                  {content.execution_policy === "completion_driven_v1"
                    ? "按检索进度分批返回候选，每页最多100项，总候选数不受单页上限限制；全部候选分批精查，复用同一URI。"
                    : "首轮返回视频理解摘要和候选（最多100项），精查复用URI。"}
                  页面新计划仍仅离线；真实传输保持单独确认。
                </p>
                <p className="graph-hint">
                  核验包含裁剪前后补充画面，首尾相接允许。ID未明确时保留未决，待Gemini对应结果明确后再次检查。历史测试版本分别保留，跨运行联合输出需冻结相同输出集合。
                </p>
              </fieldset>
              <p className="graph-notice">
                输出先经实际视频和三 JSON 程序审核，再逐片核对动作、边界与角色。
                合成素材只能确认软件流程；真实人审后才可写入 human_confirmed。
              </p>
            </>
          )}
          {modelPrompting && selectedProfile && (
            <ModelBehaviorPrompts
              profile={selectedProfile}
              disabled={!!busy}
              onPrepareFaultDraft={
                modelPrompting.base_model === "gemini-3.8-flash"
                  ? () =>
                      void act("正在补入故障诊断提示词草案", async () => {
                        const draft = await api<{
                          content: GraphConfig;
                          provider_called: false;
                        }>("/graph/fault-supervisor-draft", "POST", {
                          content,
                        });
                        if (!mounted.current) return;
                        change(draft.content);
                        setNotice(
                          "已载入故障诊断提示词草案，保留当前编辑内容；请核对、校验后另行发布。尚未调用模型。",
                        );
                      })
                  : undefined
              }
              onChange={(profile) =>
                change({
                  ...content,
                  model_prompting: {
                    ...modelPrompting,
                    profiles: {
                      ...modelPrompting.profiles,
                      [modelPrompting.base_model]: profile,
                    },
                  },
                })
              }
            />
          )}
          <GraphEditor
            content={content}
            registry={configuration.registry}
            disabled={!!busy}
            onChange={change}
          />
          <details className="graph-details">
            <summary>阶段、工具与上下文限制</summary>
            <fieldset
              className="graph-fields graph-limit-grid"
              disabled={!!busy}
            >
              <legend>执行策略与资源限制</legend>
              {content.evidence_mode === "whole_video_v1" && (
                <label>
                  <input
                    type="checkbox"
                    checked={
                      content.execution_policy === "completion_driven_v1"
                    }
                    onChange={(event) =>
                      change({
                        ...content,
                        execution_policy: event.target.checked
                          ? "completion_driven_v1"
                          : undefined,
                      })
                    }
                  />
                  按任务完成继续，不设固定生成和工具调用次数
                </label>
              )}
              {(Object.entries(LIMIT_LABELS) as [keyof GraphLimits, string][])
                .filter(
                  ([key]) =>
                    content.execution_policy !== "completion_driven_v1" ||
                    !["calls_per_chunk", "tool_calls_per_stage"].includes(key),
                )
                .map(([key, label]) => (
                  <label key={key}>
                    {label}
                    <input
                      type="number"
                      step="1"
                      min={
                        key === "evidence_rounds" ||
                        key === "tool_calls_per_stage"
                          ? 0
                          : 1
                      }
                      value={
                        Number.isFinite(content.limits[key])
                          ? content.limits[key]
                          : ""
                      }
                      onChange={(event) =>
                        change({
                          ...content,
                          limits: {
                            ...content.limits,
                            [key]:
                              event.target.value === ""
                                ? Number.NaN
                                : Number(event.target.value),
                          },
                        })
                      }
                    />
                  </label>
                ))}
            </fieldset>
          </details>
          {content.video_context_prompts && (
            <details className="graph-details">
              <summary>整片理解、上下文压缩与交付提示词</summary>
              <fieldset className="graph-fields" disabled={!!busy}>
                {(
                  Object.entries(content.video_context_prompts) as [
                    keyof NonNullable<GraphConfig["video_context_prompts"]>,
                    string,
                  ][]
                ).map(([key, value]) => (
                  <label key={key}>
                    {
                      {
                        video_understand: "初始整片理解",
                        context_compress: "模型上下文摘要",
                        deliver_archive: "服务器整包交付",
                      }[key]
                    }
                    <textarea
                      rows={7}
                      value={value}
                      onChange={(event) =>
                        change({
                          ...content,
                          video_context_prompts: {
                            ...content.video_context_prompts!,
                            [key]: event.target.value,
                          },
                        })
                      }
                    />
                  </label>
                ))}
              </fieldset>
            </details>
          )}
        </>
      )}
      {conversationId ? (
        <GraphRunPanel
          key={conversationId}
          conversationId={conversationId}
          configuration={configuration}
          configurationReady={
            !!configuration && configuration.revision > 0 && !dirty && !busy
          }
          onRefresh={onRefresh}
        />
      ) : (
        <p className="graph-boundary">
          请先在对话页创建或选择对话，再载入合成验收素材。
        </p>
      )}
    </section>
  );
}

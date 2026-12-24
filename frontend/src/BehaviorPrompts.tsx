import { useEffect, useRef, useState } from "react";
import { api } from "./api";
import type { Behavior, BehaviorPromptText } from "./types";

export function BehaviorPromptEditor({
  behavior,
  defaults,
  onChange,
}: {
  behavior: Behavior;
  defaults: Record<string, BehaviorPromptText>;
  onChange: (value: Behavior) => void;
}) {
  const [stage, setStage] = useState<"detect" | "refine">("detect");
  const suggested = defaults[behavior.behavior_id] || defaults.__custom__;
  const instructions = behavior.behavior_prompts || suggested;
  if (!instructions) return null;
  return (
    <section className="behavior-prompt-editor" aria-label="本行为专用提示词">
      <div className="behavior-prompt-heading">
        <h4>本行为专用提示词</h4>
        <span className="tag">{behavior.display_name || "自定义行为"}</span>
      </div>
      <p className="muted">
        只组合当前目标行为的说明。可直接编辑，随行为版本一起保存；下面的完整预览会带入当前定义、数量与起止条件。
      </p>
      <p className="muted">
        {behavior.behavior_prompts
          ? "当前专用说明随本行为内容保存。"
          : "当前显示系统建议；编辑后可随行为版本保存，历史定义保持原样。"}
      </p>
      <div className="prompt-stage-switch">
        <button
          aria-pressed={stage === "detect"}
          onClick={() => setStage("detect")}
        >
          行为判定
        </button>
        <button
          aria-pressed={stage === "refine"}
          onClick={() => setStage("refine")}
        >
          边界精查
        </button>
      </div>
      <label>
        {stage === "detect" ? "本行为判定提示词" : "本行为边界精查提示词"}
        <textarea
          aria-label={
            stage === "detect" ? "本行为判定提示词" : "本行为边界精查提示词"
          }
          rows={14}
          value={instructions[stage]}
          maxLength={12000}
          onChange={(event) =>
            onChange({
              ...behavior,
              behavior_prompts: {
                ...instructions,
                [stage]: event.target.value,
              },
              definition_status: "user_edited_unvalidated",
            })
          }
        />
      </label>
      <button
        onClick={() =>
          onChange({
            ...behavior,
            behavior_prompts: structuredClone(suggested),
            definition_status: "user_edited_unvalidated",
          })
        }
      >
        载入此行为的系统建议
      </button>
      <p className="muted">
        这些是操作性检查草案，尚未做识别效果验证；未设定的实验阈值不会自动补值。
      </p>
    </section>
  );
}

type Preview = {
  source: "editor" | "published";
  behavior_id: string;
  behavior_version: number | null;
  template_version: number | null;
  stage_id: string;
  text: string;
  sha256: string;
  context_ready: false;
  provider_called: false;
  guidance_source: "behavior_content" | "builtin_default";
  guidance_version: string;
  behavior_guidance_applied: boolean;
};

export function PromptPreview({
  behavior,
  template,
  stageId,
  notify,
}: {
  behavior: Behavior;
  template: string;
  stageId: string;
  notify: (message: string, error?: boolean) => void;
}) {
  const [preview, setPreview] = useState<Preview | null>(null);
  const [busy, setBusy] = useState(false);
  const isBehaviorStage =
    stageId === "30_behavior_detect" || stageId === "40_event_refine";
  const sequence = useRef(0);
  useEffect(() => {
    sequence.current++;
    setPreview(null);
    setBusy(false);
  }, [behavior, template, stageId]);
  async function build(source: "editor" | "published") {
    const request = ++sequence.current;
    setBusy(true);
    try {
      const result = await api<Preview>("/prompts/preview", "POST", {
        stage_id: stageId,
        source,
        ...(source === "editor" ? { behavior, template } : {}),
      });
      if (request === sequence.current) setPreview(result);
    } catch (error) {
      if (request === sequence.current) notify((error as Error).message, true);
    } finally {
      if (request === sequence.current) setBusy(false);
    }
  }
  return (
    <section
      className="prompt-composition-preview"
      aria-label="完整提示词组合预览"
    >
      <h4>完整提示词组合预览</h4>
      <p className="muted">
        {isBehaviorStage
          ? "组合通用系统约束、阶段模板、目标定义和本行为专用说明。这里真实填入行为配置；媒体、轨迹和身份仍明确标为待提供，不会发送模型请求。"
          : "当前为通用系统 / 身份阶段。目标定义和本行为专用说明在“目标行为判断”与“事件边界精查”阶段组合；本地预览不发送模型请求。"}
      </p>
      <div className="prompt-preview-actions">
        <button disabled={busy} onClick={() => void build("editor")}>
          预览当前编辑组合
        </button>
        <button disabled={busy} onClick={() => void build("published")}>
          预览已发布组合
        </button>
      </div>
      {preview && (
        <div className="prompt-preview-result">
          <p role="status">
            {preview.source === "editor"
              ? "当前编辑 · 尚未发布"
              : `已发布行为 v${preview.behavior_version} · 阶段模板 v${preview.template_version}`}{" "}
            · {preview.behavior_id}
          </p>
          <p className="muted">
            {preview.behavior_guidance_applied
              ? `专用说明：${preview.guidance_source === "behavior_content" ? "来自当前行为内容" : `系统建议 ${preview.guidance_version}`}`
              : "当前为通用系统 / 身份阶段；行为专用说明在“目标行为判断”和“事件边界精查”中组合。"}
          </p>
          <label>
            组合后的完整提示词
            <textarea
              aria-label="组合后的完整提示词"
              readOnly
              rows={22}
              value={preview.text}
            />
          </label>
          <p className="muted">
            {preview.behavior_guidance_applied
              ? "行为定义已带入；真实证据与身份未绑定。"
              : "当前仅预览通用阶段配置；真实证据与身份未绑定。"}
            此预览不是已发送的 API 请求。
          </p>
        </div>
      )}
    </section>
  );
}

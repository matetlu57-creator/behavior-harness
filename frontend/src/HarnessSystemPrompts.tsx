import { useEffect, useState } from "react";
import { api } from "./api";

export type SystemPromptPack = {
  version: string;
  sha256: string;
  instruction_role: string;
  system: string;
  stages: Record<string, string>;
  published_templates: Record<string, { version: number; text: string }>;
};

const names: Record<string, string> = {
  identity_repair: "身份修正",
  identity_review: "独立身份复核",
  behavior_detect: "行为详细识别",
  event_refine: "裁剪画面与边界精查",
  export_files: "输出四文件",
  context_memory: "上下文与任务记忆",
  tool_policy: "工具调用约束",
  common: "已发布通用模板",
};

export function HarnessSystemPrompts({ pack }: { pack?: SystemPromptPack }) {
  const [current, setCurrent] = useState<SystemPromptPack | null>(pack ?? null);
  const [error, setError] = useState("");
  useEffect(() => {
    if (pack) {
      setCurrent(pack);
      return;
    }
    let active = true;
    void api<SystemPromptPack>("/harness/system-prompts")
      .then((value) => {
        if (active) setCurrent(value);
      })
      .catch((failure) => {
        if (active) setError((failure as Error).message);
      });
    return () => {
      active = false;
    };
  }, [pack]);
  return (
    <details className="conversation-plan-rules harness-system-prompts">
      <summary>
        {pack ? "本计划冻结的系统提示词" : "系统提示词、上下文与工具"}
      </summary>
      {error && <p role="alert">{error}</p>}
      {current && (
        <>
          <p>
            系统模板 {current.version} ·
            随计划冻结；行为定义及各行为的识别、精查说明也进入
            systemInstruction。视频与轨迹作为数据传入。
          </p>
          <details>
            <summary>通用系统约束</summary>
            <pre className="conversation-text">{current.system}</pre>
          </details>
          {Object.entries(current.stages).map(([id, text]) => (
            <details key={id}>
              <summary>{names[id] ?? id}</summary>
              <pre className="conversation-text">{text}</pre>
            </details>
          ))}
          <details>
            <summary>沿用的已发布阶段模板</summary>
            {Object.entries(current.published_templates).map(([id, value]) => (
              <div key={id}>
                <strong>
                  {names[id] ?? id} · v{value.version}
                </strong>
                <pre className="conversation-text">{value.text}</pre>
              </div>
            ))}
          </details>
          <p className="harness-prompt-hash">
            提示词包 SHA-256：{current.sha256}
          </p>
        </>
      )}
    </details>
  );
}

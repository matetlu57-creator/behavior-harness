import type { ModelPromptProfile } from "./graph-types";

export function ModelBehaviorPrompts({
  profile,
  disabled,
  onChange,
  onPrepareFaultDraft,
}: {
  profile: ModelPromptProfile;
  disabled: boolean;
  onChange: (profile: ModelPromptProfile) => void;
  onPrepareFaultDraft?: () => void;
}) {
  return (
    <details className="graph-details">
      <summary>当前模型 · 八类行为定义与裁剪提示词</summary>
      <p className="graph-hint">
        这些正文随工作流版本冻结。启用后，新计划使用本模型的定义与数量；高级设置中原有的行为版本保留。
        每次请求只注入所选行为和当前阶段的正文。
      </p>
      <fieldset className="graph-fields" disabled={disabled}>
        {(profile.stages.fault_diagnose === undefined ||
          profile.stages.protocol_repair === undefined) &&
          onPrepareFaultDraft && (
            <div>
              <button type="button" onClick={onPrepareFaultDraft}>
                {profile.stages.fault_diagnose === undefined
                  ? "补入故障诊断提示词草案"
                  : "补入协议恢复提示词草案"}
              </button>
              <p className="graph-hint">
                仅载入当前编辑草案，不发布配置，也不调用模型。
              </p>
            </div>
          )}
        {profile.stages.fault_diagnose !== undefined && (
          <details className="graph-prompt-stage">
            <summary>故障诊断与恢复</summary>
            <p className="graph-hint">
              本阶段只处理脱敏故障文本；正文随当前模型工作流冻结，不替代八类行为定义。
            </p>
            <label>
              当前模型 · 故障诊断与恢复提示词
              <textarea
                rows={6}
                maxLength={20000}
                value={profile.stages.fault_diagnose}
                onChange={(event) =>
                  onChange({
                    ...profile,
                    stages: {
                      ...profile.stages,
                      fault_diagnose: event.target.value,
                    },
                  })
                }
              />
            </label>
          </details>
        )}
        {profile.stages.protocol_repair !== undefined && (
          <details className="graph-prompt-stage">
            <summary>协议检查与模型自主恢复</summary>
            <label>
              当前模型 · 协议检查与恢复提示词
              <textarea
                rows={8}
                maxLength={20000}
                value={profile.stages.protocol_repair}
                onChange={(event) =>
                  onChange({
                    ...profile,
                    stages: {
                      ...profile.stages,
                      protocol_repair: event.target.value,
                    },
                  })
                }
              />
            </label>
          </details>
        )}
        {Object.entries(profile.behaviors).map(([key, behavior]) => {
          const count = behavior.participant_count ?? { min: null, max: null };
          const instructions = behavior.behavior_prompts!;
          function update(values: Partial<typeof behavior>) {
            onChange({
              ...profile,
              behaviors: {
                ...profile.behaviors,
                [key]: { ...behavior, ...values },
              },
            });
          }
          return (
            <details className="graph-prompt-stage" key={key}>
              <summary>
                {behavior.display_name} · {key}
              </summary>
              <div className="graph-limit-grid">
                {(["min", "max"] as const).map((bound) => (
                  <label key={bound}>
                    {bound === "min"
                      ? "最少参与数量"
                      : "最多参与数量（空为不限）"}
                    <input
                      type="number"
                      min={1}
                      max={100}
                      step={1}
                      value={count[bound] ?? ""}
                      onChange={(event) =>
                        update({
                          participant_count: {
                            ...count,
                            [bound]:
                              event.target.value === ""
                                ? null
                                : Number(event.target.value),
                          },
                        })
                      }
                    />
                  </label>
                ))}
                <label>
                  行为及输出片段最短秒数（空为未设）
                  <input
                    type="number"
                    min={0.001}
                    step="any"
                    value={behavior.min_duration_s ?? ""}
                    onChange={(event) =>
                      update({
                        min_duration_s:
                          event.target.value === ""
                            ? null
                            : Number(event.target.value),
                        min_duration_operator:
                          behavior.min_duration_operator ?? "gte",
                      })
                    }
                  />
                </label>
                <label>
                  时长比较
                  <select
                    value={behavior.min_duration_operator ?? "gte"}
                    onChange={(event) =>
                      update({
                        min_duration_operator: event.target.value as
                          "gt" | "gte",
                      })
                    }
                  >
                    <option value="gt">大于（不含等于）</option>
                    <option value="gte">大于等于</option>
                  </select>
                </label>
              </div>
              <p className="graph-hint">
                以连续实际行为时间判断，前后补充画面不计入行为时长；输出片段同时满足该门槛。
              </p>
              <label>
                {behavior.display_name} · 必要视觉证据与排除项
                <textarea
                  rows={6}
                  maxLength={12000}
                  value={behavior.definition}
                  onChange={(event) =>
                    update({ definition: event.target.value })
                  }
                />
              </label>
              {(["detect", "refine"] as const).map((stage) => (
                <label key={stage}>
                  {behavior.display_name} ·{" "}
                  {stage === "detect"
                    ? "本模型观察策略"
                    : "本模型精查与裁剪边界"}
                  <textarea
                    rows={6}
                    maxLength={12000}
                    value={instructions[stage]}
                    onChange={(event) =>
                      update({
                        behavior_prompts: {
                          ...instructions,
                          [stage]: event.target.value,
                        },
                      })
                    }
                  />
                </label>
              ))}
            </details>
          );
        })}
      </fieldset>
    </details>
  );
}

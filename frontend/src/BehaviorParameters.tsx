import type { Behavior } from "./types";
import { participantCountLabel } from "./behavior";

const numberOrNull = (value: string) => (value === "" ? null : Number(value));

export function BehaviorParameters({
  behavior,
  onChange,
}: {
  behavior: Behavior;
  onChange: (value: Behavior) => void;
}) {
  const rule = behavior.participant_count || { min: null, max: null };
  function update(changes: Partial<Behavior>) {
    onChange({
      ...behavior,
      ...changes,
      definition_status: "user_edited_unvalidated",
    });
  }
  return (
    <section className="behavior-parameters" aria-label="参与数量与裁剪设置">
      <h4>
        参与数量与裁剪设置{" "}
        <span className="tag">{participantCountLabel(behavior)}</span>
      </h4>
      <div className="field-grid">
        <label>
          最少参与数量（只）
          <input
            type="number"
            min="1"
            max="100"
            step="1"
            value={rule.min ?? ""}
            placeholder="留空表示未设定"
            onChange={(event) =>
              update({
                participant_count: {
                  min: numberOrNull(event.target.value),
                  max: rule.max,
                },
              })
            }
          />
        </label>
        <label>
          最多参与数量（只，可留空）
          <input
            type="number"
            min="1"
            max="100"
            step="1"
            value={rule.max ?? ""}
            placeholder="留空表示不设上限"
            onChange={(event) =>
              update({
                participant_count: {
                  min: rule.min,
                  max: numberOrNull(event.target.value),
                },
              })
            }
          />
        </label>
        <label>
          默认裁剪时长（秒，可留空）
          <input
            type="number"
            min="0.001"
            step="any"
            value={behavior.clip_duration_s ?? ""}
            placeholder="例如 5"
            onChange={(event) =>
              update({ clip_duration_s: numberOrNull(event.target.value) })
            }
          />
        </label>
      </div>
      <p className="muted">
        固定 2 只：两项都填 2；至少 3 只：最少填
        3，最多留空；两项留空表示未设定。
      </p>
      <p className="muted">
        默认时长用于导出页初始区间，可再调整起止时间；它与行为最短持续时间分别记录。
        数量按手工选择的视觉 ID 去重核对，须先排查 ID
        切换；未设定时不作数量判定。
      </p>
    </section>
  );
}

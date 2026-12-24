import { useState } from "react";
import { ArrowDownToLine, BookOpen, Plus, Search, Users } from "lucide-react";
import type { Behavior, BehaviorPreset, Version } from "./types";
import { newCustomBehavior, participantCountLabel } from "./behavior";

const FILTERS = ["全部", "个体行为", "双体互动", "群体行为", "已保存定义"];

export function BehaviorLibrary({
  presets,
  saved,
  current,
  onApply,
}: {
  presets: BehaviorPreset[];
  saved: Version<Behavior>[];
  current: string;
  onApply: (behavior: Behavior) => void;
}) {
  const [selected, setSelected] = useState("Grooming");
  const [filter, setFilter] = useState("全部");
  const [query, setQuery] = useState("");
  const savedIds = new Set(saved.map((item) => item.content.behavior_id));
  const entries: (BehaviorPreset & { saved_version?: number })[] = [
    ...saved.map((item) => {
      const preset = presets.find(
        (entry) => entry.id === item.content.behavior_id,
      );
      return {
        id: item.content.behavior_id,
        category: preset?.category || "自定义行为",
        summary: item.content.definition,
        distinction: `已发布定义 v${item.version}；载入后可继续修改并发布新版本。`,
        participant_rule: String(
          item.content.participant_rule || "记录全部相关参与者。",
        ),
        content: item.content,
        saved_version: item.version,
      };
    }),
    ...presets.filter((preset) => !savedIds.has(preset.id)),
  ];
  const visible = entries.filter(
    (preset) =>
      (filter === "全部" ||
        (filter === "已保存定义"
          ? preset.saved_version !== undefined
          : filter === "群体行为"
            ? preset.category.startsWith("群体")
            : preset.category === filter)) &&
      `${preset.id} ${preset.content.display_name} ${preset.summary}`
        .toLowerCase()
        .includes(query.trim().toLowerCase()),
  );
  const active = visible.find((preset) => preset.id === selected) || visible[0];
  return (
    <section className="behavior-library" aria-label="行为规范库">
      <div className="library-heading">
        <div className="library-title">
          <span className="library-symbol">
            <BookOpen size={22} />
          </span>
          <div>
            <h2>行为规范库</h2>
            <p>预置模板可修改，也可新建任意自定义行为；发布后保存在本机。</p>
          </div>
        </div>
        <button
          className="primary"
          onClick={() => onApply(newCustomBehavior())}
        >
          <Plus size={16} /> 新建自定义行为
        </button>
      </div>
      <div className="library-toolbar">
        <div className="library-filters" aria-label="行为分类">
          {FILTERS.map((item) => (
            <button
              key={item}
              aria-pressed={filter === item}
              className={filter === item ? "selected" : ""}
              onClick={() => setFilter(item)}
            >
              {item}
            </button>
          ))}
        </div>
        <label className="catalog-search">
          <Search size={16} />
          <input
            aria-label="搜索行为"
            placeholder="搜索行为名称或关键词"
            value={query}
            onChange={(event) => setQuery(event.target.value)}
          />
        </label>
      </div>
      <div className="behavior-grid">
        {visible.map((preset) => (
          <button
            key={preset.id}
            className={`behavior-tile ${active?.id === preset.id ? "selected" : ""}`}
            aria-label={`查看${preset.content.display_name}定义`}
            aria-pressed={active?.id === preset.id}
            onClick={() => setSelected(preset.id)}
          >
            <div className="tile-top">
              <span className="behavior-category">{preset.category}</span>
              {preset.saved_version !== undefined && (
                <span className="saved-definition">
                  已保存 v{preset.saved_version}
                </span>
              )}
              {current === preset.id && (
                <span className="editing-label">当前编辑</span>
              )}
            </div>
            <strong>{preset.content.display_name}</strong>
            <span className="behavior-code">{preset.id}</span>
            <p>{preset.summary}</p>
          </button>
        ))}
      </div>
      {visible.length === 0 && (
        <div className="catalog-empty" role="status">
          没有匹配的行为。可以调整关键词或分类。
        </div>
      )}
      {active && (
        <section className="definition-preview" aria-label="行为定义预览">
          <div className="preview-heading">
            <div>
              <span className="section-kicker">
                DEFINITION PREVIEW · 参考草案
              </span>
              <h3>
                {active.content.display_name}
                <small>{active.id}</small>
              </h3>
            </div>
            <button
              className="primary"
              onClick={() => onApply(structuredClone(active.content))}
            >
              <ArrowDownToLine size={16} />
              载入此定义
            </button>
          </div>
          <p className="preview-definition">{active.content.definition}</p>
          <div className="participant-line">
            <Users size={16} />
            <span>
              {participantCountLabel(active.content)} ·{" "}
              {active.participant_rule}
              {active.content.clip_duration_s != null &&
                ` · 默认裁剪 ${active.content.clip_duration_s} 秒`}
            </span>
          </div>
          <div className="definition-columns">
            <div>
              <h4>必要证据</h4>
              <ul>
                {active.content.required_evidence.map((item) => (
                  <li key={item}>{item}</li>
                ))}
              </ul>
            </div>
            <div>
              <h4>排除与易混淆情况</h4>
              <ul>
                {active.content.exclusions.map((item) => (
                  <li key={item}>{item}</li>
                ))}
              </ul>
            </div>
          </div>
          <div className="definition-distinction">
            <strong>判定边界</strong>
            <p>{active.distinction}</p>
          </div>
          <p className="catalog-note">
            载入只改变当前编辑内容；保存草稿供下次继续编辑，发布后才用于新任务和片段导出。已有版本与任务快照保持不变，模板尚未完成实验标定和识别效果验证。
          </p>
        </section>
      )}
    </section>
  );
}

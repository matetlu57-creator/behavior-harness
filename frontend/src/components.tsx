import { useEffect, useState, type ReactNode } from "react";
import {
  History,
  Save,
  Upload,
  RotateCcw,
  GitCompareArrows,
} from "lucide-react";
import { api } from "./api";
import type { Version } from "./types";

export function Card({
  title,
  subtitle,
  children,
  action,
  className = "",
}: {
  title: string;
  subtitle?: string;
  children: ReactNode;
  action?: ReactNode;
  className?: string;
}) {
  return (
    <section className={`card ${className}`}>
      <div className="card-head">
        <div>
          <h3>{title}</h3>
          {subtitle && <p>{subtitle}</p>}
        </div>
        {action}
      </div>
      {children}
    </section>
  );
}
export function Empty({
  icon,
  title,
  children,
}: {
  icon: ReactNode;
  title: string;
  children: ReactNode;
}) {
  return (
    <div className="empty">
      <div className="empty-icon">{icon}</div>
      <h3>{title}</h3>
      <p>{children}</p>
    </div>
  );
}
export function VersionActions<T extends string | Record<string, unknown>>({
  kind,
  id,
  published,
  value,
  onChange,
  onPublished,
  notify,
}: {
  kind: string;
  id: string;
  published: Version<T>;
  value: T;
  onChange: (v: T) => void;
  onPublished: () => Promise<void>;
  notify: (s: string, error?: boolean) => void;
}) {
  const [history, setHistory] = useState<Version<T>[]>([]),
    [draftRevision, setDraftRevision] = useState(0),
    [diff, setDiff] = useState(""),
    [busy, setBusy] = useState(false),
    [chosen, setChosen] = useState(1);
  useEffect(() => {
    let active = true;
    setDiff("");
    setHistory([]);
    setChosen(1);
    setDraftRevision(0);
    api<{ revision: number; content: T } | null>(`/drafts/${kind}/${id}`)
      .then((d) => {
        if (active && d) {
          setDraftRevision(d.revision);
          onChange(d.content);
        }
      })
      .catch((e) => notify(e.message, true));
    return () => {
      active = false;
    };
  }, [kind, id, published.version]);
  async function act(fn: () => Promise<void>) {
    setBusy(true);
    try {
      await fn();
    } catch (e) {
      notify((e as Error).message, true);
    } finally {
      setBusy(false);
    }
  }
  return (
    <>
      <div className="editor-actions">
        <button
          disabled={busy}
          onClick={() =>
            act(async () => {
              const d = await api<{ revision: number }>(
                `/drafts/${kind}/${id}`,
                "POST",
                { expected_revision: draftRevision, content: value },
              );
              setDraftRevision(d.revision);
              notify("草稿已保存到本机数据库");
            })
          }
        >
          <Save size={15} />
          保存草稿
        </button>
        <button
          className="primary"
          disabled={busy}
          onClick={() =>
            act(async () => {
              await api(
                kind === "behavior"
                  ? "/behavior/versions"
                  : kind === "workflow"
                    ? "/workflows/default/versions"
                    : `/prompts/${id}/versions`,
                "POST",
                { expected_version: published.version, content: value },
              );
              await onPublished();
              notify("已发布新版本；已有任务保留原快照");
            })
          }
        >
          <Upload size={15} />
          发布版本
        </button>
        <button
          disabled={busy}
          onClick={() =>
            act(async () => {
              setHistory(await api<Version<T>[]>(`/versions/${kind}/${id}`));
            })
          }
        >
          <History size={15} />
          历史 / 恢复
        </button>
        <span className="muted">
          当前 v{published.version} · 草稿 r{draftRevision}
        </span>
      </div>
      {history.length > 0 && (
        <div className="history">
          <select
            aria-label="历史版本"
            value={chosen}
            onChange={(e) => setChosen(Number(e.target.value))}
          >
            {history.map((v) => (
              <option key={v.version} value={v.version}>
                v{v.version} · {new Date(v.created_at).toLocaleString()}
              </option>
            ))}
          </select>
          <button
            onClick={() => {
              const v = history.find((v) => v.version === chosen);
              if (v) {
                onChange(v.content);
                notify("已载入历史内容，发布后将产生新版本");
              }
            }}
          >
            <RotateCcw size={14} />
            恢复到编辑器
          </button>
          <button
            onClick={() =>
              act(async () => {
                const d = await api<{ diff: string }>(
                  `/versions/${kind}/${id}/diff?before=${chosen}&after=${published.version}`,
                );
                setDiff(d.diff || "两个版本内容相同");
              })
            }
          >
            <GitCompareArrows size={14} />
            与当前版本比较
          </button>
        </div>
      )}
      {diff && <pre className="diff">{diff}</pre>}
    </>
  );
}

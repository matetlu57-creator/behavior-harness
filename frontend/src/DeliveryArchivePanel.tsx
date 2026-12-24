import { useEffect, useState } from "react";
import { api } from "./api";

type Archive = {
  run_id: string;
  sample_count: number;
  bytes: number;
  requires_review: boolean;
  download_url: string;
  output_layout?: "behavior_clip_folders_v1";
  quantity_target_status?: "target_met" | "target_not_met" | null;
  quantity_target?: number | null;
  actual_event_count?: number | null;
  quantity_target_message?: string | null;
  archive_status?: "complete" | "partial";
  pending_count?: number;
};

export function DeliveryArchivePanel({
  conversationId,
  runId,
  revision,
}: {
  conversationId: string;
  runId: string;
  revision: string;
}) {
  const [archive, setArchive] = useState<Archive | null>(null);
  useEffect(() => {
    let active = true;
    const controller = new AbortController();
    void api<{ archive: Archive | null }>(
      `/conversations/${encodeURIComponent(conversationId)}/runs/${encodeURIComponent(runId)}/delivery`,
      "GET",
      undefined,
      { signal: controller.signal },
    )
      .then((result) => {
        if (active) setArchive(result.archive);
      })
      .catch(() => {});
    return () => {
      active = false;
      controller.abort();
    };
  }, [conversationId, runId, revision]);
  if (!archive || archive.run_id !== runId) return null;
  return (
    <p className="graph-actions" aria-label="整包下载">
      <a
        href={`/api/v1${archive.download_url}`}
        download={`behavior-${runId.slice(0, 12)}.zip`}
      >
        {archive.output_layout ? "下载按行为分类的结果" : "下载全部片段"}（
        {archive.sample_count} 段，
        {(archive.bytes / 1024 / 1024).toFixed(1)} MiB）
      </a>
      {archive.output_layout && <span>每段独立文件夹：视频＋三个 JSON</span>}
      {archive.archive_status === "partial" && (
        <span className="warning">部分交付（存在未决候选）</span>
      )}
      {Boolean(archive.pending_count) && (
        <span>另有 {archive.pending_count} 个未决候选已排除</span>
      )}
      {archive.quantity_target_status === "target_not_met" && (
        <span className="warning" aria-label="数量目标状态">
          {archive.quantity_target_message ||
            `数量目标未达标（当前 ${archive.sample_count} / 目标 ${archive.quantity_target || 50} 段）`}
        </span>
      )}
      {archive.quantity_target_status === "target_met" && (
        <span className="badge" aria-label="数量目标状态">
          {archive.quantity_target_message ||
            `数量目标已达标（当前 ${archive.sample_count} / 目标 ${archive.quantity_target || 50} 段）`}
        </span>
      )}
      {archive.requires_review && <span>待人工复核</span>}
    </p>
  );
}

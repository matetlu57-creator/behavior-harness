import { useEffect, useState } from "react";
import { Download, FileCheck2, LoaderCircle } from "lucide-react";
import { api, download } from "./api";
import { Card } from "./components";
import type { Behavior, ClipBundle, FileTransport, InputReport } from "./types";
import { formatSeconds, participantCountLabel } from "./behavior";

export function ClipExport({
  projectId,
  offline,
  report,
  behavior,
  behaviorVersion,
  notify,
  onBusy,
}: {
  projectId: string;
  offline: boolean;
  report: InputReport | null;
  behavior: Behavior;
  behaviorVersion: number;
  notify: (text: string, error?: boolean) => void;
  onBusy: (busy: boolean) => void;
}) {
  const [start, setStart] = useState("0"),
    [end, setEnd] = useState("30"),
    [startSeconds, setStartSeconds] = useState("0"),
    [endSeconds, setEndSeconds] = useState("1"),
    [mode, setMode] = useState<"seconds" | "frames">("seconds"),
    [participantIds, setParticipantIds] = useState("");
  const [busy, setBusy] = useState(false),
    [ack, setAck] = useState(false),
    [available, setAvailable] = useState(false),
    [bundles, setBundles] = useState<ClipBundle[]>([]);
  const declaredFps = Number(report?.declared_clip?.fps);
  const fps =
    Number.isFinite(declaredFps) && declaredFps > 0 ? declaredFps : null;
  function timeBoundary(value: number, rounding: (value: number) => number) {
    const position = value * (fps || 1);
    return Math.abs(position - Math.round(position)) <= 1e-7
      ? Math.round(position)
      : rounding(position);
  }
  const first =
    mode === "frames"
      ? Number(start)
      : timeBoundary(Number(startSeconds), Math.floor);
  const last =
    mode === "frames"
      ? Number(end)
      : timeBoundary(Number(endSeconds), Math.ceil);
  const nonempty =
    mode === "frames"
      ? start !== "" && end !== ""
      : startSeconds !== "" && endSeconds !== "";
  const validRange =
    nonempty &&
    Number.isInteger(first) &&
    Number.isInteger(last) &&
    first >= 0 &&
    last > first &&
    last - first <= 3000 &&
    last <= (report?.frame_count || 0) &&
    (mode === "frames" ||
      (fps !== null &&
        Number(startSeconds) >= 0 &&
        Number(endSeconds) > Number(startSeconds)));
  const selectedIds = new Set(
    participantIds
      .trim()
      .split(/[,，\s]+/)
      .filter(
        (value) =>
          /^\d+$/.test(value) &&
          Number.isSafeInteger(Number(value)) &&
          Number(value) > 0,
      )
      .map(Number),
  );
  const countRule = behavior.participant_count;
  const countMismatch =
    (countRule?.min != null && selectedIds.size < countRule.min) ||
    (countRule?.max != null && selectedIds.size > countRule.max);
  useEffect(() => {
    let active = true;
    setParticipantIds("");
    setBundles([]);
    setAck(false);
    setStart("0");
    setStartSeconds("0");
    const duration =
      behavior.clip_duration_s && behavior.clip_duration_s > 0
        ? behavior.clip_duration_s
        : 1;
    const initialEnd = Math.min(
      report?.frame_count || 30,
      fps ? Math.ceil(duration * fps) : 30,
    );
    setEnd(String(initialEnd));
    setEndSeconds(
      String(
        fps
          ? Math.min(duration, (report?.frame_count || initialEnd) / fps)
          : duration,
      ),
    );
    setMode(fps ? "seconds" : "frames");
    api<{ available: boolean }>("/clip-export/capabilities")
      .then((value) => {
        if (active) setAvailable(value.available);
      })
      .catch((error) => notify(error.message, true));
    if (projectId)
      api<ClipBundle[]>(`/projects/${projectId}/clip-exports`)
        .then((value) => {
          if (active) setBundles(value);
        })
        .catch((error) => notify(error.message, true));
    return () => {
      active = false;
    };
  }, [projectId, report?.id, behavior.behavior_id, behaviorVersion]);
  async function create() {
    if (!report) return;
    if (!validRange || countMismatch) {
      notify("请核对裁剪起止与参与数量；每次最多 3000 帧。", true);
      return;
    }
    try {
      const values = participantIds.trim()
        ? participantIds.trim().split(/[,，\s]+/)
        : [];
      if (
        values.some(
          (value) =>
            !/^\d+$/.test(value) ||
            Number(value) < 1 ||
            !Number.isSafeInteger(Number(value)),
        )
      )
        throw new Error("参与者编号须为正整数，多个编号用逗号分隔。");
      if (new Set(values.map(Number)).size !== values.length)
        throw new Error("不能重复填写视觉 ID。");
      setBusy(true);
      onBusy(true);
      const bundle = await api<ClipBundle>(
        `/projects/${projectId}/clip-exports`,
        "POST",
        {
          input_id: report.id,
          ...(mode === "frames"
            ? { start_frame: first, end_frame: last }
            : {
                start_seconds: Number(startSeconds),
                end_seconds: Number(endSeconds),
              }),
          behavior_id: behavior.behavior_id,
          expected_behavior_version: behaviorVersion,
          participant_track_ids: values.map(Number),
          material_only: true,
        },
      );
      setBundles((old) => [bundle, ...old]);
      setAck(false);
      notify("四文件包已生成，状态为待复核材料；原始文件保持不变。");
    } catch (error) {
      notify((error as Error).message, true);
      try {
        setBundles(
          await api<ClipBundle[]>(`/projects/${projectId}/clip-exports`),
        );
      } catch {
        /* The original error remains visible if the local service is offline. */
      }
    } finally {
      setBusy(false);
      onBusy(false);
    }
  }
  return (
    <Card
      title="四文件片段导出"
      subtitle="原画面时间裁剪，无框线叠加；三个 JSON 与片段帧号对应。当前为手动指定的待复核材料。"
    >
      <div className="bundle-file-list">
        {["annotation.json", "metadata.json", "tracks.json", "clip.mp4"].map(
          (name) => (
            <span key={name}>
              <FileCheck2 size={15} />
              {name}
            </span>
          ),
        )}
      </div>
      {!offline && (
        <p className="export-notice">
          请选择“真实素材登记”项目并登记完整三文件，演示项目不生成真实片段。
        </p>
      )}
      {offline && !report?.input_complete && (
        <p className="export-notice">
          当前输入尚未齐全，请先登记原视频、tracks.json 和 metadata.json。
        </p>
      )}
      {!available && (
        <p className="export-notice">裁剪工具不可用，请查看本机环境状态。</p>
      )}
      <div className="export-range-toolbar">
        <strong>裁剪区间</strong>
        <div className="export-mode" aria-label="裁剪单位">
          <button
            disabled={busy || !fps}
            aria-pressed={mode === "seconds"}
            onClick={() => {
              if (mode === "frames" && fps && validRange) {
                setStartSeconds(String(first / fps));
                setEndSeconds(String(last / fps));
              }
              setMode("seconds");
            }}
          >
            按秒设置
          </button>
          <button
            disabled={busy}
            aria-pressed={mode === "frames"}
            onClick={() => {
              if (mode === "seconds" && validRange) {
                setStart(String(first));
                setEnd(String(last));
              }
              setMode("frames");
            }}
          >
            按帧设置
          </button>
        </div>
      </div>
      {mode === "seconds" ? (
        <div className="field-grid">
          <label>
            开始时间（秒，包含）
            <input
              aria-label="导出开始时间（秒）"
              type="number"
              min="0"
              step="any"
              value={startSeconds}
              disabled={busy}
              onChange={(event) => setStartSeconds(event.target.value)}
            />
          </label>
          <label>
            结束时间（秒，不包含）
            <input
              aria-label="导出结束时间（秒）"
              type="number"
              min="0"
              step="any"
              value={endSeconds}
              disabled={busy}
              onChange={(event) => setEndSeconds(event.target.value)}
            />
          </label>
        </div>
      ) : (
        <div className="field-grid">
          <label>
            开始帧（包含）
            <input
              aria-label="导出开始帧"
              type="number"
              min="0"
              step="1"
              value={start}
              disabled={busy}
              onChange={(event) => setStart(event.target.value)}
            />
          </label>
          <label>
            结束帧（不包含）
            <input
              aria-label="导出结束帧"
              type="number"
              min="1"
              step="1"
              value={end}
              disabled={busy}
              onChange={(event) => setEnd(event.target.value)}
            />
          </label>
        </div>
      )}
      {validRange && fps && (
        <div
          className="export-time-preview"
          aria-label="裁剪范围预览"
          aria-live="polite"
        >
          <div>
            <span>开始时间</span>
            <strong>{formatSeconds(first / fps)} 秒</strong>
          </div>
          <div>
            <span>结束时间</span>
            <strong>{formatSeconds(last / fps)} 秒</strong>
          </div>
          <div>
            <span>片段时长</span>
            <strong>
              {formatSeconds((last - first) / fps)} 秒 · {last - first} 帧
            </strong>
          </div>
        </div>
      )}
      {!validRange && (
        <p className="export-notice" role="status">
          请填写有效起止位置，范围须在视频内，且每次最多 3000 帧。
        </p>
      )}
      <p className="export-frame-note">
        时间与帧号都从当前输入视频的 0
        开始；结束位置不包含在内。按秒选择时，开始向前、结束向后对齐到完整帧。
        {validRange &&
          ` 预计对应 [${first}, ${last})，最终以视频解码核验为准。`}
        导出只保留视频画面，不含音轨。
        {behavior.clip_duration_s != null &&
          ` 该定义的默认裁剪时长为 ${behavior.clip_duration_s} 秒，可调整。`}
      </p>
      <div className="export-current-behavior">
        材料标签：
        <strong>
          {behavior.display_name} / {behavior.behavior_id} · v{behaviorVersion}
        </strong>
        <span>来自当前已发布的行为定义，不代表已识别到该行为。</span>
      </div>
      <section className="export-participants" aria-label="导出参与者">
        <h4>
          参与者 <span className="tag">{participantCountLabel(behavior)}</span>
        </h4>
        <div className="field-grid">
          <label>
            参与者视觉跟踪 ID
            <input
              aria-label="参与者视觉跟踪 ID"
              value={participantIds}
              disabled={busy}
              placeholder="例如 12, 25"
              onChange={(event) => setParticipantIds(event.target.value)}
            />
          </label>
        </div>
        <p className={countMismatch ? "export-notice" : "muted"} role="status">
          已选择 {selectedIds.size} 个不同视觉 ID。
          {countRule?.min != null
            ? `定义要求：${participantCountLabel(behavior)}。数量不符时不能导出。`
            : "当前未设数量规则；可留空，参与者保持未决。"}
        </p>
        <p className="muted">
          只填写所选帧段中实际存在的跟踪编号，无需设置角色。手动材料中的角色保持未分配，不按编号顺序推断发起方或受体。
        </p>
      </section>
      <label className="export-ack">
        <input
          type="checkbox"
          checked={ack}
          disabled={busy}
          onChange={(event) => setAck(event.target.checked)}
        />
        导出为待复核材料，行为和身份尚未确认
      </label>
      <button
        className="primary"
        onClick={() => void create()}
        disabled={
          busy ||
          !ack ||
          !projectId ||
          !offline ||
          !report?.valid ||
          !report?.input_complete ||
          !available ||
          !validRange ||
          countMismatch
        }
      >
        {busy ? (
          <LoaderCircle className="spin" size={16} />
        ) : (
          <FileCheck2 size={16} />
        )}{" "}
        {busy ? "正在裁剪并核验帧数…" : "生成四文件包"}
      </button>
      {busy && (
        <p className="muted">
          需要读取原视频、核对帧时序并编码片段。请等待结果；若连接中断，先检查下方导出记录再重试。
        </p>
      )}
      {bundles.length > 0 && (
        <div className="clip-export-history">
          <h4>已生成的材料包</h4>
          {bundles.map((bundle) => (
            <div className="clip-export-row" key={bundle.id}>
              <div>
                <strong>
                  {bundle.frame_count} 帧 · {bundle.behavior_id}
                </strong>
                <p>
                  [{bundle.start_frame}, {bundle.end_frame}) · 待复核 ·{" "}
                  {new Date(bundle.created_at).toLocaleString("zh-CN")}
                </p>
                {bundle.selection && (
                  <p>
                    {formatSeconds(bundle.selection.actual.start_seconds)}–
                    {formatSeconds(bundle.selection.actual.end_seconds)} 秒 ·
                    时长{" "}
                    {formatSeconds(bundle.selection.actual.duration_seconds)} 秒
                    {bundle.participant_count &&
                      ` · ${bundle.participant_count.selected_count} 个视觉 ID`}
                    {bundle.behavior_snapshot &&
                      ` · 行为 v${bundle.behavior_snapshot.version}`}
                  </p>
                )}
                <small>
                  {bundle.files.map((file) => file.name).join(" + ")}
                </small>
              </div>
              <button
                onClick={() =>
                  bundle.recovery_url
                    ? void api<ClipBundle>(bundle.recovery_url, "POST")
                        .then((restored) => {
                          setBundles((old) =>
                            old.map((item) =>
                              item.id === restored.id ? restored : item,
                            ),
                          );
                          notify("已恢复导出登记，未重新裁剪或覆盖文件。");
                        })
                        .catch((error) => notify(error.message, true))
                    : void download(
                        bundle.download_url,
                        `clip-${bundle.id.slice(0, 12)}.zip`,
                      ).catch((error) => notify(error.message, true))
                }
              >
                <Download size={15} />
                {bundle.recovery_url ? "恢复登记" : "下载 ZIP"}
              </button>
            </div>
          ))}
        </div>
      )}
    </Card>
  );
}

export function CloudFileStatus({
  notify,
}: {
  notify: (text: string, error?: boolean) => void;
}) {
  const [status, setStatus] = useState<
    | (FileTransport & {
        last_file_uri_test_passed?: boolean;
        last_file_uri_test_date?: string;
      })
    | null
  >(null);
  useEffect(() => {
    let active = true;
    api<typeof status>("/provider/file-transport")
      .then((value) => {
        if (active) setStatus(value);
      })
      .catch((error) => notify(error.message, true));
    return () => {
      active = false;
    };
  }, []);
  return (
    <Card
      title="视频文件接口"
      subtitle="按你的选择使用 Vertex AI + 私有 Cloud Storage，模型通过 gs:// 文件 URI 读取视频。"
    >
      <div className="environment-grid">
        <div>
          <span>调用路线</span>
          <strong>Vertex AI · 文件引用</strong>
        </div>
        <div>
          <span>本机配置</span>
          <strong>{status?.configured ? "已配置" : "尚未配置"}</strong>
        </div>
        <div>
          <span>独立文件链路实测</span>
          <strong>
            {status?.last_file_uri_test_passed
              ? `${status.last_file_uri_test_date} 通过`
              : "尚未验证"}
          </strong>
        </div>
        <div>
          <span>自动视频分析</span>
          <strong>尚未启用</strong>
        </div>
      </div>
      {status?.configured && (
        <p className="muted" style={{ marginTop: 14 }}>
          项目 {status.project_id} · {status.model} · 私有存储，约{" "}
          {status.lifecycle_delete_days}{" "}
          天后进入生命周期清理条件，具体删除时间由云端执行。
        </p>
      )}
      <p className="muted" style={{ marginTop: 10 }}>
        本页只读取配置与已保存的测试记录，不上传视频或调用模型。Cloud
        赠金是否抵扣以账户结算记录为准。
      </p>
    </Card>
  );
}

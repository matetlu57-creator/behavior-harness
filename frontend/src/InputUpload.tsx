import { useEffect, useRef, useState } from "react";
import { CheckCircle2, FileJson, UploadCloud, Video, X } from "lucide-react";
import type { InputReport } from "./types";

const INPUTS = [
  {
    id: "video",
    title: "原始视频",
    accept: ".mp4,.avi,.mkv,.mov",
    icon: Video,
    description: "与推理结果对应的原视频",
    detail: "MP4 / AVI / MKV / MOV · 最大 8 GiB",
  },
  {
    id: "tracks",
    title: "tracks.json",
    accept: ".json",
    icon: FileJson,
    description: "逐帧检测框、7 个关键点、置信度和跟踪 ID",
    detail: "支持 YOLO 导出与方案样例格式 · 最大 256 MiB",
  },
  {
    id: "metadata",
    title: "metadata.json",
    accept: ".json",
    icon: FileJson,
    description: "视频信息、推理参数、权重及来源校验信息",
    detail: "UTF-8 JSON · 最大 32 MiB",
  },
] as const;
type Slot = (typeof INPUTS)[number]["id"];

export function InputUpload({
  projectId,
  disabled,
  onBusy,
  onImported,
  notify,
}: {
  projectId: string;
  disabled: boolean;
  onBusy: (busy: boolean) => void;
  onImported: (report: InputReport) => void;
  notify: (text: string, error?: boolean) => void;
}) {
  const [files, setFiles] = useState<Partial<Record<Slot, File>>>({});
  const [progress, setProgress] = useState<number | null>(null);
  const [submitted, setSubmitted] = useState(false);
  const requestRef = useRef<XMLHttpRequest | null>(null);
  const active = useRef(true);
  useEffect(() => {
    active.current = true;
    return () => {
      active.current = false;
      if (requestRef.current) {
        requestRef.current.abort();
        onBusy(false);
      }
    };
  }, []);
  const uploading = progress !== null;
  function choose(slot: Slot, file?: File) {
    if (!file) return;
    const expected = slot === "tracks" ? "tracks.json" : "metadata.json";
    const validName =
      slot === "video"
        ? /\.(mp4|avi|mkv|mov)$/i.test(file.name)
        : file.name === expected;
    const limit =
      (slot === "video" ? 8192 : slot === "tracks" ? 256 : 32) * 1024 ** 2;
    if (!validName || !file.size || file.size > limit) {
      notify(`文件名称、类型或大小不符合要求：${file.name}`, true);
      return;
    }
    setFiles((old) => ({ ...old, [slot]: file }));
    setSubmitted(false);
  }
  async function upload() {
    if (
      !files.video ||
      !files.tracks ||
      !files.metadata ||
      disabled ||
      uploading ||
      submitted
    )
      return;
    const data = new FormData();
    INPUTS.forEach(({ id }) => data.append("files", files[id]!));
    const request = new XMLHttpRequest();
    requestRef.current = request;
    setProgress(0);
    onBusy(true);
    try {
      const report = await new Promise<InputReport>((resolve, reject) => {
        request.open(
          "POST",
          `/api/v1/projects/${encodeURIComponent(projectId)}/upload`,
        );
        request.upload.onprogress = (event) => {
          if (active.current && event.lengthComputable)
            setProgress(Math.round((event.loaded / event.total) * 100));
        };
        request.onload = () => {
          try {
            const body = JSON.parse(request.responseText);
            if (request.status >= 200 && request.status < 300) resolve(body);
            else
              reject(new Error(body.message || `导入失败 (${request.status})`));
          } catch {
            reject(new Error("未收到有效的预检结果，请检查本地服务状态。"));
          }
        };
        request.onerror = () =>
          reject(
            new Error("连接中断，未确认导入完成，请检查项目中的最新预检报告。"),
          );
        request.onabort = () =>
          reject(
            new Error(
              "已停止等待本次导入。若文件已传输完成，后台登记仍可能完成，请先查看项目最新预检报告；原始文件保持不变。",
            ),
          );
        request.send(data);
      });
      if (active.current) {
        setSubmitted(true);
        onImported(report);
        notify(
          report.valid
            ? "三个文件已导入，结构预检完成；视频解码和识别尚未执行"
            : "文件已登记，请根据预检报告处理配对或结构问题",
          !report.valid,
        );
      }
    } catch (error) {
      if (active.current) notify((error as Error).message, true);
    } finally {
      requestRef.current = null;
      if (active.current) setProgress(null);
      onBusy(false);
    }
  }
  return (
    <div className="input-upload">
      <div className="input-slots">
        {INPUTS.map((item, index) => (
          <div
            className={`input-slot ${files[item.id] ? "has-file" : ""}`}
            key={item.id}
          >
            <div className="input-slot-head">
              <span>{String(index + 1).padStart(2, "0")}</span>
              <item.icon size={22} />
            </div>
            <h4>
              {item.title}
              <span>必需</span>
            </h4>
            <p>{item.description}</p>
            <small>{item.detail}</small>
            <label
              className={`file-picker ${disabled || uploading ? "disabled" : ""}`}
            >
              <input
                type="file"
                aria-label={`选择${item.title}`}
                accept={item.accept}
                disabled={disabled || uploading}
                onChange={(event) => {
                  choose(item.id, event.target.files?.[0]);
                  event.target.value = "";
                }}
              />
              <UploadCloud size={15} />
              {files[item.id] ? "重新选择" : "选择文件"}
            </label>
            {files[item.id] && (
              <div className="chosen-file">
                <CheckCircle2 size={14} />
                <span title={files[item.id]!.name}>
                  {files[item.id]!.name}
                  <small>
                    {(files[item.id]!.size / 1024 ** 2).toFixed(2)} MiB ·
                    {submitted ? "已提交，查看预检报告" : "已选择，待预检"}
                  </small>
                </span>
              </div>
            )}
          </div>
        ))}
      </div>
      <div className="import-action-row">
        <p>
          上传在本机创建独立副本。视频较大时，可使用下方的绝对路径登记，直接读取原件并计算哈希。
        </p>
        <button
          className="primary"
          disabled={
            disabled ||
            uploading ||
            submitted ||
            INPUTS.some(({ id }) => !files[id])
          }
          onClick={() => void upload()}
        >
          <UploadCloud size={16} />
          {submitted ? "本批文件已登记" : "导入 3 个文件并预检"}
        </button>
      </div>
      {uploading && (
        <div className="upload-progress" role="status">
          <div>
            <span>
              {progress === 100
                ? "文件传输完成，正在计算哈希并检查结构…"
                : `正在传输到本地工作台 · ${progress}%`}
            </span>
            <button
              aria-label="取消上传"
              onClick={() => requestRef.current?.abort()}
            >
              <X size={14} />
              取消
            </button>
          </div>
          <progress max={100} value={progress} />
          <p>传输进度不代表预检已经通过。请等待报告返回，期间保持页面打开。</p>
        </div>
      )}
    </div>
  );
}

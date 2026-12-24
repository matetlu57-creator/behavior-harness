import type { InputReport } from "./types";

export type UploadGroup = {
  label: string;
  files: File[];
  errors: string[];
};
const videos = new Set(["mp4", "avi", "mkv", "mov"]);
const jsonNames = new Set(["tracks.json", "metadata.json", "annotation.json"]);

export function groupBatchFiles(files: File[]) {
  const grouped = new Map<string, File[]>();
  let ignored = 0;
  for (const file of files) {
    if (
      !jsonNames.has(file.name) &&
      !videos.has(file.name.split(".").at(-1)?.toLowerCase() || "")
    ) {
      ignored += 1;
      continue;
    }
    const relative = file.webkitRelativePath || file.name;
    const segments = relative.split("/");
    if (
      segments.some(
        (part) => !part || part === "." || part === ".." || part.includes("\\"),
      )
    ) {
      throw new Error("所选文件包含不安全的目录路径，请重新选择素材目录。");
    }
    const label = segments.slice(0, -1).join("/") || "本次选择";
    grouped.set(label, [...(grouped.get(label) || []), file]);
  }
  const groups: UploadGroup[] = [...grouped].map(([label, members]) => {
    const names = members.map((f) => f.name);
    const errors: string[] = [];
    if (label.length > 200)
      errors.push("目录路径超过200字，请使用较短的素材总目录");
    if (new Set(names.map((name) => name.toLowerCase())).size !== names.length)
      errors.push("同一目录出现重名文件");
    if (
      members.filter((f) =>
        videos.has(f.name.split(".").at(-1)?.toLowerCase() || ""),
      ).length !== 1
    )
      errors.push("每个目录须有且仅有一个原视频");
    for (const name of ["tracks.json", "metadata.json"])
      if (!names.includes(name)) errors.push(`缺少 ${name}`);
    if (
      members.some(
        (f) =>
          f.size >
          (videos.has(f.name.split(".").at(-1)?.toLowerCase() || "")
            ? 8 * 1024 ** 3
            : f.name === "tracks.json"
              ? 256 * 1024 ** 2
              : 32 * 1024 ** 2),
      )
    )
      errors.push("有文件超过单文件大小限制");
    return { label, files: members, errors };
  });
  return { groups, ignored };
}

export class UploadUncertain extends Error {}

export function uploadBatchGroup(
  projectId: string,
  files: File[],
  onProgress: (percent: number | null) => void,
  signal: AbortSignal,
): Promise<InputReport> {
  return new Promise((resolve, reject) => {
    const request = new XMLHttpRequest();
    const abort = () => request.abort();
    const finish = () => signal.removeEventListener("abort", abort);
    request.open("POST", `/api/v1/projects/${projectId}/upload`);
    request.upload.onprogress = (event) =>
      onProgress(
        event.lengthComputable
          ? Math.round((event.loaded / event.total) * 100)
          : null,
      );
    request.onload = () => {
      finish();
      let result;
      try {
        result = JSON.parse(request.responseText);
      } catch {
        reject(
          new UploadUncertain(
            "上传回执无法解析，请核对登记结果，不会自动重传。",
          ),
        );
        return;
      }
      if (request.status >= 200 && request.status < 300) resolve(result);
      else if (request.status >= 500)
        reject(
          new UploadUncertain("上传服务回执未知，请先核对，不会自动重传。"),
        );
      else reject(new Error(result.message || `上传失败 (${request.status})`));
    };
    request.onerror = () => {
      finish();
      reject(
        new UploadUncertain("连接中断，上传结果未知，请先核对，不会自动重传。"),
      );
    };
    request.onabort = () => {
      finish();
      reject(new UploadUncertain("已停止后续上传；当前组的登记结果需要核对。"));
    };
    signal.addEventListener("abort", abort, { once: true });
    if (signal.aborted) {
      finish();
      reject(new UploadUncertain("上传已停止。"));
      return;
    }
    const form = new FormData();
    for (const file of files) form.append("files", file, file.name);
    request.send(form);
  });
}

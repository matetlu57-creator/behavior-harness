import { memo, useEffect, useRef, useState } from "react";

export type Overlay = {
  fps: number;
  width: number;
  height: number;
  frames: { detections: { track_id: number | null; box: number[] }[] }[];
};

const API_BASE = "/api/v1";
export const OVERLAY_TIMEOUT_MS = 15_000;

export type VideoLike = {
  currentTime: number;
  paused: boolean;
  ended: boolean;
  pause: () => void;
  removeAttribute: (name: string) => void;
  load?: () => void;
  addEventListener: (type: string, listener: EventListener) => void;
  removeEventListener: (type: string, listener: EventListener) => void;
  requestVideoFrameCallback?: (callback: VideoFrameRequestCallback) => number;
  cancelVideoFrameCallback?: (handle: number) => void;
};

type DocumentLike = {
  hidden: boolean;
  addEventListener: (type: string, listener: EventListener) => void;
  removeEventListener: (type: string, listener: EventListener) => void;
};

type WindowLike = {
  requestAnimationFrame: (callback: FrameRequestCallback) => number;
  cancelAnimationFrame: (handle: number) => void;
  addEventListener: (type: string, listener: EventListener) => void;
  removeEventListener: (type: string, listener: EventListener) => void;
};

function isAbortError(error: unknown): boolean {
  return error instanceof Error && error.name === "AbortError";
}

export async function fetchOverlayWithTimeout(
  overlayUrl: string,
  options: {
    signal?: AbortSignal;
    timeoutMs?: number;
    fetchImpl?: typeof fetch;
  } = {},
): Promise<Overlay> {
  const {
    signal: externalSignal,
    timeoutMs = OVERLAY_TIMEOUT_MS,
    fetchImpl = fetch,
  } = options;
  for (let attempt = 0; attempt < 2; attempt += 1) {
    if (externalSignal?.aborted) {
      const abortErr = new Error("Aborted");
      abortErr.name = "AbortError";
      throw abortErr;
    }
    const controller = new AbortController();
    let timedOut = false;
    const onExternalAbort = () => controller.abort();
    externalSignal?.addEventListener("abort", onExternalAbort, { once: true });
    const timer = globalThis.setTimeout(() => {
      timedOut = true;
      controller.abort();
    }, timeoutMs);
    try {
      const response = await fetchImpl(`${API_BASE}${overlayUrl}`, {
        method: "GET",
        signal: controller.signal,
        cache: "no-store",
      });
      if (!response.ok) {
        const data = await response
          .json()
          .catch(() => ({ message: `服务请求失败 (${response.status})` }));
        throw new Error(data.message || "请求失败");
      }
      return (await response.json()) as Overlay;
    } catch (error) {
      if (externalSignal?.aborted) {
        const abortErr = new Error("Aborted");
        abortErr.name = "AbortError";
        throw abortErr;
      }
      if (timedOut) {
        throw new Error(
          "加载审核ID叠层超时，本地服务可能处于空闲断连状态，请重试。",
        );
      }
      // Retry once transparently when an idle HTTP/1.1 keep-alive socket resets.
      if (attempt === 0 && error instanceof TypeError) {
        continue;
      }
      throw error;
    } finally {
      globalThis.clearTimeout(timer);
      externalSignal?.removeEventListener("abort", onExternalAbort);
    }
  }
  throw new Error("加载审核ID叠层失败，请重试。");
}

export function releaseVideoElement(element: VideoLike | null): void {
  if (!element) return;
  try {
    element.pause();
  } catch {
    /* Ignore pause errors during teardown. */
  }
  try {
    element.removeAttribute("src");
    element.load?.();
  } catch {
    /* Ignore media reset errors in non-browser environments. */
  }
}

export function releaseCanvasElement(
  target: Pick<HTMLCanvasElement, "width" | "height"> | null,
): void {
  if (!target) return;
  if (target.width !== 0) target.width = 0;
  if (target.height !== 0) target.height = 0;
}

export function drawOverlayFrame(
  target: Pick<HTMLCanvasElement, "width" | "height" | "getContext"> | null,
  overlay: Overlay,
  seconds: number,
  lastFrameRef: { current: number },
): boolean {
  if (
    !target ||
    !Number.isFinite(overlay.width) ||
    !Number.isFinite(overlay.height) ||
    overlay.width <= 0 ||
    overlay.height <= 0 ||
    !Number.isFinite(overlay.fps) ||
    overlay.fps <= 0 ||
    overlay.frames.length === 0
  ) {
    return false;
  }
  const ctx = target.getContext("2d");
  if (!ctx) return false;
  let resized = false;
  if (target.width !== overlay.width) {
    target.width = overlay.width;
    resized = true;
  }
  if (target.height !== overlay.height) {
    target.height = overlay.height;
    resized = true;
  }
  if (resized) {
    lastFrameRef.current = -1;
  }
  const safeSeconds = Number.isFinite(seconds) && seconds > 0 ? seconds : 0;
  const frameIndex = Math.min(
    overlay.frames.length - 1,
    Math.max(0, Math.floor(safeSeconds * overlay.fps + 1e-6)),
  );
  if (lastFrameRef.current === frameIndex) {
    return false;
  }
  lastFrameRef.current = frameIndex;
  ctx.clearRect(0, 0, target.width, target.height);
  const frame = overlay.frames[frameIndex];
  ctx.font = `${Math.max(12, overlay.width / 70)}px sans-serif`;
  ctx.lineWidth = Math.max(1, overlay.width / 700);
  ctx.strokeStyle = "#1262bd";
  ctx.fillStyle = "#1262bd";
  for (const d of frame?.detections ?? []) {
    if (!Array.isArray(d.box) || d.box.length < 4) continue;
    const [x1, y1, x2, y2] = d.box;
    ctx.strokeRect(x1, y1, x2 - x1, y2 - y1);
    ctx.fillText(
      d.track_id == null ? "ID ?" : `ID ${d.track_id}`,
      x1,
      Math.max(16, y1 - 3),
    );
  }
  return true;
}

export function attachVideoFrameLoop(
  element: VideoLike,
  onDraw: (seconds: number) => void,
  doc: DocumentLike = document,
  win: WindowLike = window,
): () => void {
  let disposed = false;
  let handle: number | null = null;
  let mode: "vfc" | "raf" | null = null;
  const supportsVfc =
    typeof element.requestVideoFrameCallback === "function" &&
    typeof element.cancelVideoFrameCallback === "function";

  const stopLoop = () => {
    if (handle === null) return;
    const currentHandle = handle;
    const currentMode = mode;
    handle = null;
    mode = null;
    if (currentMode === "vfc") {
      element.cancelVideoFrameCallback?.(currentHandle);
    } else if (currentMode === "raf") {
      win.cancelAnimationFrame(currentHandle);
    }
  };

  const shouldRun = () =>
    !disposed && !doc.hidden && !element.paused && !element.ended;

  const scheduleNext = () => {
    if (!shouldRun() || handle !== null) return;
    if (supportsVfc && element.requestVideoFrameCallback) {
      mode = "vfc";
      handle = element.requestVideoFrameCallback((_now, metadata) => {
        handle = null;
        mode = null;
        if (disposed) return;
        if (!doc.hidden) {
          onDraw(metadata?.mediaTime ?? element.currentTime);
        }
        if (shouldRun()) scheduleNext();
      });
    } else {
      mode = "raf";
      handle = win.requestAnimationFrame(() => {
        handle = null;
        mode = null;
        if (disposed) return;
        if (!doc.hidden) {
          onDraw(element.currentTime);
        }
        if (shouldRun()) scheduleNext();
      });
    }
  };

  const onPlay: EventListener = () => {
    if (disposed) return;
    if (doc.hidden) {
      element.pause();
      stopLoop();
      return;
    }
    stopLoop();
    onDraw(element.currentTime);
    scheduleNext();
  };

  const onPauseOrEnd: EventListener = () => {
    stopLoop();
    if (!disposed && !doc.hidden) {
      onDraw(element.currentTime);
    }
  };

  const onSeekOrLoad: EventListener = () => {
    if (!disposed && !doc.hidden) {
      onDraw(element.currentTime);
    }
  };

  const onVisibilityChange: EventListener = () => {
    if (disposed) return;
    if (doc.hidden) {
      if (!element.paused) element.pause();
      stopLoop();
    } else {
      onDraw(element.currentTime);
      if (shouldRun()) scheduleNext();
    }
  };

  const onPageHide: EventListener = () => {
    if (disposed) return;
    if (!element.paused) element.pause();
    stopLoop();
  };

  element.addEventListener("play", onPlay);
  element.addEventListener("pause", onPauseOrEnd);
  element.addEventListener("ended", onPauseOrEnd);
  element.addEventListener("seeked", onSeekOrLoad);
  element.addEventListener("loadeddata", onSeekOrLoad);
  doc.addEventListener("visibilitychange", onVisibilityChange);
  win.addEventListener("pagehide", onPageHide);

  if (!doc.hidden) {
    onDraw(element.currentTime);
  }
  if (shouldRun()) {
    scheduleNext();
  }

  return () => {
    disposed = true;
    stopLoop();
    element.removeEventListener("play", onPlay);
    element.removeEventListener("pause", onPauseOrEnd);
    element.removeEventListener("ended", onPauseOrEnd);
    element.removeEventListener("seeked", onSeekOrLoad);
    element.removeEventListener("loadeddata", onSeekOrLoad);
    doc.removeEventListener("visibilitychange", onVisibilityChange);
    win.removeEventListener("pagehide", onPageHide);
  };
}

export const OutputReviewVideo = memo(function OutputReviewVideo({
  previewUrl,
  overlayUrl,
}: {
  previewUrl: string;
  overlayUrl: string;
}) {
  const video = useRef<HTMLVideoElement>(null);
  const canvas = useRef<HTMLCanvasElement>(null);
  const overlayAbortRef = useRef<AbortController | null>(null);
  const lastFrameRef = useRef<number>(-1);
  const [overlay, setOverlay] = useState<Overlay | null>(null);
  const [loadingOverlay, setLoadingOverlay] = useState(false);
  const [error, setError] = useState("");

  // Release media pipeline and abort any pending overlay request on unmount.
  useEffect(() => {
    const element = video.current;
    return () => {
      overlayAbortRef.current?.abort();
      overlayAbortRef.current = null;
      releaseCanvasElement(canvas.current);
      releaseVideoElement(element);
    };
  }, []);

  // Reset stale overlay/error and pause playback when clip URLs change.
  useEffect(() => {
    overlayAbortRef.current?.abort();
    overlayAbortRef.current = null;
    lastFrameRef.current = -1;
    setOverlay(null);
    setLoadingOverlay(false);
    setError("");
    releaseCanvasElement(canvas.current);
    const element = video.current;
    if (element && !element.paused) {
      element.pause();
    }
  }, [previewUrl, overlayUrl]);

  // Pause active playback if tab becomes hidden or page hides, even without overlay.
  // Listeners on document/window are attached only while playing to keep idle cost zero.
  useEffect(() => {
    const element = video.current;
    if (!element) return;
    let listeningGlobal = false;

    const pauseIfHidden = () => {
      if (document.hidden && !element.paused) {
        element.pause();
      }
    };
    const pauseOnPageHide = () => {
      if (!element.paused) {
        element.pause();
      }
    };
    const detachGlobal = () => {
      if (!listeningGlobal) return;
      listeningGlobal = false;
      document.removeEventListener("visibilitychange", pauseIfHidden);
      window.removeEventListener("pagehide", pauseOnPageHide);
    };
    const attachGlobal = () => {
      if (document.hidden) {
        element.pause();
        return;
      }
      if (listeningGlobal) return;
      listeningGlobal = true;
      document.addEventListener("visibilitychange", pauseIfHidden);
      window.addEventListener("pagehide", pauseOnPageHide);
    };

    element.addEventListener("play", attachGlobal);
    element.addEventListener("pause", detachGlobal);
    element.addEventListener("ended", detachGlobal);
    if (!element.paused && !element.ended) {
      attachGlobal();
    }

    return () => {
      element.removeEventListener("play", attachGlobal);
      element.removeEventListener("pause", detachGlobal);
      element.removeEventListener("ended", detachGlobal);
      detachGlobal();
    };
  }, []);

  // Drive overlay drawing only while overlay is enabled and video is actively playing.
  useEffect(() => {
    const element = video.current;
    const targetCanvas = canvas.current;
    if (!element || !overlay) {
      lastFrameRef.current = -1;
      releaseCanvasElement(targetCanvas);
      return;
    }
    lastFrameRef.current = -1;
    const detach = attachVideoFrameLoop(element, (seconds) => {
      drawOverlayFrame(canvas.current, overlay, seconds, lastFrameRef);
    });
    return () => {
      detach();
      lastFrameRef.current = -1;
      releaseCanvasElement(targetCanvas);
    };
  }, [overlay]);

  async function toggleOverlay() {
    if (overlay) {
      overlayAbortRef.current?.abort();
      overlayAbortRef.current = null;
      setOverlay(null);
      setLoadingOverlay(false);
      setError("");
      return;
    }
    if (loadingOverlay) return;
    overlayAbortRef.current?.abort();
    const controller = new AbortController();
    overlayAbortRef.current = controller;
    setLoadingOverlay(true);
    setError("");
    try {
      const loaded = await fetchOverlayWithTimeout(overlayUrl, {
        signal: controller.signal,
      });
      if (overlayAbortRef.current !== controller || controller.signal.aborted) {
        return;
      }
      setOverlay(loaded);
    } catch (failure) {
      if (isAbortError(failure) || controller.signal.aborted) return;
      setError(failure instanceof Error ? failure.message : String(failure));
    } finally {
      if (overlayAbortRef.current === controller) {
        overlayAbortRef.current = null;
        setLoadingOverlay(false);
      }
    }
  }

  return (
    <div>
      <div style={{ position: "relative" }}>
        <video
          ref={video}
          src={`${API_BASE}${previewUrl}`}
          controls
          preload="none"
          playsInline
          style={{ display: "block", width: "100%" }}
        />
        {overlay && (
          <canvas
            ref={canvas}
            aria-label="原始视觉跟踪ID审核叠层"
            style={{
              position: "absolute",
              inset: 0,
              width: "100%",
              height: "100%",
              pointerEvents: "none",
            }}
          />
        )}
      </div>
      <button
        type="button"
        disabled={loadingOverlay}
        onClick={() => void toggleOverlay()}
      >
        {loadingOverlay
          ? "正在加载审核ID叠层…"
          : overlay
            ? "隐藏审核ID叠层"
            : "显示原始ID辅助审核"}
      </button>
      <p className="graph-hint">
        叠层仅供本地人工核对，下载视频保留原画面；视觉编号不代表生物学身份。
      </p>
      {error && <p role="alert">{error}</p>}
    </div>
  );
});

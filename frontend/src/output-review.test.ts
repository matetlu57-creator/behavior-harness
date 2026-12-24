import React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { api, isAbortError } from "./api";
import {
  attachVideoFrameLoop,
  drawOverlayFrame,
  fetchOverlayWithTimeout,
  OutputReviewVideo,
  releaseCanvasElement,
  releaseVideoElement,
  type Overlay,
  type VideoLike,
} from "./OutputReviewVideo";
import {
  AUTO_OPEN_LIMIT,
  awaitWithTimeout,
  buildInitialOpenMap,
  fetchReviewJson,
} from "./OutputReviewPanel";

function assert(condition: unknown, message: string): asserts condition {
  if (!condition) {
    throw new Error(`Assertion failed: ${message}`);
  }
}

function assertEqual<T>(actual: T, expected: T, message: string): void {
  if (actual !== expected) {
    throw new Error(
      `Assertion failed: ${message} (expected ${String(expected)}, got ${String(actual)})`,
    );
  }
}

class FakeEventTarget {
  listeners = new Map<string, Set<EventListener>>();

  addEventListener(type: string, listener: EventListener): void {
    let set = this.listeners.get(type);
    if (!set) {
      set = new Set();
      this.listeners.set(type, set);
    }
    set.add(listener);
  }

  removeEventListener(type: string, listener: EventListener): void {
    this.listeners.get(type)?.delete(listener);
  }

  dispatch(type: string): void {
    for (const listener of [...(this.listeners.get(type) ?? [])]) {
      listener({ type } as Event);
    }
  }

  listenerCount(type?: string): number {
    if (type) return this.listeners.get(type)?.size ?? 0;
    let total = 0;
    for (const set of this.listeners.values()) total += set.size;
    return total;
  }
}

function createFakeVideo(withVfc: boolean) {
  const target = new FakeEventTarget();
  let nextVfcId = 1;
  const activeVfc = new Map<number, VideoFrameRequestCallback>();
  let pauseCalls = 0;
  let loadCalls = 0;
  const removedAttrs: string[] = [];

  const video: VideoLike & {
    dispatch: (type: string) => void;
    listenerCount: (type?: string) => number;
    activeVfcCount: () => number;
    triggerVfc: (mediaTime: number) => void;
    pauseCalls: () => number;
    loadCalls: () => number;
    removedAttrs: string[];
  } = {
    currentTime: 0,
    paused: true,
    ended: false,
    pause() {
      pauseCalls += 1;
      if (!this.paused) {
        this.paused = true;
        target.dispatch("pause");
      }
    },
    removeAttribute(name: string) {
      removedAttrs.push(name);
    },
    load() {
      loadCalls += 1;
    },
    addEventListener(type, listener) {
      target.addEventListener(type, listener);
    },
    removeEventListener(type, listener) {
      target.removeEventListener(type, listener);
    },
    dispatch(type) {
      target.dispatch(type);
    },
    listenerCount(type) {
      return target.listenerCount(type);
    },
    activeVfcCount() {
      return activeVfc.size;
    },
    triggerVfc(mediaTime: number) {
      const entries = [...activeVfc.entries()];
      activeVfc.clear();
      for (const [, cb] of entries) {
        cb(0, { mediaTime } as VideoFrameCallbackMetadata);
      }
    },
    pauseCalls: () => pauseCalls,
    loadCalls: () => loadCalls,
    removedAttrs,
  };

  if (withVfc) {
    video.requestVideoFrameCallback = (cb) => {
      const id = nextVfcId++;
      activeVfc.set(id, cb);
      return id;
    };
    video.cancelVideoFrameCallback = (id) => {
      activeVfc.delete(id);
    };
  }

  return video;
}

function createFakeDocAndWin() {
  const docTarget = new FakeEventTarget();
  const winTarget = new FakeEventTarget();
  let nextRafId = 1;
  const activeRaf = new Map<number, FrameRequestCallback>();

  const doc = {
    hidden: false,
    addEventListener: (type: string, listener: EventListener) =>
      docTarget.addEventListener(type, listener),
    removeEventListener: (type: string, listener: EventListener) =>
      docTarget.removeEventListener(type, listener),
    dispatch: (type: string) => docTarget.dispatch(type),
    listenerCount: () => docTarget.listenerCount(),
  };

  const win = {
    requestAnimationFrame: (cb: FrameRequestCallback) => {
      const id = nextRafId++;
      activeRaf.set(id, cb);
      return id;
    },
    cancelAnimationFrame: (id: number) => {
      activeRaf.delete(id);
    },
    addEventListener: (type: string, listener: EventListener) =>
      winTarget.addEventListener(type, listener),
    removeEventListener: (type: string, listener: EventListener) =>
      winTarget.removeEventListener(type, listener),
    dispatch: (type: string) => winTarget.dispatch(type),
    listenerCount: () => winTarget.listenerCount(),
    activeRafCount: () => activeRaf.size,
    triggerRaf: () => {
      const entries = [...activeRaf.entries()];
      activeRaf.clear();
      for (const [, cb] of entries) cb(0);
    },
  };

  return { doc, win };
}

async function testVfcLoopLifecycleAndIdlePause(): Promise<void> {
  const video = createFakeVideo(true);
  const { doc, win } = createFakeDocAndWin();
  const draws: number[] = [];

  const detach = attachVideoFrameLoop(
    video,
    (seconds) => draws.push(seconds),
    doc,
    win,
  );

  // Initial state: paused -> draws frame 0 once, ZERO active callbacks.
  assertEqual(draws.length, 1, "initial paused draw count");
  assertEqual(video.activeVfcCount(), 0, "no vFC scheduled while paused");

  // Play starts exactly one callback; duplicate play never spawns parallel chains.
  video.paused = false;
  video.dispatch("play");
  video.dispatch("play");
  assertEqual(
    video.activeVfcCount(),
    1,
    "single vFC handle after duplicate play",
  );

  // Frame ticks redraw and schedule exactly one successor while playing.
  video.triggerVfc(0.5);
  assertEqual(draws[draws.length - 1], 0.5, "vFC draws metadata.mediaTime");
  assertEqual(video.activeVfcCount(), 1, "exactly one next vFC scheduled");

  // Backgrounding tab pauses playback and immediately cancels vFC loop.
  doc.hidden = true;
  doc.dispatch("visibilitychange");
  assertEqual(video.paused, true, "hidden tab auto-pauses playing video");
  assertEqual(video.activeVfcCount(), 0, "hidden tab cancels vFC loop");

  // Returning to foreground redraws current frame without resuming playback.
  const drawsBeforeWake = draws.length;
  doc.hidden = false;
  doc.dispatch("visibilitychange");
  assertEqual(draws.length, drawsBeforeWake + 1, "wake redraws current frame");
  assertEqual(
    video.activeVfcCount(),
    0,
    "wake keeps loop stopped while paused",
  );

  // Seek while paused redraws once without scheduling a loop.
  video.currentTime = 1.25;
  video.dispatch("seeked");
  assertEqual(draws[draws.length - 1], 1.25, "seek redraws currentTime");
  assertEqual(video.activeVfcCount(), 0, "seek while paused schedules no vFC");

  // pagehide pauses playing video and cancels vFC loop.
  video.paused = false;
  video.dispatch("play");
  assertEqual(video.activeVfcCount(), 1, "play restarts vFC loop");
  win.dispatch("pagehide");
  assertEqual(video.paused, true, "pagehide pauses video");
  assertEqual(video.activeVfcCount(), 0, "pagehide cancels vFC loop");

  // Cleanup removes every registered listener cleanly.
  detach();
  assertEqual(video.listenerCount(), 0, "video listeners detached");
  assertEqual(doc.listenerCount(), 0, "document listeners detached");
  assertEqual(win.listenerCount(), 0, "window listeners detached");
}

async function testRafFallbackLoop(): Promise<void> {
  const video = createFakeVideo(false);
  const { doc, win } = createFakeDocAndWin();
  const draws: number[] = [];

  const detach = attachVideoFrameLoop(
    video,
    (seconds) => draws.push(seconds),
    doc,
    win,
  );
  assertEqual(win.activeRafCount(), 0, "no rAF while paused");

  video.paused = false;
  video.currentTime = 0.25;
  video.dispatch("play");
  assertEqual(win.activeRafCount(), 1, "rAF scheduled when vFC unavailable");

  video.currentTime = 0.75;
  win.triggerRaf();
  assertEqual(draws[draws.length - 1], 0.75, "rAF draws updated currentTime");
  assertEqual(win.activeRafCount(), 1, "single rAF rescheduled while playing");

  video.pause();
  assertEqual(win.activeRafCount(), 0, "pause cancels rAF");
  detach();
}

async function testCanvasNoPerFrameReallocationAndTeardown(): Promise<void> {
  let width = 0;
  let height = 0;
  let widthSets = 0;
  let heightSets = 0;
  let clearCalls = 0;
  let strokeCalls = 0;

  const fakeCtx = {
    font: "",
    lineWidth: 1,
    strokeStyle: "",
    fillStyle: "",
    clearRect() {
      clearCalls += 1;
    },
    strokeRect() {
      strokeCalls += 1;
    },
    fillText() {},
  } as unknown as CanvasRenderingContext2D;

  const fakeCanvas = {
    get width() {
      return width;
    },
    set width(v: number) {
      width = v;
      widthSets += 1;
    },
    get height() {
      return height;
    },
    set height(v: number) {
      height = v;
      heightSets += 1;
    },
    getContext(kind: string) {
      return kind === "2d" ? fakeCtx : null;
    },
  } as unknown as HTMLCanvasElement;

  const overlay: Overlay = {
    fps: 10,
    width: 640,
    height: 360,
    frames: [
      { detections: [{ track_id: 1, box: [10, 20, 110, 120] }] },
      { detections: [{ track_id: 2, box: [20, 30, 120, 130] }] },
    ],
  };

  const lastFrame = { current: -1 };
  assertEqual(
    drawOverlayFrame(fakeCanvas, overlay, 0.0, lastFrame),
    true,
    "frame 0 draws",
  );
  assertEqual(
    drawOverlayFrame(fakeCanvas, overlay, 0.02, lastFrame),
    false,
    "same frame index skips redraw",
  );
  assertEqual(
    drawOverlayFrame(fakeCanvas, overlay, 0.12, lastFrame),
    true,
    "frame 1 draws",
  );
  assertEqual(widthSets, 1, "canvas width assigned only once across frames");
  assertEqual(heightSets, 1, "canvas height assigned only once across frames");
  assertEqual(clearCalls, 2, "clearRect called only on frame changes");
  assertEqual(strokeCalls, 2, "strokeRect called only on frame changes");

  releaseCanvasElement(fakeCanvas);
  assertEqual(width, 0, "releaseCanvasElement resets width to 0");
  assertEqual(height, 0, "releaseCanvasElement resets height to 0");

  const video = createFakeVideo(true);
  video.paused = false;
  releaseVideoElement(video);
  assertEqual(video.pauseCalls(), 1, "releaseVideoElement pauses video");
  assertEqual(video.removedAttrs[0], "src", "releaseVideoElement strips src");
  assertEqual(
    video.loadCalls(),
    1,
    "releaseVideoElement resets media pipeline",
  );
}

async function testTimeoutAbortAndKeepAliveRetry(): Promise<void> {
  // 1. Hung fetch times out cleanly and aborts underlying AbortSignal.
  let observedSignal: AbortSignal | undefined;
  const hungFetch: typeof fetch = (_input, init) => {
    observedSignal = init?.signal ?? undefined;
    return new Promise((_resolve, reject) => {
      init?.signal?.addEventListener("abort", () => {
        const err = new Error("Aborted");
        err.name = "AbortError";
        reject(err);
      });
    });
  };

  let timedOutMsg = "";
  try {
    await fetchOverlayWithTimeout("/clips/1/overlay", {
      timeoutMs: 25,
      fetchImpl: hungFetch,
    });
  } catch (err) {
    timedOutMsg = err instanceof Error ? err.message : String(err);
  }
  assert(
    timedOutMsg.includes("超时"),
    `expected timeout message, got: ${timedOutMsg}`,
  );
  assertEqual(observedSignal?.aborted, true, "hung fetch signal aborted");

  // 2. Stale keep-alive TypeError on GET retries once transparently.
  let getAttempts = 0;
  const retryFetch: typeof fetch = async () => {
    getAttempts += 1;
    if (getAttempts === 1) {
      throw new TypeError("Failed to fetch");
    }
    return new Response(
      JSON.stringify({ fps: 10, width: 320, height: 240, frames: [] }),
      { status: 200, headers: { "Content-Type": "application/json" } },
    );
  };
  const loaded = await fetchOverlayWithTimeout("/clips/1/overlay", {
    timeoutMs: 500,
    fetchImpl: retryFetch,
  });
  assertEqual(getAttempts, 2, "GET retries once after stale socket TypeError");
  assertEqual(loaded.width, 320, "GET returns payload after retry");

  // 3. POST never auto-retries on network failure to preserve safety.
  let postAttempts = 0;
  const postFailFetch: typeof fetch = async () => {
    postAttempts += 1;
    throw new TypeError("Failed to fetch");
  };
  let postFailed = false;
  try {
    await fetchReviewJson("/conversations/c/runs/r/output-review", {
      method: "POST",
      body: { ok: true },
      timeoutMs: 500,
      fetchImpl: postFailFetch,
    });
  } catch {
    postFailed = true;
  }
  assertEqual(postFailed, true, "POST failure surfaces to caller");
  assertEqual(postAttempts, 1, "POST does not auto-retry");

  // 4. awaitWithTimeout rejects hung post-submit refresh cleanly.
  let refreshErr = "";
  try {
    await awaitWithTimeout(new Promise<void>(() => {}), 25, "刷新超时");
  } catch (err) {
    refreshErr = err instanceof Error ? err.message : String(err);
  }
  assertEqual(refreshErr, "刷新超时", "awaitWithTimeout guards hung refresh");

  // 5. Shared api() enforces timeout, caller AbortSignal, 1x GET retry, and 0x POST retry.
  let apiHungAborted = false;
  const apiHungFetch: typeof fetch = (_input, init) =>
    new Promise((_resolve, reject) => {
      init?.signal?.addEventListener("abort", () => {
        apiHungAborted = true;
        const err = new Error("Aborted");
        err.name = "AbortError";
        reject(err);
      });
    });
  let apiTimeoutMsg = "";
  try {
    await api("/health", "GET", undefined, {
      timeoutMs: 25,
      fetchImpl: apiHungFetch,
    });
  } catch (err) {
    apiTimeoutMsg = err instanceof Error ? err.message : String(err);
  }
  assert(apiTimeoutMsg.includes("超时"), `api() GET timeout: ${apiTimeoutMsg}`);
  assertEqual(apiHungAborted, true, "api() aborts hung request on timeout");

  let apiGetAttempts = 0;
  const apiGetRetry: typeof fetch = async () => {
    apiGetAttempts += 1;
    if (apiGetAttempts === 1) throw new TypeError("Failed to fetch");
    return new Response(JSON.stringify({ ok: true }), {
      status: 200,
      headers: { "Content-Type": "application/json" },
    });
  };
  const apiRes = await api<{ ok: boolean }>("/health", "GET", undefined, {
    timeoutMs: 500,
    fetchImpl: apiGetRetry,
  });
  assertEqual(apiGetAttempts, 2, "api() GET retries once on stale keep-alive");
  assertEqual(apiRes.ok, true, "api() GET returns payload on retry");

  let apiPostAttempts = 0;
  let apiPostFailed = false;
  try {
    await api(
      "/projects",
      "POST",
      { name: "x" },
      {
        timeoutMs: 500,
        fetchImpl: async () => {
          apiPostAttempts += 1;
          throw new TypeError("Failed to fetch");
        },
      },
    );
  } catch {
    apiPostFailed = true;
  }
  assertEqual(apiPostFailed, true, "api() POST surfaces network error");
  assertEqual(apiPostAttempts, 1, "api() POST never auto-retries");

  const external = new AbortController();
  external.abort();
  let abortedFlag = false;
  try {
    await api("/health", "GET", undefined, {
      signal: external.signal,
      fetchImpl: apiGetRetry,
    });
  } catch (err) {
    abortedFlag = isAbortError(err);
  }
  assertEqual(abortedFlag, true, "api() preserves caller AbortError");
}

function testRenderAndAutoOpenLimits(): void {
  const html = renderToStaticMarkup(
    React.createElement(OutputReviewVideo, {
      previewUrl: "/conversations/c/artifacts/a/video",
      overlayUrl: "/conversations/c/runs/r/output-review/o/overlay",
    }),
  );
  assert(
    html.includes('preload="none"'),
    "OutputReviewVideo must use preload=none to prevent decoder explosion",
  );
  assert(
    html.includes("playsInline") || html.includes("playsinline"),
    "OutputReviewVideo must set playsInline",
  );
  assert(
    html.includes("显示原始ID辅助审核"),
    "OutputReviewVideo renders overlay toggle button",
  );

  const small = Array.from({ length: AUTO_OPEN_LIMIT }, (_, i) => ({
    output_id: `o${i}`,
  }));
  const smallOpen = buildInitialOpenMap(small, true);
  assertEqual(
    Object.values(smallOpen).filter(Boolean).length,
    AUTO_OPEN_LIMIT,
    "small review batches open all items by default",
  );

  const large = Array.from({ length: 50 }, (_, i) => ({
    output_id: `o${i}`,
  }));
  const largeOpen = buildInitialOpenMap(large, true);
  assertEqual(
    Object.values(largeOpen).filter(Boolean).length,
    1,
    "50-clip high-density review opens only first clip by default",
  );
  assertEqual(largeOpen.o0, true, "first clip starts open");
  assertEqual(largeOpen.o1, false, "remaining clips start collapsed");
  assertEqual(
    Object.keys(buildInitialOpenMap(small, false)).length,
    0,
    "no gate leaves items closed",
  );
}

export async function runOutputReviewTests(): Promise<void> {
  await testVfcLoopLifecycleAndIdlePause();
  await testRafFallbackLoop();
  await testCanvasNoPerFrameReallocationAndTeardown();
  await testTimeoutAbortAndKeepAliveRetry();
  testRenderAndAutoOpenLimits();
}

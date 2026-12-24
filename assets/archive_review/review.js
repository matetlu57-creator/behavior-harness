const $ = (id) => document.getElementById(id);
const video = $("video");
const canvas = $("overlay");
const ctx = canvas.getContext("2d");

// Cached hot DOM references to avoid repeated getElementById lookups in frame loops.
const errorEl = $("error");
const progressEl = $("progress");
const overallPassRateEl = $("overall-pass-rate");
const passRateOverallDetailEl = $("pass-rate-overall-detail");
const passRateByBehaviorEl = $("pass-rate-by-behavior");
const categoriesEl = $("categories");
const searchEl = $("search");
const statusEl = $("status");
const listCountEl = $("list-count");
const clipListEl = $("clip-list");
const emptyEl = $("empty");
const detailEl = $("detail");
const previousEl = $("previous");
const nextEl = $("next");
const positionEl = $("position");
const targetIdsEl = $("target-ids");
const allClipIdsEl = $("all-clip-ids");
const stageTitleEl = $("stage-title");
const stagePlayToggleEl = $("stage-play-toggle");
const stagePreviewCropEl = $("stage-preview-crop");
const stagePlayheadEl = $("stage-playhead");
const stageTimeEl = $("stage-time");
const stageTimelineEl = $("stage-timeline");
const stageDragTipEl = $("stage-drag-tip");
const stageMaskLeftEl = $("stage-mask-left");
const stageMaskRightEl = $("stage-mask-right");
const stageCropFillEl = $("stage-crop-fill");
const stageHandleStartEl = $("stage-handle-start");
const stageHandleEndEl = $("stage-handle-end");
const stageCropBadgeEl = $("stage-crop-badge");
const stageQuickCropEl = $("stage-quick-crop");
const stageCropStatusEl = $("stage-crop-status");
const playbackIdleNoticeEl = $("playback-idle-notice");
const croppedExportsEl = $("cropped-exports");
const cropCountEl = $("crop-count");
const cropDirHintEl = $("crop-dir-hint");
const cropListEl = $("crop-list");
const missingTargetsEl = $("missing-targets");
const frameClockEl = $("frame-clock");
const overlayStatusEl = $("overlay-status");
const showOverlayEl = $("show-overlay");
const showOthersEl = $("show-others");
const pickOnVideoEl = $("pick-on-video");
const speedEl = $("speed");
const loopEl = $("loop");
const correctedBehaviorEl = $("corrected-behavior");
const noteEl = $("note");
const saveStatusEl = $("save-status");
const currentStatusEl = $("current-status");
const decisionButtons = [...document.querySelectorAll("[data-decision]")];

const colors = [
  "#ffe066",
  "#6ee7ff",
  "#ffa1ce",
  "#99f59c",
  "#ceb3ff",
  "#ffaf70",
  "#a8e9e5",
  "#f4c9ff",
];
const statusNames = {
  pending: "待审核",
  accepted: "通过",
  rejected: "不通过",
  uncertain: "存疑",
};

const PASS_RATE_UNAVAILABLE = "无法计算";
const DEFAULT_REQUEST_TIMEOUT_MS = 15_000;
const CROP_REQUEST_TIMEOUT_MS = 135_000;
const IDLE_PAUSE_MS = 5 * 60 * 1000;
const ACTIVITY_THROTTLE_MS = 1_000;

let data,
  selected,
  filtered = [],
  category = "all",
  overlay = null,
  controller = null,
  saving = false;
const drafts = new Map();
const clipButtonById = new Map();
let activeClipButton = null;
let lastFrame = -1,
  lastPlayheadFrame = -1,
  lastStageTimeText = "",
  lastFrameClockText = "",
  lastMissing = "",
  selectedMouseIds = [],
  selectedMouseIdIndex = new Map(),
  cropStart = 0,
  cropEnd = 0,
  previewLooping = false,
  clipTrackCounts = new Map(),
  exportingCrop = false,
  dragState = null,
  quickCropTimer = null,
  vfcHandle = null,
  rafHandle = null,
  pumpActive = false,
  idleTimer = null,
  lastActivityResetAt = 0;

function element(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

function time(seconds) {
  const safe = Number.isFinite(seconds) && seconds > 0 ? seconds : 0;
  const minutes = Math.floor(safe / 60);
  return `${String(minutes).padStart(2, "0")}:${(safe % 60).toFixed(2).padStart(5, "0")}`;
}

function decision(id) {
  return data.reviews[id]?.decision || "pending";
}

function error(message) {
  errorEl.textContent = message;
  errorEl.hidden = !message;
}

function showIdleNotice(message) {
  if (!playbackIdleNoticeEl) return;
  playbackIdleNoticeEl.textContent = message || "";
  playbackIdleNoticeEl.hidden = !message;
}

function clearIdleNotice() {
  showIdleNotice("");
}

function createRequestSignal(userSignal, timeoutMs) {
  let timedOut = false;
  if (
    typeof AbortSignal !== "undefined" &&
    typeof AbortSignal.timeout === "function"
  ) {
    const timeoutSignal = AbortSignal.timeout(timeoutMs);
    if (!userSignal) {
      return {
        signal: timeoutSignal,
        cleanup() {},
        isTimeout: () => timeoutSignal.aborted,
      };
    }
    if (typeof AbortSignal.any === "function") {
      return {
        signal: AbortSignal.any([userSignal, timeoutSignal]),
        cleanup() {},
        isTimeout: () => !userSignal.aborted && timeoutSignal.aborted,
      };
    }
  }

  const ac = new AbortController();
  const onUserAbort = () => {
    ac.abort(userSignal.reason);
  };
  if (userSignal) {
    if (userSignal.aborted) {
      ac.abort(userSignal.reason);
    } else {
      userSignal.addEventListener("abort", onUserAbort, { once: true });
    }
  }
  const timerId = setTimeout(() => {
    timedOut = true;
    ac.abort(new DOMException("Request timed out", "TimeoutError"));
  }, timeoutMs);

  return {
    signal: ac.signal,
    cleanup() {
      clearTimeout(timerId);
      if (userSignal) userSignal.removeEventListener("abort", onUserAbort);
    },
    isTimeout: () => timedOut,
  };
}

function waitAbortable(ms, signal) {
  return new Promise((resolve, reject) => {
    if (signal?.aborted) {
      reject(signal.reason || new DOMException("Aborted", "AbortError"));
      return;
    }
    const timer = setTimeout(() => {
      signal?.removeEventListener("abort", onAbort);
      resolve();
    }, ms);
    const onAbort = () => {
      clearTimeout(timer);
      reject(signal.reason || new DOMException("Aborted", "AbortError"));
    };
    signal?.addEventListener("abort", onAbort, { once: true });
  });
}

async function request(url, options = {}) {
  const {
    timeoutMs = DEFAULT_REQUEST_TIMEOUT_MS,
    retries,
    signal: userSignal,
    ...fetchOptions
  } = options;
  const method = (fetchOptions.method || "GET").toUpperCase();
  const maxRetries = retries ?? (method === "GET" || method === "HEAD" ? 1 : 0);

  for (let attempt = 0; attempt <= maxRetries; attempt++) {
    const { signal, cleanup, isTimeout } = createRequestSignal(
      userSignal,
      timeoutMs,
    );
    try {
      const response = await fetch(url, {
        cache: "no-store",
        ...fetchOptions,
        signal,
      });
      if (!response.ok) {
        throw new Error(
          `请求失败 (${response.status})：${await response.text()}`,
        );
      }
      return await response.json();
    } catch (err) {
      if (userSignal?.aborted) {
        throw err;
      }
      const timedOut = isTimeout() || err?.name === "TimeoutError";
      const isTransientNetwork = err instanceof TypeError;
      if (attempt < maxRetries && isTransientNetwork && !timedOut) {
        await waitAbortable(150, userSignal);
        continue;
      }
      if (timedOut) {
        throw new Error(
          `请求超时（${Math.round(timeoutMs / 1000)} 秒），请检查本地审核服务是否仍在运行后重试。`,
          { cause: err },
        );
      }
      if (isTransientNetwork) {
        throw new Error(
          `网络连接中断（可能因空闲后连接重置），请稍后重试：${err.message}`,
          { cause: err },
        );
      }
      throw err;
    } finally {
      cleanup();
    }
  }
}

function label(behavior) {
  return data.behaviors[behavior] || behavior;
}

function formatPassRate(accepted, rejected) {
  const decided = accepted + rejected;
  if (decided <= 0) {
    return { decided: 0, rate: null, display: PASS_RATE_UNAVAILABLE };
  }
  const rate = accepted / decided;
  return {
    decided,
    rate,
    display: `${(rate * 100).toFixed(1)}%`,
  };
}

function computePassRateStats() {
  const behaviorOrder = Object.keys(data.behaviors || {});
  const buckets = new Map();
  for (const beh of behaviorOrder) {
    buckets.set(beh, { total: 0, accepted: 0, rejected: 0, uncertain: 0 });
  }
  const overall = { total: 0, accepted: 0, rejected: 0, uncertain: 0 };

  for (const s of data.samples) {
    if (!buckets.has(s.behavior)) {
      buckets.set(s.behavior, {
        total: 0,
        accepted: 0,
        rejected: 0,
        uncertain: 0,
      });
    }
    const bucket = buckets.get(s.behavior);
    const d = decision(s.id);
    overall.total += 1;
    bucket.total += 1;
    if (d === "accepted") {
      overall.accepted += 1;
      bucket.accepted += 1;
    } else if (d === "rejected") {
      overall.rejected += 1;
      bucket.rejected += 1;
    } else if (d === "uncertain") {
      overall.uncertain += 1;
      bucket.uncertain += 1;
    }
  }

  const byBehavior = [];
  for (const [beh, counts] of buckets.entries()) {
    if (counts.total === 0) continue;
    byBehavior.push({
      behavior: beh,
      label: label(beh),
      ...counts,
      ...formatPassRate(counts.accepted, counts.rejected),
    });
  }

  return {
    overall: {
      ...overall,
      ...formatPassRate(overall.accepted, overall.rejected),
    },
    byBehavior,
  };
}

function renderPassRateSummary() {
  if (!data) return;
  const stats = computePassRateStats();
  const ov = stats.overall;

  if (overallPassRateEl) {
    overallPassRateEl.textContent =
      ov.decided > 0
        ? `总通过率 ${ov.display} (${ov.accepted}/${ov.decided})`
        : `总通过率 ${PASS_RATE_UNAVAILABLE}`;
    overallPassRateEl.classList.toggle("unavailable", ov.decided === 0);
  }
  if (passRateOverallDetailEl) {
    passRateOverallDetailEl.textContent = `总通过率：${ov.display} (${ov.accepted} / ${ov.decided}，共 ${ov.total} 段)`;
  }
  if (passRateByBehaviorEl) {
    const chips = stats.byBehavior.map((item) => {
      const chip = element(
        "div",
        `pass-rate-chip${item.decided === 0 ? " unavailable" : ""}`,
      );
      chip.dataset.behavior = item.behavior;
      chip.title = `${item.label}：通过 ${item.accepted} / 不通过 ${item.rejected} / 存疑 ${item.uncertain} / 总计 ${item.total}`;
      chip.append(
        document.createTextNode(`${item.label} `),
        element("strong", "", item.display),
        element("span", "", `(${item.accepted}/${item.decided})`),
      );
      return chip;
    });
    passRateByBehaviorEl.replaceChildren(...chips);
  }
}

function updateProgress() {
  const count = data.samples.filter((s) => decision(s.id) !== "pending").length;
  progressEl.textContent = `已审核 ${count} / ${data.samples.length}`;
  renderPassRateSummary();
}

function renderCategories() {
  const categories = { all: "全部候选", ...data.behaviors };
  for (const behavior of new Set(data.samples.map((s) => s.behavior))) {
    if (!categories[behavior]) categories[behavior] = behavior;
  }
  const counts = new Map();
  for (const s of data.samples) {
    counts.set(s.behavior, (counts.get(s.behavior) || 0) + 1);
  }
  const buttons = [];
  for (const [key, name] of Object.entries(categories)) {
    const count = key === "all" ? data.samples.length : counts.get(key) || 0;
    const button = element("button", key === category ? "active" : "", name);
    button.type = "button";
    button.setAttribute("aria-pressed", String(key === category));
    button.dataset.behavior = key;
    button.append(element("span", "", count));
    button.onclick = () => {
      category = key;
      renderCategories();
      renderList();
    };
    buttons.push(button);
  }
  categoriesEl.replaceChildren(...buttons);
}

function releaseVideo(mediaEl) {
  if (!mediaEl) return;
  try {
    mediaEl.pause();
  } catch {
    // Ignore pause errors on detached elements.
  }
  if (mediaEl.hasAttribute("src")) {
    mediaEl.removeAttribute("src");
    mediaEl.load();
  }
}

function pauseAllCropPreviews(release = false) {
  if (!cropListEl) return;
  for (const pv of cropListEl.querySelectorAll("video")) {
    if (release) {
      releaseVideo(pv);
    } else if (!pv.paused) {
      pv.pause();
    }
  }
}

function renderList() {
  const search = searchEl.value.trim().toLowerCase();
  const status = statusEl.value;
  filtered = data.samples.filter(
    (s) =>
      (category === "all" || s.behavior === category) &&
      (status === "all" || decision(s.id) === status) &&
      (!search ||
        `${s.id} ${s.mouse_ids.join(" ")} ${s.behavior} ${label(s.behavior)}`
          .toLowerCase()
          .includes(search)),
  );
  listCountEl.textContent = `${filtered.length} 段`;
  clipButtonById.clear();
  activeClipButton = null;
  const items = [];
  for (const s of filtered) {
    const isSelected = selected?.id === s.id;
    const button = element(
      "button",
      `clip-item${isSelected ? " selected" : ""}`,
    );
    button.type = "button";
    button.dataset.sampleId = s.id;
    button.setAttribute("aria-pressed", String(isSelected));
    const currentDecision = decision(s.id);
    const row = element("div", "clip-line");
    row.append(
      element("strong", "", label(s.behavior)),
      element(
        "span",
        `status-dot ${currentDecision}`,
        statusNames[currentDecision],
      ),
    );
    button.append(
      row,
      element(
        "div",
        "clip-time",
        `${time(s.source.start_time)} – ${time(s.source.end_time)}`,
      ),
      element(
        "div",
        "clip-ids",
        `目标 ID ${s.mouse_ids.join(" · ") || "未指定"}`,
      ),
    );
    button.onclick = () => select(s);
    clipButtonById.set(s.id, button);
    if (isSelected) activeClipButton = button;
    items.push(button);
  }
  clipListEl.replaceChildren(...items);
  emptyEl.hidden = filtered.length !== 0;
  detailEl.hidden = filtered.length === 0;
  if (!filtered.some((s) => s.id === selected?.id)) {
    if (filtered.length) {
      select(filtered[0]);
    } else {
      stopPump();
      clearIdleNotice();
      releaseVideo(video);
      pauseAllCropPreviews(true);
      controller?.abort();
      controller = null;
      overlay = null;
      selected = null;
      ctx.clearRect(0, 0, canvas.width, canvas.height);
    }
  }
  updateNavigation();
}

function updateClipStatusInPlace(sampleId, nextDecision) {
  const button = clipButtonById.get(sampleId);
  if (!button) return;
  const dot = button.querySelector(".status-dot");
  if (!dot) return;
  dot.className = `status-dot ${nextDecision}`;
  dot.textContent = statusNames[nextDecision] || nextDecision;
}

function updateNavigation() {
  const i = filtered.findIndex((s) => s.id === selected?.id);
  previousEl.disabled = i <= 0 || saving;
  nextEl.disabled = i < 0 || i === filtered.length - 1 || saving;
  positionEl.textContent = `${i + 1} / ${filtered.length}`;
  const nextActive = selected ? clipButtonById.get(selected.id) || null : null;
  if (activeClipButton && activeClipButton !== nextActive) {
    activeClipButton.classList.remove("selected");
    activeClipButton.setAttribute("aria-pressed", "false");
  }
  if (nextActive) {
    nextActive.classList.add("selected");
    nextActive.setAttribute("aria-pressed", "true");
  }
  activeClipButton = nextActive;
}

function rebuildSelectedMouseIdIndex() {
  selectedMouseIdIndex = new Map();
  selectedMouseIds.forEach((id, idx) => {
    selectedMouseIdIndex.set(id, idx);
  });
}

function activeMouseIds() {
  return selectedMouseIds;
}

function setSelectedMouseIds(nextIds, markDirty = true) {
  const unique = [
    ...new Set(
      nextIds
        .map((x) => Number(x))
        .filter((x) => Number.isInteger(x) && x >= 0),
    ),
  ];
  unique.sort((a, b) => a - b);
  selectedMouseIds = unique;
  rebuildSelectedMouseIdIndex();
  renderSelectedChips();
  renderAllClipIdChips();
  updateCropSummary();
  forceDraw();
  if (markDirty && selected) draftChanged();
}

function toggleMouseId(tid) {
  const id = Number(tid);
  if (!Number.isInteger(id) || id < 0) return;
  if (selectedMouseIds.includes(id)) {
    setSelectedMouseIds(selectedMouseIds.filter((x) => x !== id));
  } else {
    setSelectedMouseIds([...selectedMouseIds, id]);
  }
}

function renderSelectedChips() {
  const nodes = [];
  if (!selectedMouseIds.length) {
    nodes.push(
      element(
        "span",
        "sub-label",
        "尚未选择任何目标 ID（可点击下方 ID 按钮或开启画面点选）。",
      ),
    );
  }
  selectedMouseIds.forEach((id, i) => {
    const chip = element("button", "id-chip removable");
    chip.type = "button";
    chip.dataset.trackId = id;
    chip.title = "点击移除该目标 ID";
    const dot = element("i");
    dot.style.background = colors[i % colors.length];
    const rm = element("span", "id-chip-remove", "×");
    chip.append(dot, document.createTextNode(`ID ${id}`), rm);
    chip.onclick = () => toggleMouseId(id);
    nodes.push(chip);
  });
  targetIdsEl.replaceChildren(...nodes);
  if (selected) {
    stageTitleEl.textContent = `${label(selected.behavior)} · 目标 ID ${selectedMouseIds.join(" / ") || "未指定"}`;
  }
}

function renderAllClipIdChips() {
  if (!clipTrackCounts.size) {
    allClipIdsEl.replaceChildren(
      element("span", "sub-label", "逐帧 ID 载入后显示全部小鼠 ID…"),
    );
    return;
  }
  const ids = [...clipTrackCounts.keys()].sort((a, b) => a - b);
  const nodes = ids.map((tid) => {
    const cnt = clipTrackCounts.get(tid) || 0;
    const isSel = selectedMouseIds.includes(tid);
    const btn = element("button", `id-picker-chip${isSel ? " active" : ""}`);
    btn.type = "button";
    btn.textContent = `ID ${tid} (${cnt}帧)`;
    btn.setAttribute("aria-pressed", String(isSel));
    btn.onclick = () => toggleMouseId(tid);
    return btn;
  });
  allClipIdsEl.replaceChildren(...nodes);
}

function syncPlayButton() {
  if (!stagePlayToggleEl) return;
  const paused = video.paused;
  stagePlayToggleEl.textContent = paused ? "▶ 播放" : "⏸ 暂停";
  stagePlayToggleEl.setAttribute("aria-pressed", String(!paused));
}

function setPreviewLooping(active) {
  previewLooping = active;
  stagePreviewCropEl.classList.toggle("active", active);
  stagePreviewCropEl.textContent = active ? "停止预览" : "预览选区";
}

function updateStagePlayhead(frameIdx) {
  if (!selected) return;
  const maxF = Math.max(0, selected.clip.frame_count - 1);
  const denom = Math.max(1, maxF);
  const f = Math.max(0, Math.min(Math.round(frameIdx), maxF));
  if (f !== lastPlayheadFrame) {
    lastPlayheadFrame = f;
    stagePlayheadEl.style.left = `${(f / denom) * 100}%`;
  }
  const curSec = f / selected.clip.fps;
  const totalSec = selected.clip.frame_count / selected.clip.fps;
  const text = `${time(curSec)} / ${time(totalSec)} · 帧 ${f}/${maxF}`;
  if (text !== lastStageTimeText) {
    lastStageTimeText = text;
    stageTimeEl.textContent = text;
  }
}

function seekToFrame(frameIdx) {
  if (!selected) return 0;
  const maxF = Math.max(0, selected.clip.frame_count - 1);
  const f = Math.max(0, Math.min(Math.round(frameIdx), maxF));
  video.currentTime = (f + 0.001) / selected.clip.fps;
  updateStagePlayhead(f);
  return f;
}

function frameFromClientX(clientX) {
  if (!selected) return 0;
  const maxF = Math.max(0, selected.clip.frame_count - 1);
  const rect = stageTimelineEl.getBoundingClientRect();
  const ratio = Math.max(
    0,
    Math.min(1, (clientX - rect.left) / Math.max(rect.width, 1)),
  );
  return Math.round(ratio * maxF);
}

function showDragTip(text, frameIdx) {
  if (!selected) return;
  const maxF = Math.max(0, selected.clip.frame_count - 1);
  const denom = Math.max(1, maxF);
  const pct = Math.max(8, Math.min(92, (frameIdx / denom) * 100));
  stageDragTipEl.textContent = text;
  stageDragTipEl.style.left = `${pct}%`;
  stageDragTipEl.hidden = false;
}

function hideDragTip() {
  stageDragTipEl.hidden = true;
}

function updateCropSummary(currentFrame = null) {
  if (!selected) return;
  const total = selected.clip.frame_count;
  const maxF = Math.max(0, total - 1);
  cropStart = Math.max(0, Math.min(cropStart, maxF));
  cropEnd = Math.max(0, Math.min(cropEnd, maxF));

  const validRange = cropEnd > cropStart;
  const span = validRange ? cropEnd - cropStart + 1 : 0;
  const sec = (span / selected.clip.fps).toFixed(2);

  const denom = Math.max(1, maxF);
  const leftPct = (cropStart / denom) * 100;
  const rightPct = (cropEnd / denom) * 100;
  stageMaskLeftEl.style.width = `${leftPct}%`;
  stageMaskRightEl.style.left = `${rightPct}%`;
  stageMaskRightEl.style.width = `${Math.max(0, 100 - rightPct)}%`;
  stageCropFillEl.style.left = `${leftPct}%`;
  stageCropFillEl.style.width = `${Math.max(0.5, rightPct - leftPct)}%`;
  stageCropFillEl.classList.toggle(
    "full-range",
    cropStart === 0 && cropEnd === maxF,
  );
  stageHandleStartEl.style.left = `${leftPct}%`;
  stageHandleStartEl.setAttribute("aria-valuemax", String(maxF));
  stageHandleStartEl.setAttribute("aria-valuenow", String(cropStart));
  stageHandleEndEl.style.left = `${rightPct}%`;
  stageHandleEndEl.setAttribute("aria-valuemax", String(maxF));
  stageHandleEndEl.setAttribute("aria-valuenow", String(cropEnd));
  stageCropBadgeEl.textContent = `选区：帧 ${cropStart}–${cropEnd} (${sec}s)`;

  if (currentFrame !== null) {
    updateStagePlayhead(currentFrame);
  }
  const disabled =
    exportingCrop || !validRange || selectedMouseIds.length === 0;
  stageQuickCropEl.disabled = disabled;
  stageQuickCropEl.title =
    selectedMouseIds.length === 0
      ? "请先在下方选择至少 1 个目标小鼠 ID"
      : !validRange
        ? "终点帧必须大于起点帧"
        : "直接按当前底部选区裁剪并导出四文件";
}

function renderCropList() {
  if (!selected || !data) return;
  pauseAllCropPreviews(true);
  const items = (data.crops || []).filter((c) => c.sample_id === selected.id);
  croppedExportsEl.hidden = items.length === 0;
  cropCountEl.textContent = String(items.length);
  cropDirHintEl.textContent = data.crops_dir
    ? `导出目录：${data.crops_dir}`
    : "";
  const cards = items.map((c) => {
    const card = element("div", "crop-card");
    const top = element("div", "crop-card-top");
    top.append(
      element(
        "strong",
        "",
        `${label(c.behavior)} · 帧 ${c.start_frame}–${c.end_frame} (${c.frame_count} 帧 / ${c.duration_s}s)`,
      ),
    );
    const actions = element("div", "crop-card-actions");
    const zipLink = element("a", "", "下载四文件 ZIP");
    zipLink.href = `/api/crops/${encodeURIComponent(c.crop_id)}/bundle.zip`;
    zipLink.download = `${c.crop_id}.zip`;
    const delBtn = element("button", "", "删除");
    delBtn.type = "button";
    delBtn.onclick = async () => {
      if (delBtn.disabled) return;
      delBtn.disabled = true;
      try {
        await request(`/api/crops/${encodeURIComponent(c.crop_id)}`, {
          method: "DELETE",
        });
        data.crops = (data.crops || []).filter((x) => x.crop_id !== c.crop_id);
        renderCropList();
        stageCropStatusEl.textContent = `已删除裁剪 ${c.crop_id}`;
      } catch (e) {
        delBtn.disabled = false;
        error(String(e));
      }
    };
    actions.append(zipLink, delBtn);
    top.append(actions);
    card.append(
      top,
      element(
        "div",
        "crop-card-meta",
        `目标 ID: ${c.mouse_ids.join(" · ")} | 目录: ${c.output_dir}`,
      ),
    );
    if (c.note) {
      card.append(element("div", "crop-card-meta", `备注: ${c.note}`));
    }
    const preview = document.createElement("details");
    const sum = document.createElement("summary");
    sum.textContent = "预览裁剪视频";
    preview.append(sum);
    preview.ontoggle = () => {
      const existing = preview.querySelector("video");
      if (preview.open) {
        if (!existing) {
          const pv = document.createElement("video");
          pv.controls = true;
          pv.loop = true;
          pv.playsInline = true;
          pv.preload = "metadata";
          pv.src = `/api/crops/${encodeURIComponent(c.crop_id)}/clip.mp4`;
          preview.append(pv);
        }
      } else if (existing) {
        releaseVideo(existing);
        existing.remove();
      }
    };
    card.append(preview);
    return card;
  });
  cropListEl.replaceChildren(...cards);
}

function select(sample) {
  if (saving) return;
  stopPump();
  clearIdleNotice();
  video.pause();
  pauseAllCropPreviews(true);
  controller?.abort();
  controller = new AbortController();
  clearTimeout(quickCropTimer);
  quickCropTimer = null;
  stageQuickCropEl.textContent = "✂ 裁剪选中区";

  selected = sample;
  overlay = null;
  lastFrame = -1;
  lastPlayheadFrame = -1;
  lastStageTimeText = "";
  lastFrameClockText = "";
  lastMissing = "";
  clipTrackCounts = new Map();
  cancelActiveDrag();
  setPreviewLooping(false);
  syncPlayButton();
  delete missingTargetsEl.dataset.ready;
  error("");
  ctx.clearRect(0, 0, canvas.width, canvas.height);

  const draft = drafts.get(sample.id);
  const saved = data.reviews[sample.id];
  const initIds =
    draft?.selected_mouse_ids ?? saved?.selected_mouse_ids ?? sample.mouse_ids;
  selectedMouseIds = [
    ...new Set(
      (initIds || [])
        .map((x) => Number(x))
        .filter((x) => Number.isInteger(x) && x >= 0),
    ),
  ].sort((a, b) => a - b);
  rebuildSelectedMouseIdIndex();
  cropStart = draft?.crop_start_frame ?? saved?.crop_start_frame ?? 0;
  cropEnd =
    draft?.crop_end_frame ??
    saved?.crop_end_frame ??
    Math.max(0, sample.clip.frame_count - 1);

  const number = data.samples.indexOf(sample) + 1;
  $("sample-number").textContent =
    `CANDIDATE ${String(number).padStart(3, "0")} / ${data.samples.length}`;
  $("behavior-title").replaceChildren(
    document.createTextNode(label(sample.behavior)),
    element("small", "", sample.behavior),
  );
  currentStatusEl.textContent = statusNames[decision(sample.id)];
  const base = `/api/clips/${encodeURIComponent(sample.id)}/`;
  video.src = base + "clip.mp4";
  video.playbackRate = Number(speedEl.value);
  video.loop = loopEl.checked;
  canvas.width = sample.clip.width;
  canvas.height = sample.clip.height;
  renderSelectedChips();
  renderAllClipIdChips();
  updateCropSummary(0);
  renderCropList();
  stageCropStatusEl.textContent = "";

  missingTargetsEl.textContent = "轨迹载入后显示当前帧目标是否存在。";
  $("source-time").textContent =
    `${time(sample.source.start_time)} – ${time(sample.source.end_time)}`;
  $("duration").textContent =
    `${(sample.clip.frame_count / sample.clip.fps).toFixed(2)} 秒 · ${sample.clip.frame_count} 帧 · ${sample.clip.fps} fps`;
  $("confidence").textContent =
    { high: "高（模型自报）", medium: "中（模型自报）", low: "低（模型自报）" }[
      sample.model_confidence
    ] || sample.model_confidence;
  $("evidence-text").textContent = sample.evidence || "归档未提供文字依据。";
  $("refine-text").textContent = sample.refine_notes
    ? `裁剪说明：${sample.refine_notes}`
    : "";
  const range = sample.event_frames;
  $("event-time").textContent = range
    ? `原视频模型事件帧区间 [${range.start}, ${range.end})；当前裁剪帧区间 [${sample.source.start_frame}, ${sample.source.end_frame + 1})。`
    : "";
  const sourceLinks = [
    "clip.mp4",
    "annotation.json",
    "metadata.json",
    "tracks.json",
  ].map((name) => {
    const link = element("a", "", name);
    link.href = base + name;
    link.download = `${sample.id}-${name}`;
    return link;
  });
  $("source-files").replaceChildren(...sourceLinks);
  $("sample-id").textContent =
    `片段 ${sample.id} · ${sample.model} · ${sample.source.video_filename}`;
  const behVal =
    draft?.corrected_behavior || saved?.corrected_behavior || sample.behavior;
  correctedBehaviorEl.value = behVal;
  noteEl.value = draft?.note ?? saved?.note ?? "";
  saveStatusEl.textContent = draft
    ? "有未保存修改"
    : saved
      ? `已保存 · ${new Date(saved.saved_at).toLocaleString("zh-CN")}`
      : "尚未审核";
  overlayStatusEl.textContent = "正在读取逐帧 ID…";
  updateNavigation();
  request(base + "overlay", { signal: controller.signal })
    .then((result) => {
      if (selected?.id !== sample.id) return;
      overlay = result;
      clipTrackCounts = new Map();
      for (const fr of overlay.frames || []) {
        for (const det of fr) {
          clipTrackCounts.set(
            det.track_id,
            (clipTrackCounts.get(det.track_id) || 0) + 1,
          );
        }
      }
      renderAllClipIdChips();
      overlayStatusEl.textContent = "原始视觉 ID 已载入 · 逐帧同步";
      lastFrame = -1;
      draw(video.currentTime);
    })
    .catch((e) => {
      if (e.name === "AbortError" || selected?.id !== sample.id) return;
      overlayStatusEl.textContent = "ID 叠层读取失败";
      missingTargetsEl.textContent = "无法核对当前目标，请稍后重新选择片段。";
      error(String(e));
    });
}

function draw(seconds) {
  if (!selected) return;
  const safeSeconds = Number.isFinite(seconds) && seconds > 0 ? seconds : 0;
  const frame = Math.min(
    selected.clip.frame_count - 1,
    Math.max(0, Math.floor(safeSeconds * selected.clip.fps + 1e-3)),
  );
  if (
    previewLooping &&
    !dragState &&
    !video.paused &&
    cropEnd > cropStart &&
    (frame > cropEnd || frame < cropStart)
  ) {
    video.currentTime = (cropStart + 0.001) / selected.clip.fps;
    return;
  }
  if (frame === lastFrame) return;
  lastFrame = frame;
  updateStagePlayhead(frame);
  const clockText = `片段 ${time(safeSeconds)} · 帧 ${frame} / ${selected.clip.frame_count - 1} · 原视频 ${time(selected.source.start_time + frame / selected.clip.fps)}`;
  if (clockText !== lastFrameClockText) {
    lastFrameClockText = clockText;
    frameClockEl.textContent = clockText;
  }
  ctx.clearRect(0, 0, canvas.width, canvas.height);
  if (!overlay) return;
  const detections = overlay.frames[frame] || [];
  const present = new Set(detections.map((d) => d.track_id));
  const ids = activeMouseIds();
  const missing = ids.filter((id) => !present.has(id));
  const missingKey = `${ids.join(",")}|${missing.join(",")}`;
  if (missingKey !== lastMissing || !missingTargetsEl.dataset.ready) {
    lastMissing = missingKey;
    missingTargetsEl.dataset.ready = "true";
    missingTargetsEl.textContent = !ids.length
      ? "尚未选择目标 ID。"
      : missing.length
        ? `当前帧未找到：ID ${missing.join("、")}。可能存在轨迹断裂或遮挡；可自行增删 ID。`
        : "已选目标 ID 在当前帧都有原始观测。";
    const missingSet = new Set(missing);
    targetIdsEl.querySelectorAll(".id-chip").forEach((chip) => {
      const absent = missingSet.has(Number(chip.dataset.trackId));
      chip.classList.toggle("absent", absent);
      chip.title = absent
        ? "当前帧没有对应轨迹框（点击移除）"
        : "当前帧有对应轨迹框（点击移除）";
    });
  }
  if (!showOverlayEl.checked) return;
  const scale = canvas.width / 1920;
  // Draw other observations first so the selected candidate outlines stay visible.
  const compareTargetOrder = (a, b) =>
    Number(selectedMouseIdIndex.has(a.track_id)) -
    Number(selectedMouseIdIndex.has(b.track_id));
  const sorted =
    typeof detections.toSorted === "function"
      ? detections.toSorted(compareTargetOrder)
      : [...detections].sort(compareTargetOrder);
  const showOthers = showOthersEl.checked;
  for (const d of sorted) {
    const index = selectedMouseIdIndex.get(d.track_id);
    const target = index !== undefined;
    if (!target && !showOthers) continue;
    const [x1, y1, x2, y2] = d.box;
    const color = target ? colors[index % colors.length] : "#d0d9d5";
    if (target) {
      ctx.fillStyle = color + "20";
      ctx.fillRect(x1, y1, x2 - x1, y2 - y1);
      ctx.strokeStyle = "#10201b";
      ctx.lineWidth = Math.max(7, 9 * scale);
      ctx.strokeRect(x1, y1, x2 - x1, y2 - y1);
    }
    ctx.strokeStyle = color;
    ctx.lineWidth = target ? Math.max(4, 5 * scale) : Math.max(1, scale);
    ctx.strokeRect(x1, y1, x2 - x1, y2 - y1);
    const text = `${target ? "目标 " : ""}ID ${d.track_id ?? "?"}`;
    ctx.font = `${target ? "bold " : ""}${Math.max(18, (target ? 28 : 21) * scale)}px "Microsoft YaHei", sans-serif`;
    const height = Math.max(27, 37 * scale);
    const width = ctx.measureText(text).width + 14 * scale;
    const x = Math.max(0, Math.min(x1, canvas.width - width));
    const y = Math.max(height, y1 - 5 * scale);
    ctx.fillStyle = target ? color : "#16271dd0";
    ctx.fillRect(x, y - height, width, height);
    ctx.fillStyle = target ? "#10201b" : color;
    ctx.fillText(text, x + 7 * scale, y - 8 * scale);
  }
}

function forceDraw() {
  lastFrame = -1;
  draw(video.currentTime);
}

function shouldRunPump() {
  return Boolean(selected && !document.hidden && !video.paused && !video.ended);
}

function stopPump() {
  pumpActive = false;
  if (
    vfcHandle !== null &&
    typeof video.cancelVideoFrameCallback === "function"
  ) {
    video.cancelVideoFrameCallback(vfcHandle);
  }
  vfcHandle = null;
  if (rafHandle !== null) {
    cancelAnimationFrame(rafHandle);
  }
  rafHandle = null;
}

function schedulePumpFrame() {
  if (!pumpActive || !shouldRunPump()) {
    stopPump();
    return;
  }
  if (vfcHandle !== null || rafHandle !== null) {
    return;
  }
  if (typeof video.requestVideoFrameCallback === "function") {
    vfcHandle = video.requestVideoFrameCallback((_now, metadata) => {
      vfcHandle = null;
      if (!pumpActive || !shouldRunPump()) {
        stopPump();
        return;
      }
      draw(metadata.mediaTime);
      schedulePumpFrame();
    });
  } else {
    rafHandle = requestAnimationFrame(() => {
      rafHandle = null;
      if (!pumpActive || !shouldRunPump()) {
        stopPump();
        return;
      }
      if (video.readyState >= 2) {
        draw(video.currentTime);
      }
      schedulePumpFrame();
    });
  }
}

function startPump() {
  if (!shouldRunPump()) {
    stopPump();
    return;
  }
  if (pumpActive && (vfcHandle !== null || rafHandle !== null)) {
    return;
  }
  pumpActive = true;
  schedulePumpFrame();
}

function clearIdleTimer() {
  if (idleTimer !== null) {
    clearTimeout(idleTimer);
    idleTimer = null;
  }
}

function hasActivePlayback() {
  if (!video.paused && !video.ended) return true;
  if (!cropListEl) return false;
  for (const pv of cropListEl.querySelectorAll("video")) {
    if (!pv.paused && !pv.ended) return true;
  }
  return false;
}

function suspendPlayback(noticeText) {
  stopPump();
  clearIdleTimer();
  cancelActiveDrag();
  if (!video.paused) video.pause();
  pauseAllCropPreviews(false);
  syncPlayButton();
  if (noticeText) showIdleNotice(noticeText);
}

function resetIdleTimer(force = false) {
  if (document.hidden) {
    clearIdleTimer();
    return;
  }
  const now = Date.now();
  if (
    !force &&
    idleTimer !== null &&
    now - lastActivityResetAt < ACTIVITY_THROTTLE_MS
  ) {
    return;
  }
  lastActivityResetAt = now;
  clearIdleTimer();
  idleTimer = setTimeout(() => {
    idleTimer = null;
    if (hasActivePlayback()) {
      suspendPlayback(
        "长时间无操作，已自动暂停播放以节省资源（未保存草稿已保留；点击播放或按空格继续）",
      );
    }
  }, IDLE_PAUSE_MS);
}

function ensureVideoSourceReady() {
  if (!selected) return;
  const expectedSrc = `/api/clips/${encodeURIComponent(selected.id)}/clip.mp4`;
  if (video.error || !video.getAttribute("src")) {
    const resumeTime = Number.isFinite(video.currentTime)
      ? video.currentTime
      : 0;
    video.src = expectedSrc;
    video.playbackRate = Number(speedEl.value);
    video.loop = loopEl.checked;
    video.load();
    if (resumeTime > 0) {
      const targetSampleId = selected.id;
      video.addEventListener(
        "loadedmetadata",
        () => {
          if (selected?.id !== targetSampleId) return;
          const maxT = selected.clip.frame_count / selected.clip.fps;
          video.currentTime = Math.min(resumeTime, maxT);
        },
        { once: true },
      );
    }
  }
}

video.addEventListener("seeked", forceDraw);
video.addEventListener("play", () => {
  clearIdleNotice();
  syncPlayButton();
  resetIdleTimer(true);
  startPump();
});
video.addEventListener("playing", () => {
  clearIdleNotice();
  syncPlayButton();
  resetIdleTimer(true);
  startPump();
});
video.addEventListener("pause", () => {
  stopPump();
  syncPlayButton();
});
video.addEventListener("ended", () => {
  stopPump();
  syncPlayButton();
});
video.addEventListener("emptied", stopPump);
video.addEventListener("loadedmetadata", syncPlayButton);
video.addEventListener("loadeddata", () => {
  video.playbackRate = Number(speedEl.value);
  syncPlayButton();
  forceDraw();
  if (!video.paused && !document.hidden) startPump();
});
video.addEventListener("error", () => {
  stopPump();
  syncPlayButton();
  if (!selected || !video.getAttribute("src")) return;
  error("视频无法播放或本地连接已断开，请点击播放重试或检查本地服务。");
});

document.addEventListener("visibilitychange", () => {
  if (document.hidden) {
    const wasPlaying = hasActivePlayback();
    suspendPlayback(
      wasPlaying
        ? "页面切至后台，已自动暂停播放以节省资源（未保存草稿已保留）"
        : "",
    );
  } else {
    resetIdleTimer(true);
    syncPlayButton();
    if (selected) {
      forceDraw();
      if (!video.paused && !video.ended) startPump();
    }
  }
});

window.addEventListener("blur", () => {
  cancelActiveDrag();
});

window.addEventListener("pagehide", (event) => {
  stopPump();
  clearIdleTimer();
  clearTimeout(quickCropTimer);
  quickCropTimer = null;
  cancelActiveDrag();
  controller?.abort();
  controller = null;
  if (!event.persisted) {
    releaseVideo(video);
  } else if (!video.paused) {
    video.pause();
  }
  pauseAllCropPreviews(true);
});

window.addEventListener("pageshow", (event) => {
  if (!event.persisted) return;
  resetIdleTimer(true);
  syncPlayButton();
  if (selected) {
    ensureVideoSourceReady();
    forceDraw();
  }
});

for (const eventName of [
  "pointerdown",
  "keydown",
  "wheel",
  "touchstart",
  "input",
  "change",
]) {
  document.addEventListener(eventName, () => resetIdleTimer(false), {
    passive: true,
    capture: true,
  });
}

function togglePlayPause() {
  if (!selected) return;
  clearIdleNotice();
  if (video.paused) {
    ensureVideoSourceReady();
    if (previewLooping && cropEnd > cropStart) {
      const f = currentVideoFrame();
      if (f < cropStart || f >= cropEnd) seekToFrame(cropStart);
    }
    video.play().catch((e) => error(String(e)));
  } else {
    video.pause();
  }
}

video.onclick = () => {
  if (pickOnVideoEl.checked) return;
  togglePlayPause();
};
stagePlayToggleEl.onclick = togglePlayPause;
speedEl.onchange = () => {
  video.playbackRate = Number(speedEl.value);
};
loopEl.onchange = () => {
  video.loop = loopEl.checked;
};
showOthersEl.onchange = forceDraw;
showOverlayEl.onchange = forceDraw;
pickOnVideoEl.onchange = () => {
  canvas.classList.toggle("picking", pickOnVideoEl.checked);
};
canvas.onclick = (event) => {
  if (!pickOnVideoEl.checked || !selected || !overlay) return;
  const frame = Math.min(
    selected.clip.frame_count - 1,
    Math.max(0, Math.floor(video.currentTime * selected.clip.fps + 1e-3)),
  );
  const detections = overlay.frames[frame] || [];
  const rect = canvas.getBoundingClientRect();
  const cx = (event.clientX - rect.left) * (canvas.width / rect.width);
  const cy = (event.clientY - rect.top) * (canvas.height / rect.height);
  const hits = detections
    .filter((d) => {
      const [x1, y1, x2, y2] = d.box;
      return cx >= x1 && cx <= x2 && cy >= y1 && cy <= y2;
    })
    .map((d) => ({
      track_id: d.track_id,
      area: Math.max(1, (d.box[2] - d.box[0]) * (d.box[3] - d.box[1])),
    }))
    .sort((a, b) => a.area - b.area);
  if (hits.length) toggleMouseId(hits[0].track_id);
};
$("pick-current-frame-ids").onclick = () => {
  if (!selected || !overlay) return;
  const frame = Math.min(
    selected.clip.frame_count - 1,
    Math.max(0, Math.floor(video.currentTime * selected.clip.fps + 1e-3)),
  );
  const frameIds = (overlay.frames[frame] || []).map((d) => d.track_id);
  setSelectedMouseIds([...selectedMouseIds, ...frameIds]);
};
$("reset-target-ids").onclick = () => {
  if (!selected) return;
  setSelectedMouseIds(selected.mouse_ids);
};
$("clear-target-ids").onclick = () => {
  setSelectedMouseIds([]);
};
$("add-manual-id").onclick = () => {
  const val = Number($("manual-id-input").value);
  if (!Number.isInteger(val) || val < 0) {
    error("请输入非负整数目标 ID。");
    return;
  }
  error("");
  $("manual-id-input").value = "";
  setSelectedMouseIds([...selectedMouseIds, val]);
};

function currentVideoFrame() {
  if (!selected) return 0;
  return Math.min(
    selected.clip.frame_count - 1,
    Math.max(0, Math.floor(video.currentTime * selected.clip.fps + 1e-3)),
  );
}

function applyCropStart(frameIdx) {
  if (!selected) return;
  const maxF = Math.max(0, selected.clip.frame_count - 1);
  cropStart = Math.max(0, Math.min(Math.floor(frameIdx), maxF));
  if (cropStart >= cropEnd && maxF > 0) cropEnd = maxF;
  updateCropSummary(currentVideoFrame());
  draftChanged();
}

function applyCropEnd(frameIdx) {
  if (!selected) return;
  const maxF = Math.max(0, selected.clip.frame_count - 1);
  cropEnd = Math.max(0, Math.min(Math.floor(frameIdx), maxF));
  if (cropEnd <= cropStart && cropStart > 0) cropStart = 0;
  updateCropSummary(currentVideoFrame());
  draftChanged();
}

function resetCropRange() {
  if (!selected) return;
  cropStart = 0;
  cropEnd = Math.max(0, selected.clip.frame_count - 1);
  updateCropSummary(currentVideoFrame());
  draftChanged();
}

function togglePreviewCrop() {
  if (!selected) return;
  setPreviewLooping(!previewLooping);
  if (previewLooping) {
    clearIdleNotice();
    ensureVideoSourceReady();
    seekToFrame(cropStart);
    video.play().catch((e) => error(String(e)));
  }
}

async function exportCurrentCrop() {
  if (!selected || exportingCrop) return;
  if (!selectedMouseIds.length) {
    error("请至少选择一个目标小鼠 ID 再裁剪。");
    return;
  }
  if (cropEnd <= cropStart) {
    error("终点帧必须严格大于起点帧。");
    return;
  }
  exportingCrop = true;
  stageQuickCropEl.disabled = true;
  stageCropStatusEl.textContent = "正在调用 ffmpeg 裁剪并导出四文件…";
  error("");
  try {
    const created = await request(
      `/api/clips/${encodeURIComponent(selected.id)}/crop`,
      {
        method: "POST",
        timeoutMs: CROP_REQUEST_TIMEOUT_MS,
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          start_frame: cropStart,
          end_frame: cropEnd,
          mouse_ids: selectedMouseIds,
          behavior: correctedBehaviorEl.value,
          note: noteEl.value.trim(),
        }),
      },
    );
    data.crops = [...(data.crops || []), created];
    renderCropList();
    stageCropStatusEl.textContent = `导出成功：${created.crop_id} (${created.frame_count} 帧)`;
    clearTimeout(quickCropTimer);
    stageQuickCropEl.textContent = "✓ 已导出";
    quickCropTimer = setTimeout(() => {
      quickCropTimer = null;
      stageQuickCropEl.textContent = "✂ 裁剪选中区";
    }, 1800);
  } catch (e) {
    stageCropStatusEl.textContent = "裁剪失败";
    error(String(e));
  } finally {
    exportingCrop = false;
    updateCropSummary(currentVideoFrame());
  }
}

$("stage-reset-crop").onclick = resetCropRange;
stagePreviewCropEl.onclick = togglePreviewCrop;
stageQuickCropEl.onclick = () => exportCurrentCrop();

function cancelActiveDrag() {
  if (!dragState) return;
  const pid = dragState.pointerId;
  stageHandleStartEl.classList.remove("dragging");
  stageHandleEndEl.classList.remove("dragging");
  hideDragTip();
  if (pid !== undefined && stageTimelineEl.hasPointerCapture?.(pid)) {
    try {
      stageTimelineEl.releasePointerCapture(pid);
    } catch {
      // Ignore if capture was already released.
    }
  }
  dragState = null;
}

stageTimelineEl.addEventListener("pointerdown", (event) => {
  if (event.button !== 0 || !selected || selected.clip.frame_count < 2) return;
  event.preventDefault();
  stageTimelineEl.setPointerCapture(event.pointerId);
  if (!video.paused) video.pause();
  const maxF = Math.max(0, selected.clip.frame_count - 1);
  const fps = selected.clip.fps;
  const f = frameFromClientX(event.clientX);

  if (event.target.closest("#stage-handle-start")) {
    stageHandleStartEl.classList.add("dragging");
    dragState = { mode: "start", pointerId: event.pointerId, changed: true };
    cropStart = Math.max(0, Math.min(f, cropEnd - 1));
    updateCropSummary(cropStart);
    seekToFrame(cropStart);
    showDragTip(`起点：帧 ${cropStart} (${time(cropStart / fps)})`, cropStart);
    return;
  }
  if (event.target.closest("#stage-handle-end")) {
    stageHandleEndEl.classList.add("dragging");
    dragState = { mode: "end", pointerId: event.pointerId, changed: true };
    cropEnd = Math.min(maxF, Math.max(f, cropStart + 1));
    updateCropSummary(cropEnd);
    seekToFrame(cropEnd);
    showDragTip(`终点：帧 ${cropEnd} (${time(cropEnd / fps)})`, cropEnd);
    return;
  }
  if (event.target.closest("#stage-playhead")) {
    dragState = {
      mode: "playhead",
      pointerId: event.pointerId,
      changed: false,
    };
    seekToFrame(f);
    showDragTip(`帧 ${f} (${time(f / fps)})`, f);
    return;
  }
  if (
    event.target.closest("#stage-crop-fill") &&
    !(cropStart === 0 && cropEnd === maxF) &&
    !event.shiftKey
  ) {
    dragState = {
      mode: "move-pending",
      pointerId: event.pointerId,
      startX: event.clientX,
      anchorFrame: f,
      origStart: cropStart,
      origEnd: cropEnd,
      changed: false,
    };
    return;
  }
  dragState = {
    mode: "brush-pending",
    pointerId: event.pointerId,
    startX: event.clientX,
    anchorFrame: f,
    changed: false,
  };
});

stageTimelineEl.addEventListener("pointermove", (event) => {
  if (!dragState || event.pointerId !== dragState.pointerId || !selected) {
    return;
  }
  const maxF = Math.max(0, selected.clip.frame_count - 1);
  const fps = selected.clip.fps;
  const f = frameFromClientX(event.clientX);

  if (dragState.mode === "start") {
    cropStart = Math.max(0, Math.min(f, cropEnd - 1));
    dragState.changed = true;
    updateCropSummary(cropStart);
    seekToFrame(cropStart);
    showDragTip(`起点：帧 ${cropStart} (${time(cropStart / fps)})`, cropStart);
    return;
  }
  if (dragState.mode === "end") {
    cropEnd = Math.min(maxF, Math.max(f, cropStart + 1));
    dragState.changed = true;
    updateCropSummary(cropEnd);
    seekToFrame(cropEnd);
    showDragTip(`终点：帧 ${cropEnd} (${time(cropEnd / fps)})`, cropEnd);
    return;
  }
  if (dragState.mode === "playhead") {
    seekToFrame(f);
    showDragTip(`帧 ${f} (${time(f / fps)})`, f);
    return;
  }
  if (dragState.mode === "move-pending") {
    if (Math.abs(event.clientX - dragState.startX) <= 4) return;
    dragState.mode = "move";
  }
  if (dragState.mode === "move") {
    const span = dragState.origEnd - dragState.origStart;
    const nextStart = Math.max(
      0,
      Math.min(dragState.origStart + (f - dragState.anchorFrame), maxF - span),
    );
    cropStart = nextStart;
    cropEnd = nextStart + span;
    dragState.changed = true;
    updateCropSummary(cropStart);
    seekToFrame(cropStart);
    showDragTip(
      `平移：帧 ${cropStart}–${cropEnd} (${((span + 1) / fps).toFixed(2)}s)`,
      Math.round((cropStart + cropEnd) / 2),
    );
    return;
  }
  if (dragState.mode === "brush-pending") {
    if (Math.abs(event.clientX - dragState.startX) <= 4) return;
    dragState.mode = "brush";
  }
  if (dragState.mode === "brush") {
    let a = Math.min(dragState.anchorFrame, f);
    let b = Math.max(dragState.anchorFrame, f);
    if (a === b) {
      if (b < maxF) b += 1;
      else a = Math.max(0, a - 1);
    }
    cropStart = a;
    cropEnd = b;
    dragState.changed = true;
    updateCropSummary(f);
    seekToFrame(f);
    showDragTip(
      `框选：帧 ${cropStart}–${cropEnd} (${((cropEnd - cropStart + 1) / fps).toFixed(2)}s)`,
      f,
    );
  }
});

function finishTimelineDrag(event) {
  if (
    !dragState ||
    (event.pointerId !== undefined && event.pointerId !== dragState.pointerId)
  ) {
    return;
  }
  if (dragState.mode === "move-pending" || dragState.mode === "brush-pending") {
    seekToFrame(dragState.anchorFrame);
  }
  if (dragState.changed) {
    draftChanged();
  }
  cancelActiveDrag();
}

stageTimelineEl.addEventListener("pointerup", finishTimelineDrag);
stageTimelineEl.addEventListener("pointercancel", finishTimelineDrag);

for (const [el, isStart] of [
  [stageHandleStartEl, true],
  [stageHandleEndEl, false],
]) {
  el.addEventListener("keydown", (event) => {
    if (
      !selected ||
      (event.key !== "ArrowLeft" && event.key !== "ArrowRight")
    ) {
      return;
    }
    event.preventDefault();
    event.stopPropagation();
    const maxF = Math.max(0, selected.clip.frame_count - 1);
    const delta =
      (event.key === "ArrowRight" ? 1 : -1) * (event.shiftKey ? 10 : 1);
    if (isStart) {
      cropStart = Math.max(0, Math.min(cropStart + delta, cropEnd - 1));
      updateCropSummary(cropStart);
      seekToFrame(cropStart);
    } else {
      cropEnd = Math.min(maxF, Math.max(cropEnd + delta, cropStart + 1));
      updateCropSummary(cropEnd);
      seekToFrame(cropEnd);
    }
    draftChanged();
  });
}

searchEl.oninput = renderList;
statusEl.onchange = renderList;
$("fullscreen").onclick = () => {
  const action = document.fullscreenElement
    ? document.exitFullscreen()
    : $("stage").requestFullscreen();
  action.catch((e) => error(String(e)));
};

function step(delta) {
  if (!selected) return;
  clearIdleNotice();
  video.pause();
  const frame = Math.round(video.currentTime * selected.clip.fps);
  // Seek just inside the frame: browser microsecond rounding can otherwise
  // select the preceding image at an exact 1/fps boundary.
  video.currentTime =
    (Math.max(0, Math.min(selected.clip.frame_count - 1, frame + delta)) +
      0.001) /
    selected.clip.fps;
}

$("prev-frame").onclick = () => step(-1);
$("next-frame").onclick = () => step(1);
$("replay").onclick = () => {
  if (!selected) return;
  clearIdleNotice();
  ensureVideoSourceReady();
  video.currentTime = 0;
  video.play().catch((e) => error(String(e)));
};

function navigate(delta) {
  const i = filtered.findIndex((s) => s.id === selected?.id);
  const sample = filtered[i + delta];
  if (sample && !saving) {
    select(sample);
    activeClipButton?.scrollIntoView({ block: "nearest" });
  }
}

previousEl.onclick = () => navigate(-1);
nextEl.onclick = () => navigate(1);

function draftChanged() {
  if (!selected) return;
  drafts.set(selected.id, {
    corrected_behavior: correctedBehaviorEl.value,
    note: noteEl.value,
    selected_mouse_ids: [...selectedMouseIds],
    crop_start_frame: cropStart,
    crop_end_frame: cropEnd,
  });
  saveStatusEl.textContent = "有未保存修改 · 请点审核决定保存";
}

correctedBehaviorEl.onchange = draftChanged;
noteEl.oninput = draftChanged;

decisionButtons.forEach((button) => {
  button.onclick = async () => {
    if (!selected || saving) return;
    const id = selected.id;
    saving = true;
    decisionButtons.forEach((b) => {
      b.disabled = true;
    });
    updateNavigation();
    saveStatusEl.textContent = "正在保存…";
    let savedRecord = null;
    try {
      savedRecord = await request(`/api/reviews/${encodeURIComponent(id)}`, {
        method: "PUT",
        timeoutMs: DEFAULT_REQUEST_TIMEOUT_MS,
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          decision: button.dataset.decision,
          corrected_behavior: correctedBehaviorEl.value,
          note: noteEl.value,
          selected_mouse_ids: [...selectedMouseIds],
          crop_start_frame: cropStart,
          crop_end_frame: cropEnd,
        }),
      });
      data.reviews[id] = savedRecord;
      drafts.delete(id);
      currentStatusEl.textContent = statusNames[savedRecord.decision];
      saveStatusEl.textContent = `已保存 · ${new Date(savedRecord.saved_at).toLocaleTimeString("zh-CN")}`;
      error("");
      updateProgress();
    } catch (e) {
      saveStatusEl.textContent = "保存失败，请重试";
      error(String(e));
    } finally {
      saving = false;
      decisionButtons.forEach((b) => {
        b.disabled = false;
      });
      if (!savedRecord) {
        updateNavigation();
      } else if (statusEl.value === "all") {
        updateClipStatusInPlace(id, savedRecord.decision);
        updateNavigation();
      } else {
        renderList();
      }
    }
  };
});

document.addEventListener("keydown", (event) => {
  if (
    ["INPUT", "TEXTAREA", "SELECT", "BUTTON", "VIDEO"].includes(
      event.target.tagName,
    ) ||
    event.target.getAttribute?.("role") === "slider"
  ) {
    return;
  }
  if (event.code === "Space") {
    event.preventDefault();
    togglePlayPause();
  }
  if (event.key === "[") {
    event.preventDefault();
    applyCropStart(currentVideoFrame());
  }
  if (event.key === "]") {
    event.preventDefault();
    applyCropEnd(currentVideoFrame());
  }
  if (event.code === "ArrowRight") {
    event.preventDefault();
    navigate(1);
  }
  if (event.code === "ArrowLeft") {
    event.preventDefault();
    navigate(-1);
  }
});

window.addEventListener("beforeunload", (event) => {
  if (drafts.size) {
    event.preventDefault();
    event.returnValue = "";
  }
});

request("/api/review")
  .then((result) => {
    data = result;
    const models = new Set(
      data.samples.map((sample) => sample.model || "未记录"),
    );
    const source =
      models.size === 1
        ? [...models][0]
        : models.size
          ? "多种模型来源"
          : "无候选";
    $("source-label").textContent = [
      source,
      `${data.samples.length} 条原始候选`,
      data.samples[0]?.source.video_filename,
    ]
      .filter(Boolean)
      .join(" · ");
    $("record-location").textContent = `审核记录：${data.review_file}`;
    const options = Object.entries(data.behaviors).map(([value, name]) => {
      const option = element("option", "", `${name} / ${value}`);
      option.value = value;
      return option;
    });
    correctedBehaviorEl.replaceChildren(...options);
    updateProgress();
    renderCategories();
    renderList();
    resetIdleTimer(true);
  })
  .catch((e) => error(String(e)));

/** Run with node frontend/tests/workbench.mjs after a production build. */
import { chromium } from "playwright";
import { createServer } from "vite";
import { existsSync } from "node:fs";
import assert from "node:assert/strict";
import { spawn, execFileSync } from "node:child_process";
import { mkdtemp, mkdir } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import path from "node:path";
import { once } from "node:events";
import { createInterface } from "node:readline";

const root = fileURLToPath(new URL("../../", import.meta.url));
const vite = await createServer({
  root: path.join(root, "frontend"),
  server: { middlewareMode: true, hmr: false, watch: null },
  optimizeDeps: { noDiscovery: true },
});
try {
  const tests = await vite.ssrLoadModule("/src/output-review.test.ts");
  await tests.runOutputReviewTests();
  console.log("PASS: Gemini output review tests.");
} finally {
  await vite.close();
}

const destination = path.join(root, "artifacts", "workbench");
await mkdir(destination, { recursive: true });
const data = await mkdtemp(path.join(destination, "offline-"));
const python =
  process.env.HARNESS_TEST_PYTHON ||
  path.resolve(
    root,
    process.platform === "win32"
      ? ".venv/Scripts/python.exe"
      : ".venv/bin/python",
  );
const server = spawn(
  python,
  [
    "-m",
    "uvicorn",
    "mouse_harness.api:app",
    "--host",
    "127.0.0.1",
    "--port",
    "5173",
    "--no-access-log",
  ],
  {
    cwd: root,
    env: {
      ...process.env,
      PYTHONPATH: path.join(root, "src"),
      MOUSE_HARNESS_DATA: data,
      MOUSE_HARNESS_LEGACY_CLOUD_ALLOWED: "0",
      PYTHONUTF8: "1",
    },
    windowsHide: true,
  },
);
let browser;
try {
  const url = await new Promise((resolve, reject) => {
    const timer = setTimeout(
      () => reject(new Error("Offline server startup timeout")),
      45000,
    );
    server.on("error", reject);
    server.once("exit", () => {
      clearTimeout(timer);
      reject(new Error("Offline server exited"));
    });
    createInterface({ input: server.stderr }).on("line", (line) => {
      const match = line.match(
        /Uvicorn running on (http:\/\/127\.0\.0\.1:\d+)/,
      );
      if (match) {
        clearTimeout(timer);
        resolve(match[1]);
      } else if (line.includes("Error")) console.error(line);
    });
  });
  browser = await chromium.launch({
    channel: process.env.HARNESS_TEST_BROWSER || "chrome",
    headless: true,
    timeout: 25000,
  });
  const page = await browser.newPage({
    viewport: { width: 1440, height: 900 },
    reducedMotion: "reduce",
  });
  page.setDefaultTimeout(10000);
  const errors = [];
  page.on("pageerror", (error) => errors.push(error.message));
  await page.route("**/*", (route) =>
    new URL(route.request().url()).origin === url
      ? route.continue()
      : route.abort(),
  );
  await page.goto(url, { waitUntil: "domcontentloaded" });
  const button = (name) => page.getByRole("button", { name, exact: true });
  const draft = page.getByLabel("发送消息", { exact: true });
  const capture = async (name) => {
    await page.screenshot({ path: path.join(destination, name + ".png") });
    const overflow = await page.evaluate(() =>
      [
        document.documentElement,
        ...document.querySelectorAll(
          ".conversation-scroll,.conversation-main,.conversation-header,.conversation-composer-area",
        ),
      ]
        .filter((el) => el.scrollWidth > el.clientWidth + 1)
        .map((el) => el.className),
    );
    assert.deepEqual(overflow, [], name);
  };
  await page.getByRole("heading", { name: "从一段视频开始" }).waitFor();
  await capture("desktop");
  for (const [width, height] of [
    [375, 812],
    [844, 390],
    [768, 1024],
    [1280, 720],
  ]) {
    await page.setViewportSize({ width, height });
    await capture("view-" + width);
    if (width === 375) {
      await button("打开对话列表").click();
      await button("使用指南").click();
      await page.getByRole("dialog").waitFor();
      await page.keyboard.press("Escape");
    }
  }
  await page.setViewportSize({ width: 1440, height: 900 });
  await button("新对话").click();
  await page.locator(".conversation-history .is-current").waitFor();
  const search = page.getByRole("searchbox");
  await search.fill("not-in-history");
  await page.getByText("没有匹配的对话").waitFor();
  await search.clear();
  await page.getByRole("button", { name: /双鼠互动/ }).click();
  assert.match(await draft.inputValue(), /追逐和攻击/);
  const file = (name) => ({
    name,
    mimeType: "application/octet-stream",
    buffer: Buffer.from("{}"),
  });
  const select = (names) =>
    page
      .locator("input.conversation-hidden-input")
      .setInputFiles(names.map(file));
  await select(["other.json"]);
  await page
    .getByRole("alert")
    .getByText(/other.json/)
    .waitFor();
  await select(["sample.mp4"]);
  await button("发送").click();
  await page.getByText(/请一起选择一个原视频/).waitFor();
  await page.locator(".dropzone").evaluate((el) => {
    const dataTransfer = new DataTransfer();
    for (const name of ["tracks.json", "metadata.json"])
      dataTransfer.items.add(new File(["{}"], name));
    el.dispatchEvent(
      new DragEvent("drop", { bubbles: true, cancelable: true, dataTransfer }),
    );
  });
  await page.getByText("文件已选齐").waitFor();
  await select(["second.mov"]);
  await page.getByText("仅可选择一个视频").waitFor();
  await button("移除 second.mov").click();
  await page.getByText("文件已选齐").waitFor();
  await capture("selected");
  await button("批量分析").click();
  await page.locator(".batch-workspace").waitFor();
  await capture("batch");
  await button("返回分析对话").click();
  await page.getByRole("button", { name: /LangGraph.*工作流/ }).click();
  await page.locator(".graph-canvas").waitFor({ state: "attached" });
  await capture("workflow");
  await page.setViewportSize({ width: 375, height: 812 });
  await capture("workflow-mobile");
  await page.setViewportSize({ width: 1440, height: 900 });
  await button("返回分析对话").click();
  await button("高级设置").click();
  await page.locator(".app-shell").waitFor();
  await capture("advanced");
  await page.setViewportSize({ width: 375, height: 812 });
  await capture("advanced-mobile");
  await page.setViewportSize({ width: 1440, height: 900 });
  await button("返回分析对话").click();
  await page.getByText("文件已选齐").waitFor();
  assert.match(await draft.inputValue(), /追逐和攻击/);
  // Exercise the reviewer using a silent color chart and fixture metadata.
  const bundled = path.join(root, "artifacts/tools/ffmpeg/bin/ffmpeg.exe");
  const fixture = path.join(data, "fixture.mp4");
  execFileSync(
    process.env.MOUSE_HARNESS_FFMPEG ||
      (existsSync(bundled) ? bundled : "ffmpeg"),
    [
      "-nostdin",
      "-v",
      "error",
      "-f",
      "lavfi",
      "-i",
      "testsrc2=size=320x180:rate=1:duration=2",
      "-an",
      "-c:v",
      "libx264",
      "-pix_fmt",
      "yuv420p",
      "-movflags",
      "+faststart",
      fixture,
    ],
    { timeout: 15000, windowsHide: true },
  );
  const asset = (name) => path.join(root, "assets", "archive_review", name);
  for (const name of ["index.html", "review.css", "review.js"]) {
    await page.route(
      (routeUrl) => routeUrl.pathname === "/" + name,
      (route) => route.fulfill({ path: asset(name) }),
    );
  }
  let models = [];
  await page.route("**/api/review", (route) =>
    route.fulfill({
      json: {
        samples: models.map((model, i) => ({
          model,
          id: String(i),
          behavior: "Fixture",
          mouse_ids: [],
          clip: { frame_count: 2, fps: 1, width: 320, height: 180 },
          source: {
            start_frame: 0,
            end_frame: 1,
            start_time: 0,
            end_time: 2,
            video_filename: "fixture.mp4",
          },
        })),
        reviews: {},
        behaviors: { Fixture: "合成样例" },
        crops: [],
        review_file: "fixture",
      },
    }),
  );
  await page.route("**/api/clips/*/overlay", (route) =>
    route.fulfill({ json: { frames: [[], []] } }),
  );
  await page.route("**/api/clips/*/clip.mp4", (route) =>
    route.fulfill({ path: fixture, contentType: "video/mp4" }),
  );
  for (const [sources, expected] of [
    [[], "无候选"],
    [["fixture-A"], "fixture-A"],
    [["fixture-A", "fixture-B"], "多种模型来源"],
  ]) {
    models = sources;
    await page.goto(url + "/index.html", { waitUntil: "domcontentloaded" });
    await page.locator("#source-label").filter({ hasText: expected }).waitFor();
  }
  await page.waitForFunction(
    () => document.querySelector("#video")?.readyState >= 1,
  );
  await capture("archive");
  await page.setViewportSize({ width: 375, height: 812 });
  await capture("archive-mobile");
  assert.deepEqual(errors, []);
  console.log(
    "PASS: offline navigation, search, templates, file checks, draft retention and responsive layouts.",
  );
} finally {
  await browser?.close();
  if (server.exitCode === null) {
    const ended = once(server, "exit");
    server.kill();
    await ended;
  }
}

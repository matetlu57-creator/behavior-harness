const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const path = require("node:path");
const root = path.resolve(__dirname, "../..");
const ts = require(path.join(root, "frontend/node_modules/typescript"));
const source = fs.readFileSync(path.join(root, "frontend/src/api.ts"), "utf8");
const compiled = ts.transpileModule(source, {
  compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS },
}).outputText;
let requests = 0;
let blobs = 0;
let clicked = null;
const context = {
  exports: {},
  document: {
    createElement: (name) => {
      assert.equal(name, "a");
      const a = { click: () => (clicked = a) };
      return a;
    },
  },
  fetch: async () => {
    requests += 1;
    return { ok: true, blob: async () => { blobs += 1; return {}; } };
  },
  URL: { createObjectURL: () => "blob:test", revokeObjectURL: () => {} },
  AbortController,
  setTimeout: (...args) => setTimeout(...args).unref(),
  clearTimeout,
};
vm.runInNewContext(compiled, context);
(async () => {
  await context.exports.download("/conversations/test/runs/run/delivery/download", "all.zip");
  assert.equal(requests, 0);
  assert.equal(blobs, 0);
  assert.equal(clicked.href, "/api/v1/conversations/test/runs/run/delivery/download");
  assert.equal(clicked.download, "all.zip");
  await context.exports.download("/diagnostics", "diagnostics.zip", "POST");
  assert.equal(requests, 1);
  assert.equal(blobs, 1);
  assert.equal(clicked.href, "blob:test");
  console.log("native GET and POST compatibility PASS");
})().catch((error) => { console.error(error); process.exitCode = 1; });

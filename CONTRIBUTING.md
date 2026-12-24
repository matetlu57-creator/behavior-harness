# 开发约定

先读 `AGENTS.md` 和 `docs/SCOPE.md`。使用独立 `.venv`，按锁文件安装；前端使用 pnpm。修改后运行 `scripts/run_quality.py --ci`，浏览器变化执行 `tests/e2e/smoke.cjs`。不得把演练通过表述为模型效果通过。原始输入与参考包保持只读。没有用户授权不要接入付费模型、上传素材或执行外部发布。

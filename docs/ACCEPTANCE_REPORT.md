# 离线外壳验收记录

日期：2026-10-24。范围：0.1.0 中文本地外壳，不是原方案 P0–P8 完整软件验收。

## 已验证

- Python 测试：32 passed。覆盖输入只读 / 七点与格式、非有限 JSON、稀疏大帧跨度、白名单与门禁、布局语义、提示词变量、草稿与不可变版本、双页面冲突、任务快照、幂等、预算与转移上限、并发 tick、任务暂停继续取消、重启持久化、mock/用户素材隔离、上传副本、诊断 ZIP 与脱敏。
- 质量门：仓库校验、Ruff format/check、pytest、Prettier、TypeScript、Vite 生产构建全部 PASS；`pip check` 无依赖冲突。
- 真实浏览器：Edge headless，1440×1100 与 390×844。7 组操作 PASS：样例导入；Prompt 草稿刷新 / 发布 / 历史 / 冲突；工作流拖动 / 发布 / 非法边拒绝；任务暂停 / 继续 / 取消 / 完成 / 刷新；预算暂停解释且不能继续；复核空态 / 导出阻止 / 两类下载；窄屏无横向溢出。无浏览器运行错误或失败网络请求。截图已实际查看。
- Windows：实际运行 `stop.cmd` 和 `start.cmd -NoBrowser`；停止后健康接口不可达、监督进程控制文件消失；启动后 API / SQLite / Worker 重新就绪。子进程归监督进程所有，未按任意 PID 终止进程。
- 参考资料：47 个原文件 SHA-256 全部匹配原 MANIFEST。另运行原包规范检查器，40 项 PASS；这仅是参考包一致性，不是识别准确率。
- 独立审查：最初发现 mock 项目可导入用户素材；先增加失败回归，再加登记与派发两层隔离。复审 PASS，无剩余 BLOCKING。预算暂停的误导性“继续”按钮也已修正。

## 命令与证据

```text
.venv/Scripts/python scripts/validate_repository.py
.venv/Scripts/python scripts/run_quality.py --ci
.venv/Scripts/python -m pip check
node tests/e2e/smoke.cjs
stop.cmd
start.cmd -NoBrowser
```

证据：`artifacts/acceptance/quality.json`、`pytest.xml`、`tests.log`、`ui/browser-report.json`、`ui/*.png`、`windows_lifecycle.json`、`reference_spec.json`。浏览器测试创建明确标记的验收项目和不可变历史，结束后恢复测试前的当前配置内容与草稿，不删除审计。开发人员重复运行时应使用专用测试数据目录，勿与用户并发编辑。

## 未验证与已知限制

未接 API，未收集 Key，真实模型请求与费用为 0。没有实际对应视频，不声称视频播放、裁剪、帧映射、身份或行为效果通过。FFmpeg / ffprobe 未在 PATH 发现，媒体模块未实现。工作流是受限校验与固定六步演练，没有 LangGraph 编译 / checkpoint / 真实动态补证。真实审核与兼容导出未实现。Ubuntu 脚本已提供但未实机运行。

非阻断警告：当前 FastAPI / Starlette 测试客户端提示将来改用 httpx2；测试均通过。Vite 对 React Flow 包内 `use client` 指令提示忽略；生产构建和浏览器运行通过。没有为消除提示关闭检查或添加忽略规则。

Git：新初始化的本地仓库，无既有代码或用户修改；未提交，未配置远端，没有 GitHub 外部写入。未擅自选择许可证。

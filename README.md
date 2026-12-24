# Mouse Harness · 小鼠行为工作台

## 私有开发快照

**质量门未通过。** 原 18 项失败复测后仍有 16 项失败，详见[逐项检查记录](docs/SNAPSHOT_CHECKS.md)。

本仓库只包含源码、规格、文档和离线测试。内置样例为 40 帧合成坐标，无真实轨迹、人工标注或原始视频。项目标识、存储桶和部署账号已替换为示例值。云端部署脚本不能直接用于真实环境。原始研究资料、运行目录和本机认证均未随仓库分发。

![工作台首页](docs/workbench.png)

## 开始使用

在 Windows 上首次使用请运行 `setup.cmd`，之后使用 `start.cmd`。从源码安装需要 Python 3.11、Node.js 和 pnpm，视频检查与裁剪需要 FFmpeg 和 ffprobe。

- **对话分析**　拖入一个视频、`tracks.json` 和 `metadata.json`。可选附加 `annotation.json`。清单只确认文件选择，发送时才登记并检查内容。分析模板会追加到草稿，云端运行需另行确认。
- **纯视频分析**　只有视频时请先读[纯视频说明](docs/VIDEO_ONLY.md)。独立脚本 `scripts/run_video_only_helium.py` 与网页对话使用不同的输入要求。网页不会自动启动脚本。
- **批量与工作流**　从顶部打开批量分析或 LangGraph 工作流。可先用合成素材离线演练。侧栏可搜索对话，进入高级设置后返回仍可继续编辑草稿。
- **审核归档**　运行 `python scripts/serve_archive_review.py --archive <归档目录>` 后打开命令输出的本地地址。来源模型取自归档元数据。

构建后可运行 `node frontend/tests/workbench.mjs` 检查桌面、手机、文件选择和页面切换。测试使用本机 Chrome、独立的临时数据库和 5173 端口，截图保存在 `artifacts/workbench/`。测试时请让该端口保持空闲。

## 版本记录

中文本地小鼠行为分析入口（0.1.0）。默认使用对话，在顶部“LangGraph 工作流”编辑实际系统提示词和执行图，每段输出三个 JSON 加裁剪视频。2026-11-01新增独立“Gemini云端智能体”预览与确认入口：新计划统一使用Gemini 3.8 Flash、官方Google SDK及既有LangGraph，不依赖GPT逐轮指挥。当前已做离线协议/整链验收，新SDK组合尚未通过真实云端整链验收；确认前不上传或生成，旧离线和REST任务入口保持其原限制。见[SDK智能体架构与边界](docs/adr/0009-flash-sdk-application-agent.md)。

2026-11-01故障框架补充：上轮真实SDK测试在第二个云端任务以`unimplemented`失败、用量未返回后停止。新增同一LangGraph内的Gemini故障诊断和受限恢复，页面可编辑诊断提示词、预览独立计费范围，显示供应商原始错误与费用状态。原未知账本和Argon结果保留；软件验收与真实供应商结果分别记录。见[故障诊断与恢复](docs/adr/0010-gemini-fault-supervision.md)。

2026-10-27 LangGraph迁移：新图使用langgraph_offline_v1、实际StateGraph、SQLite检查点和持久人工确认，可跨worker重启恢复。合成协议夹具没有调用Gemini，不构成行为或身份结论。启动器运行API及一个分析worker；旧固定演练与旧云端新任务默认暂停。[操作与离线验收](docs/LANGGRAPH_OFFLINE_ACCEPTANCE_20261027.md)。

2026-10-29 批量分析：顶部新增批量入口，按目录逐组登记视频/tracks/metadata，冻结统一行为、提示词和流程。先测试样本，由用户人工验收后再次确认剩余组。离线 Batch 传输通过真实 LangGraph 断点分阶段汇批，保留每组四文件结果；真实 Vertex Batch + AGENTIC 云端提交尚待兼容实测和明确授权，当前没有费用或自动实时接口回退。[批量操作与验收](docs/BATCH_PROCESSING_20261029.md)。

早前对话队列接入受限 Vertex AI + 私有 Cloud Storage 适配器。既有候选链实测于2026-10-26经用户确认，以真实素材前20秒完成一次生成并导出3个追逐候选四文件包，估算模型费用0.198759美元；原始文件哈希保持一致。该历史记录保持未复核，不作为新身份工作流或科学准确率证明。旧离线演练队列保持独立。详见 [对话链路验收](docs/CONVERSATION_ACCEPTANCE_20261026.md)。

迁移前身份链记录（2026-10-27）：当时的新计划执行 `identity_first_v1`：`v1beta1 + AGENTIC`动态身份提案 → 独立AI复核与程序校验 → 局部身份提交 → 行为识别 → 裁剪精查 → 四文件导出。逐行为详细判据、裁剪、输出、上下文、记忆和工具规则进入冻结系统提示词；逐次调用账本、有界函数调用、补证身份回退和任务事实记忆已接通。页面“工作流”及“执行步骤、身份与工具记录”可查看实际证据。本轮通过显式模拟供应商和真实FFmpeg软件验证，尚无新增真实Beta调用；不代表生物学身份或行为准确率。见 [Harness工作流](docs/HARNESS_WORKFLOW.md)。

## 为什么有用

把上传、提出需求、核对计划和下载片段放在同一对话中。每轮冻结文件哈希、行为判据、范围和预算，记录模型派发、用量及候选来源。Mock 演练只验证软件流程；未决或未处理范围不能作为行为阴性。

## 直接启动（当前 Windows 工作目录已配置）

1. 双击根目录 `start.cmd`，等待本地服务就绪后自动打开浏览器。
2. 地址：<http://127.0.0.1:8765>。服务只监听本机。
   若 8765 已被其它本地工具使用，可双击 `start-5173.cmd`，使用 <http://127.0.0.1:5173>；不会停止原端口上的其它程序，`stop.cmd` 仍只停止本项目服务。
3. 单组素材使用对话的三文件上传；多组使用顶部“批量分析”，每个子目录一个原视频、tracks.json 和 metadata.json。结构/哈希预检不代表识别准确率通过。
4. 在“LangGraph 工作流”编辑提示词和执行图，发布并冻结计划；当前离线执行只接受页面生成的合成素材。批量模式先确认样本，再人工验收，最后单独确认剩余素材。
5. 查看候选片段和四文件 ZIP。真实素材可登记并准备批量计划，但云端提交保持关闭；须先通过真实 Batch 动态视频兼容与效果验收。自定义行为、参与数量和裁剪时长可在需求中说明，无需设置参与角色。
6. 双击 `stop.cmd` 停止本项目启动的 API 和分析 Worker。数据保留，下一次可继续查看；未知调用不自动重发。

首次不需要 Key。不要在聊天或提示词中粘贴密钥。主应用不收集凭据；另行授权的 Cloud 登录助手使用独立本机 ADC 目录，见 [Vertex AI 配置与实测](docs/VERTEX_SETUP.md)。

## 安装与开发

当前机器使用项目独立 `.venv`；未向全局 Python 安装依赖。前端已经预构建到 `frontend/dist`，直接启动不需要再构建。

在另一台 Windows 上需要 Python 3.11+。双击 `setup.cmd` 安装锁定的本地依赖；如果没有预构建前端，另需 Node.js 和 pnpm。重新编译可运行：

```powershell
pnpm --dir frontend install --frozen-lockfile
pnpm --dir frontend build
.\.venv\Scripts\python.exe scripts\manage.py start
```

Ubuntu 提供 `scripts/setup.sh`、`scripts/start.sh`、`scripts/stop.sh`，**本次未在 Ubuntu 实机执行**。Windows 中复制出的 `.venv` 不可跨平台复用。

## 配置和操作

- 项目、导入版本、提示词 / 行为 / 工作流版本、草稿、演练任务与审计保存在 `data/harness.sqlite3`。
- 工作空间共享一套配置版本。运行任务冻结创建时的输入报告及全部配置，之后编辑不会影响旧任务。
- 草稿允许暂未完成；发布提示词必须保留必需变量。恢复历史内容后再发布，会新增版本，不会重写历史。
- 工作流默认用六步横向主线展示，18节点编辑折叠到高级设置。执行主链固定，非法边、缺失门禁、无界限制仍由后端拒绝；没有把界面展示当作 LangGraph 执行。
- 用户素材仅可导入“真实素材登记”项目。界面分三个文件槽：原始视频、`tracks.json`、`metadata.json`；选择上传会创建本机独立副本，带实际传输进度。也可按绝对路径只读登记，避免复制大视频。演示项目只接受包内样例。
- 轨迹支持方案 legacy 帧数组和项目 YOLO `pose_detections` 格式，包括七个关键点、分开的关键点置信度和视觉跟踪编号。`tracks.json` 流式解析，上限 256 MiB；metadata / 可选 annotation 上限 32 MiB；单个视频上限 8 GiB。后端保留部分素材登记兼容性，界面三文件上传要求齐全后提交。
- 配对检查将视频实际 SHA-256 与 metadata 的来源哈希对比；哈希匹配与解码 / PTS 对齐分别显示。文件登记不代表视频已解码或行为已识别。`visual_track_id` 不等于生物学身份。
- 行为规范库含八类预置草案，也可新建自定义行为。对话支持多目标分析，实际请求包含各选定行为的定义、数量 / 时长条件和判定 / 边界专用说明；同一生成内检查边界，不宣称已执行完整的独立 refine 工作流。对话临时修改保存在计划中，不改写已发布历史。旧演练任务仍是单目标。见 [对话实现契约](docs/CONVERSATION_IMPLEMENTATION_CONTRACT.md)。
- 模拟请求每个记账 $0.001，总计通常 $0.002，仅用于测试预算暂停；这不是供应商价格。离线演练不产生供应商费用，独立真实 API 探测另行记账。
- “导出与诊断 → 四文件片段导出”可按秒或帧手动指定半开区间，预览起止和时长，只填参与者视觉 ID；按去重数量校验已设条件，不手工分配角色，并保存行为版本与实际源时间。生成 `annotation.json`、`metadata.json`、`tracks.json`、`clip.mp4`，ZIP 内恰好四个文件。帧数和时间必须与实际解码一致，状态始终待复核；单次最多3000帧，当前不含音轨。正式自动分析结果与旧消费程序完整兼容性仍未验收。
- 视频接口按用户选择使用 Vertex AI + 私有 Cloud Storage，Gemini读取gs://文件URI。仅在每轮计划授权后上传派生证据；每块核心最长20秒，带范围内前后文，最多64块。新AGENTIC计划由模型在授权块内自适应定位与取帧，静态预检最高8 FPS只作预算基线；旧静态运行保留原采样语义。辅助轨迹每块最多64帧，派生上下文使用3位小数坐标/置信度及实际关键点顺序；原始与导出轨迹保留完整对应观测。采样可能漏掉短动作或短暂ID，候选并非逐帧精确判定。逐帧视觉ID叠层目前支持不超过100 FPS的CFR素材。一天生命周期是异步清理资格。
- 首次完整源媒体核验每个子进程最多600秒，编码与片段核验仍为180秒。同轮复用与源SHA绑定的完整核验结果，每次裁剪前后仍重新核对输入哈希，并实际解码检查输出。不同运行会重新核验，大文件首次准备可能耗时数分钟。
- 预算按未假定优惠 / 赠金的标准标价估算，预留本块输入和输出 token，再派发生成。未知结果或缺少用量会保留预留并停止新请求，同范围新计划也会阻断；明确的参数 / 鉴权 / 配额拒绝单独记录，不自动重试。应用预算不等于 Cloud 硬账单上限，存储与网络费用另计，赠金余额及抵扣未验证。
- 可通过环境变量 `MOUSE_HARNESS_DATA` 指定独立数据目录，不影响源文件。

## 架构

`frontend/src/` 对话与高级设置 → `/api/v1` FastAPI → SQLite。`mouse_harness.analysis_worker` 读取独立候选队列，`mouse_harness.worker` 读取旧演练队列；三进程由 `scripts/manage.py` 监督启动。恢复依靠业务账本与不可变导出收据，不声称已实现 LangGraph checkpoint。

原方案完整保存在 `reference/mouse_harness_codex_plan_v2/`。`docs/SCOPE.md` 记录本轮范围与方案差异，`IMPLEMENTATION_STATUS.json` 不把局部外壳当作 P0–P8 全部验收。

## 测试与质量门

2026-10-24 的独立文本 / 合成图片实测及后续合成视频探测是历史证据，不等同于本次对话链路的实际模型或动物行为验收。新测试通过显式注入的 `test_transport` 检查软件协议，UI和导出均标注其为软件验收。不能把这种注入结果报告为真实模型识别。

```powershell
.\.venv\Scripts\python.exe scripts\validate_repository.py
.\.venv\Scripts\python.exe scripts\run_quality.py --ci
```

检查结构 / 原参考 SHA-256、Ruff 格式与静态检查、pytest、Prettier、TypeScript 和生产构建。证据写入 `artifacts/acceptance/`。浏览器验收覆盖主要操作、版本冲突、非法边拒绝、任务控制、刷新持久化和下载，见 `tests/e2e/smoke.cjs`。

## 故障排查

- 无法启动：查看 `data/supervisor.log`、`data/logs/api.log`、`data/logs/worker.log` 和 `data/logs/analysis-worker.log`。就绪检查要求两个 Worker 的心跳。更新后用 `stop.cmd` 再 `start.cmd`，端口被其他程序占用时不会终止占用者。
- Worker 未在线：用 `stop.cmd` 后再 `start.cmd`，任务账本保留。
- 版本冲突：其他页面已保存，刷新后重新编辑；不会静默覆盖。
- 模拟预算暂停：旧任务预算已冻结，调整预算并创建新演练，保留旧账本。
- 缺视频：方案样例本来就没有 `clip.mp4`，JSON 结构通过不代表视觉效果通过。

## 贡献、安全与许可

见 `CONTRIBUTING.md`、`SECURITY.md`。许可证尚未由用户选择，不默认授予开源许可。本次没有 GitHub 上传或远端修改。

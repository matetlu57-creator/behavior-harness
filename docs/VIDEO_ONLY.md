# 纯视频分支的维护约定

适用分支：`codex/video-only`（2026-12-22 升级备忘录）。历史运行、旧工作流快照保持其原冻结模型与路由，不受本文约束。

## 1. 模型锁定与纯视频输入

- `mouse_harness.video_only.VIDEO_MODEL = "gemini-helium"`。`run_video(..., model=...)` 传入任何其他模型（如 `gemini-4-neon`、`gemini-4-argon`、`gemini-3.8-flash`）一律抛出 `ValueError`，不调用分析回调。
- 输入只有视频像素。不得读取或发送 `tracks.json`、`metadata.json`、YOLO 结果或鼠标 ID 叠加；分析请求负载中不得出现这些字段。

## 2. 入口与行为规则

入口 `run_video(video, destination, analyze)` 使用独立的新输出目录（`resume=False` 时目标已存在则报 `FileExistsError`；`resume=True` 且配合 `state_db` 时可复用目标目录），默认返回事件数量。`analyze(video, media, *, model)` 是 Gemini 分析回调，每个事件返回 `(行为英文标识, 核心起帧, 核心结束帧, 裁剪起帧, 裁剪结束帧)`，帧从 0 开始，结束帧不包含在内，必须是整数且满足 `0 <= 裁剪起 <= 核心起 < 核心止 <= 裁剪止 <= 总帧数`。

核心时长按实际探测的 fps 计算，裁剪余量不计入核心时长，不得用裁剪时长代替核心时长，也不得用延长补齐：

| 行为 | 中文名 | 核心时长 |
| --- | --- | --- |
| Attack | 攻击 | > 0.5 s |
| Rearing | 站立 | > 0.7 s |
| Grooming | 理毛 | > 0.7 s |
| Chasing | 追逐 | > 0.7 s |
| SocialAggregation | 社会聚集 | >= 3 s |
| GroupSynchronousMovement | 群体同步运动 | >= 3 s |
| Huddling | 扎堆 | >= 5 s |
| GroupDispersal | 群体分散 | >= 5 s |

### 2.1 同行为不重叠

同一行为的导出裁剪区间 `[left, right)` 不得重叠（半开区间；`prev_right == cur_left` 相接允许；不同行为之间可以重叠）。`video_only.validate_no_same_behavior_overlap(events)` 在 `run_video_with_report` 逐事件 `validate()` 之后、导出之前检查，按各组的最大右端点比较，一次即可捕获长片段覆盖多个短片段的全部重叠，违规抛出 `ValueError("同行为裁剪片段重叠: ...")`。宿主不会静默合并、丢弃或裁剪事件。`video_only_helium.parse_analyzer_response*` 做同样检查，并把冲突事件索引与区间作为具体字段错误返回模型自修复。要求找出规定的全部独立事件，不设每类数量上限。

## 3. 导出与解码校验

导出路径为 `<目标>/<中文行为名>/<中文行为名>_0001.mp4`（序号四位递增，仅 MP4）。每个片段导出后重新解码探测，帧数、fps、宽、高必须与预期一致，任一不符则运行失败：

- **`state_db=None`（默认）**：先全部写入临时目录，全部校验通过后整体重命名到 `destination`，不发布部分结果。
- **使用 `state_db`**：每个片段先写入 `.<stem>.tmp.mp4`，校验通过后逐个 `os.replace` 进 `destination`；已成功导出的片段会留在磁盘上，恢复时经 SHA-256 校验通过后直接跳过。

## 3.1 模型调用与提示词

- `video_only_helium.make_helium_analyzer` 使用 Vertex AI `v1beta1` 全局端点（`_build_default_vertex_client`：`enterprise=True`、`location="global"`、`api_version="v1beta1"`、`HttpRetryOptions(attempts=1)`，即不做传输层重试）。视频以 `gs://` 引用构造 `types.Part(file_data=..., media_processing=types.MediaProcessing.AGENTIC)`，不设置 `video_metadata` / `fps`。`build_pure_video_request` 默认 `media_processing="AGENTIC"`，拒绝 `STATIC` 与任何 `video_metadata` / `fps` 覆盖。`max_output_tokens` 默认 65536，可通过 `on_raw_response` 回调在解析前拿到原始响应元数据。
- 提示词在 `video_only_prompts.py`（`PROMPT_VERSION = "pure-video-agentic-v2.1"`）：`PURE_VIDEO_BEHAVIOR_GUIDE` 给出 8 种行为各自的定义、检测、起止规则、必需证据与排除项，时长取自冻结的 `RULES`；`build_pure_video_prompt(rules, media=None)` 可附带 ffprobe 探测的流头（宽、高、fps、帧数、时长，不是外部 metadata 文件）；`build_zero_candidate_recheck_prompt(missing_behaviors, ...)` 只允许复检零候选行为。`video_only_helium` 重新导出这些名称。
- 期望 JSON：`events`、`checked_ranges`，以及诊断字段 `coverage`（每行为 `{behavior, status, candidate_count, notes}`）、`excluded_clues`、`unresolved`。缺失的诊断字段按空处理，格式错误只记 `warnings`，不丢弃有效事件。`parse_analyzer_response_with_diagnostics` 返回 `(events, checked_ranges, errors, diagnostics)`，`parse_analyzer_response` 保持三元组。
- 零候选复检：`make_helium_analyzer(..., enable_zero_candidate_recheck=False)` 默认关闭；开启后，第一遍成功且有冻结行为事件数为 0 时，对同一 `gs://` 视频再发起一次 AGENTIC 复检，单独预留、结算回执。复检只接受缺失行为的事件，意外行为走有限次自修复，并重新做 `validate()` 与同行为不重叠检查。第一遍事件不会被修改或删除；复检结果未知时记 `outcome_unknown` 并立即抛 `HeliumFaultError`，不重试。诊断暴露在 `analyze.last_diagnostics`，存入状态库的 `run_diagnostics` 表（可通过 `save_diagnostics()` / `get_diagnostics()` 读写），并出现在 `run_video_with_report` 报告的 `diagnostics` 字段，恢复时同样可得。导出的 `clips/` 仍只含 `.mp4`。
- `scripts/run_video_only_helium.py`：`--submit` / `--status`，参数 `--run-dir`、`--upload-receipt`、`--video`、`--max-repair-attempts`、`--no-zero-candidate-recheck`（默认开启复检）、`--resume`；`status.json` 与 `--status` 含诊断摘要。真实调用需要用户单独授权。

## 4. 检索目标与人审通过率

- 目标：整段视频至少检索 50 个有效且相互独立的片段，覆盖全部时间与个体。目标未达成时如实报告缺口；严禁拆分连续事件、复制片段或延长补齐来凑数。
- 人审通过率 = `通过 / (通过 + 拒绝)`，分别按行为统计；分母为 0 时显示 `无法计算`。未决项单独计数、不进分母。没有独立的完整人工真值时，不得宣称召回率。

## 5. 上下文与记忆压缩

按已用上下文占预算的比例逐级触发，固定且不可压缩的输入（系统指令、行为规则、视频引用等）也计入占用：

| 阈值 | 动作 |
| --- | --- |
| 50% | 去除重复结果 |
| 65% | 将详细记录卸载到 SQLite 状态库 |
| 80% | 摘要工作记忆 |
| 90% | 写检查点并重建全新会话 |

每次压缩前后做校验：事件 ID、帧范围、待办、已覆盖范围、调用回执任一丢失，则回滚到上一个有效检查点。

## 6. 状态、检查点与未知结果

- 每次运行在自己的运行目录里使用独立 SQLite（WAL）状态库，不触碰 `data/harness.sqlite3`。保存冻结规则/视频哈希/模型版本头（恢复时不一致则拒绝）、已检查/未检查范围、事件、导出状态、调用回执与检查点。
- 付费调用结果未知（超时、断网）记为 `outcome_unknown`：立即暂停，绝不自动重发；已完成的分析与导出在恢复时跳过。
- `video_only_helium.classify_helium_fault` **不做退避重试**：派发后出现传输/网络/限流异常一律返回 `auto_retry_allowed=False`、`pause_immediately=True`，对应回执记为 `outcome_unknown` 并立即暂停（按服务端提示退避的策略仅属于 `engineering_repair.classify_fault`）。结构化输出无效时，把具体字段错误返回模型自修复（有次数上限）。

## 7. 代码入口

| 模块 | 职责 |
| --- | --- |
| `mouse_harness/video_only.py` | `run_video`（返回事件数）、`run_video_with_report(..., state_db, resume, require_no_duplicate_calls, target_clips)`（返回含 `target_50_met` / `shortfall` 及覆盖率字段 `checked_ranges`、`unchecked_ranges`、`coverage_source`（`analyzer_reported` / `legacy_callback_assumed_full` / `empty_video`）、`coverage_complete` 的报告）、`validate`、`validate_no_same_behavior_overlap`、`RULES`、`preflight`（环境变量 `VIDEO_ONLY_IN_PREFLIGHT` 防递归，超时 120 秒） |
| `mouse_harness/video_only_state.py` | `VideoOnlyState`（SQLite WAL，拒绝 `data/harness.sqlite3`；运行头、帧范围与 `get_range_sources()`、事件、调用回执、检查点、卸载记录）、`compute_range_partition`、`save_diagnostics` / `get_diagnostics`、`OutcomeUnknownError`、`DuplicateCallError`、`review_summary`、`TARGET_CLIP_COUNT = 50` |
| `mouse_harness/video_only_prompts.py` | `PURE_VIDEO_BEHAVIOR_GUIDE`、`PROMPT_VERSION`、`build_pure_video_prompt`、`build_zero_candidate_recheck_prompt` |
| `mouse_harness/video_only_helium.py` | `parse_analyzer_response_with_diagnostics`、`make_helium_analyzer`（可注入 `client` / `transport`，SDK 延迟导入；通过 `analyze.last_checked_ranges` 如实暴露已报告覆盖范围）、`build_pure_video_request` / `assert_pure_video_payload`（拒绝 tracks/metadata/YOLO/ID 与非 helium 模型）、`ContextBudgetController`、`verify_compaction`、`classify_helium_fault` |

## 8. 跨任务保存修复

每次修复纯视频工作流的确定性缺陷，工程维护者应把最小离线复现放在 `tests/video_only_regressions` 下，先确认旧实现可复现，再提交修复和对应测试。测试不得读取真实视频、凭据、历史账本或请求网络，禁止从回归测试递归启动 preflight。独立复核通过后将补丁和测试一起保存在分支中，记录工单号和对应版本。不要仅在当次会话里纠正参数。

`run_video` 在调用分析回调前自动运行整个回归目录。失败或超时即停止，不自动付费重试。已有工单指纹仅用于检索，不能证明当前代码已修复。结果未知的云请求不重发。新增回归测试、独立复核及版本提交目前需要维护流程执行，入口不会自行提交工作区。

## 9. 当前限制

离线测试只用合成夹具，不代表真实科研视频的 Vertex AI `gemini-helium` 运行已被验收，也不代表任何行为学结论。

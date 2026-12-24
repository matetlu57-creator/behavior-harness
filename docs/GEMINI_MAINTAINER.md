# Gemini Helium 智能工程维护者 (Engineering Maintainer)

## 1. 职责边界与环境原则
- **维护所有权**：代码缺陷诊断、源码补丁编写、离线回归检验、独立对等审查（Peer Review）与工单状态管理全流程由 Gemini Helium 负责；Codex/GPT 仅机械提供宿主执行环境与客观测试反馈。当前主 Gemini 正在执行只读全量 QA，维护者不得修改或撤销其他工作者文件。
- **基座模型锁定**：在 `codex/video-only` 分支，维护主代理与独立复核代理统一使用官方 Google GenAI SDK (Vertex AI `gemini-helium`，`MAINTENANCE_MODEL`)。此前使用 `gemini-3.8-flash` 的历史运行、工作流快照与账本保持其原冻结模型，不被改写。
- **严格数据作用域**：维护范围仅限源码 (`src/`)、测试 (`tests/`)、工具脚本 (`scripts/`) 及配套工程文档。严禁读取或修改私有云凭据、真实科研视频、生物学轨迹数据及历史账本。绝不能声称已验收科研视频 50 段（离线测试与验收仅针对本地合成测试夹具，不涉及任何科研视频分析授权）。
- **运行环境与端口规范**：
  - 项目根目录：`F:/behavior harness`
  - Windows 解释器路径：`.venv/Scripts/python.exe`
  - 实际 Web / 页面开发服务端口为 **5173**，**严禁将本项目任何操作指向 8765 端口**。

## 2. 核心工作流与自愈机制
1. **工单捕获**：分析运行中出现的未捕获本地异常通过 `_handle_persisted_framework_failure` 持久化生成维护工单（排除取消、预算不足、数量目标未达标、待人审等非代码故障）。
2. **基线故障管理**：
   - 使用 `--baseline` 登记确认的历史故障堆栈指纹，防止重复派发已知旧故障。
   - **禁止在每次启动时自动或盲目重建基线**，否则会导致新出现的代码故障被无差别吞没与忽略。
3. **定向模型修复**：Gemini Helium 读取工单上下文，调用只读受限工具分析代码并产出定向补丁。
4. **离线检查验证**：强制先运行离线回归测试（代码格式检查、lint、pytest 等），确认补丁代码在本地测试中通过。
5. **独立对等审查（Peer Review）**：本地离线检查全部绿灯后，调用独立的只读 Gemini Helium 上下文复核补丁合理性与证据完整性。若独立审查拒绝，审查反馈将重新回流至修复链路继续纠正。
6. **双重通过绑定**：只有独立审查给出 `approved` 且本地离线检查通过，工单才可标记为 `resolved`。
7. **未知状态安全挂起**：若云端调用出现超时、网络中断或返回状态未知，状态置为 `outcome_unknown`，绝不自动重发或盲目重试。

### 2.1 修复验证规则（`MaintenanceSessionTracker.is_verified_fix()`）
- 检查结果按 `(修订/源码指纹, check, targets, command 或 label)` 分别记录（`record_check`；`wrap_tools` 在写入与检查前用 `compute_workspace_source_fingerprint` 计算源码 SHA-256 指纹），同一键之外的结果不得覆盖：失败的定向 pytest 不会被之后针对其他目标或其他检查的通过结果掩盖。`required_checks`（可选，默认空以保持兼容）指定后，缺失任一必需检查同样不通过。
- 最后一次写入之后，当前修订下任一检查失败，或任一必需检查缺失，均不得判定为已验证；写入之后没有任何检查同样不通过。
- **已知限制**：`process_single_ticket` 目前调用 `session_tracker.is_verified_fix()` 时未传入 `required_checks`（默认空元组），因此生产路径上最后一次写入后只要有任意一项检查通过且无其他失败键，仍会被判定为已验证。

### 2.2 修复经验、故障分类与验收（工程辅助模块）
- **修复经验库**：SQLite + FTS5，按 error_type、module、fingerprint、root_cause、patch、tests、revision 建索引。命中结果一律标记 `clue_only`，只是线索，不能证明当前代码已修复；跨视频只共享工程经验与已批准规则，不存放任何视频答案。
- **四类故障**：`rate_limit_or_network`（按服务端提示退避，先核对原结果，`outcome_unknown` 付费请求保持暂停）；`schema_invalid`（把具体校验失败返回模型，反复出现则检查输出契约/解析器）；`reproducible_code_defect`（在失败修订的隔离 git worktree 中先复现、再做定向补丁，不得放宽时长、删测试或吞异常）；`behavior_disagreement`（单独记录交人审或行为定义评估，工程修复不得改写科学结论）。
- **受保护模块**：认证（`cloud_auth.py`、`scripts/vertex_cloud.py`）、计费/预算/账本（`analysis_worker.py`、`harness_session.py`、`behavior_test.py`、`conversation_store.py`、`autonomous_agent.py`）、验收门与其自身（`engineering_repair.py`、`scripts/gemini_maintainer.py`、`scripts/validate_repository.py`、`scripts/run_quality.py`）、回滚/恢复（`conversation_recovery.py`、`stream_recovery.py`），以及原始数据、凭据。修复模型改动前必须有单独的明确授权。
- **熔断**：同一问题连续 2 次失败且无新证据，立即暂停。
- **验收证据 7 项**：`original_reproduction`（原始复现）、`change_scope`（改动范围）、`static_checks`（静态检查）、`defect_regression`（缺陷回归）、`integration_tests`（集成测试）、`independent_review`（独立复核）、`runtime_verification`（确认加载的修订，跨重启重复 2 次，已修缺陷零新增修复 token）。缺失或失败的任一项都会阻止工单关闭。
- **代码入口**：`engineering_tickets.record_repair_experience` / `search_repair_experience`（库默认在 `tickets_dir()/repair_memory.sqlite3`；FTS5 查询会清洗，命中带 `clue_only=True`、`proof_of_current_fix=False`；拒绝视频答案字段）。`engineering_repair.classify_fault`（返回故障类别、`allowed_action`、`auto_retry_allowed`；`outcome_unknown` 与 `behavior_disagreement` 不可自动重试）、`is_protected_path` / `check_edit_scope(paths, allow_protected=False)`、`should_circuit_break(attempts)`、`create_isolated_worktree` / `remove_worktree`（`git worktree add --detach`）、`AcceptanceEvidence`（`validate` / `can_close_ticket`，`runtime_verification` 要求记录加载修订、已重启、重复 >= 2、新增修复 token 为 0）。

## 3. 真实 HTTP 派发与账本审计规则
- **派发前记录**：在每个真实 HTTP 派发调用前，必须先行持久化保存预派发记录与上下文。
- **原生回执保存**：读取响应后，完整保存原生返回 JSON、实际返回的 `modelVersion` 与完整的 `usageMetadata`。若响应缺失 `modelVersion`，严格保留为 `"unknown"`，绝不从本地配置推断捏造。
- **会话收据隔离**：会话收据具有唯一性；执行完毕后必须显式关闭或解绑，防止共享 HTTP 客户端实例造成上下文污染。

## 4. 维护 CLI 命令规范
所有 CLI 命令应在工作目录 `F:/behavior harness` 下使用虚拟环境解释器 `.venv/Scripts/python.exe` 执行：

```bash
# 查看系统状态、基线指纹总数与待处理工单列表
.venv/Scripts/python.exe scripts/gemini_maintainer.py --status

# 查看所有工单及其详细状态
.venv/Scripts/python.exe scripts/gemini_maintainer.py --list-tickets

# 仅登记当前已确认的历史故障指纹至基线（注意：参数名为 --baseline，非 --init-baseline）
.venv/Scripts/python.exe scripts/gemini_maintainer.py --baseline

# 启动持续守护监听（注意：轮询间隔参数为 --interval，非 --poll-interval；默认间隔 10 秒）
.venv/Scripts/python.exe scripts/gemini_maintainer.py --watch --interval 10

# 处理特定工单或执行单次维护任务
.venv/Scripts/python.exe scripts/gemini_maintainer.py --ticket <TICKET_ID>
.venv/Scripts/python.exe scripts/gemini_maintainer.py --task "<MAINTENANCE_TASK_DESCRIPTION>"
```

## 5. 图配置管理与发布协议 (Revision 29 & API)
### 5.1 第 29 版配置生成规范
- 候选生成脚本已存在：`scripts/generate_revision_29_payload.py`。
- **生成不等于发布**：运行脚本仅生成不可变的本地候选 JSON 文件（如 `src/mouse_harness/resources/graph_config_revision_29_payload.json`），绝不代表配置已生效，更不代表已授权任何真实科研视频分析。

### 5.2 配置发布 API 规范
- **接口路径与方法**：`PUT /api/v1/graph/config`（**不是 POST**，**没有 /publish 子路径**；严禁指向 8765 端口）。
- **请求体格式**：顶层 JSON 必须且仅包含两个字段：
  ```json
  {
    "expected_revision": 28,
    "content": { ... }
  }
  ```
- **并发冲突处理 (HTTP 409)**：
  - 当后端返回 HTTP 409（`VERSION_CONFLICT`）时，说明存在并发编辑。
  - **严禁强制覆盖**用户的并发更改。
  - 必须重新调用 `GET /api/v1/graph/config` 读取最新生效的 revision 与 content，执行本地三方比对与内容合并，更新 `expected_revision` 后重新提交。

# 私有开发快照检查记录

2026-12-24 · Windows · Python 3.11 · Node.js 24

**质量门未通过，当前版本仅供开发和复查。** 本次只做离线验证，没有调用付费模型、上传研究视频或开展行为学验收。

## 验证范围

- 运行 `.venv/Scripts/python scripts/run_quality.py --ci` 共执行 1,083 项 Python 测试，其中 1,065 项通过，18 项失败。仓库检查、Python 格式和静态检查、前端格式、TypeScript 与生产构建均通过。
- 下载测试补上 Node 虚拟环境中缺少的取消请求及计时器接口。堆栈脱敏测试改用当前检出目录。单独复测原 18 项，2 项通过、16 项仍然失败。此后未重跑全部 1,083 项。
- 在 Chrome 和 Edge 中运行 `node frontend/tests/workbench.mjs`，验证了历史搜索、拖放、缺件拦截、草稿保留、批量和工作流入口、审核归档模型来源与多种视口。使用合成素材和独立数据库。
- 当前分支不包含私人运行目录。两项配置构建测试依赖本机旧版配置，干净检出时无法读取。其余失败也保留原断言，未关闭测试或降低质量门。

## 剩余失败

下表列出观察到的差异，尚未确定所有根因。用 `python -m pytest -q "测试路径"` 可单独复现一项。

| 序号 | 测试路径 | 观察结果 |
| --- | --- | --- |
| 1 | `tests/integration/test_autonomous_sdk_runtime.py::test_gemini_controls_file_retry_audit_feedback_or_explicit_stop[file_retry]` | 工具记录首项状态为 completed，测试期望 blocked。 |
| 2 | `tests/integration/test_completion_driven.py::test_discovery_pages_accumulate_and_invalid_progress_cannot_publish[False]` | 正常分页用例未进入等待确认状态。 |
| 3 | `tests/integration/test_explicit_stream_recovery.py::test_approved_recovery_keeps_original_unknown_and_known_pages` | 显式恢复后运行状态为 failed，未到达 awaiting_confirmation。 |
| 4 | `tests/integration/test_explicit_stream_recovery.py::test_frozen_older_exact_acknowledgement_still_applies_only_to_its_call` | 显式恢复后运行状态为 failed，未到达 awaiting_confirmation。 |
| 5 | `tests/integration/test_explicit_stream_recovery.py::test_provider_setup_failure_does_not_consume_approved_permission` | 显式恢复后运行状态为 failed，未到达 awaiting_confirmation。 |
| 6 | `tests/integration/test_gemini_fault_supervision.py::test_gemini_recovery_resumes_same_graph_and_preserves_failed_response[retry-supervisor]` | 模拟故障恢复后没有进入等待确认状态。 |
| 7 | `tests/integration/test_gemini_fault_supervision.py::test_gemini_recovery_resumes_same_graph_and_preserves_failed_response[retry_json-supervisor]` | 模拟故障恢复后没有进入等待确认状态。 |
| 8 | `tests/integration/test_gemini_fault_supervision.py::test_gemini_recovery_resumes_same_graph_and_preserves_failed_response[poll_recovered-supervisor]` | 模拟故障恢复后没有进入等待确认状态。 |
| 9 | `tests/integration/test_identity_probe.py::test_actual_vertex_adapter_opens_before_timeout_configuration[AGENTIC-True]` | 错误文件只含请求上下文，测试期望包含脱敏后的错误详情。 |
| 10 | `tests/integration/test_identity_probe.py::test_actual_vertex_adapter_opens_before_timeout_configuration[STATIC-True]` | 错误文件只含请求上下文，测试期望包含脱敏后的错误详情。 |
| 11 | `tests/integration/test_shared_video_delivery.py::test_page_boundary_compression_does_not_restart_cursor_or_lose_first_page_candidates` | 跨页压缩用例未进入等待确认状态。 |
| 12 | `tests/unit/test_publish_and_prepare_experiment.py::test_build_merged_config_preserves_user_settings_and_enforces_contract` | 缺少历史输入 current_graph_config_for_gemini.json。 |
| 13 | `tests/unit/test_quantity_and_payload.py::test_quantity_target_manifest_reports_shortfall` | 数量提示文案使用“合格”，断言期望“实际”。 |
| 14 | `tests/unit/test_quantity_and_payload.py::test_quantity_target_manifest_reports_met_with_many_samples` | 数量提示文案使用“合格”，断言期望“实际”。 |
| 15 | `tests/unit/test_quantity_and_payload.py::test_quantity_target_shortfall_after_review_filtering` | 数量提示文案使用“合格”，断言期望“实际”。 |
| 16 | `tests/unit/test_quantity_and_payload.py::test_revision_29_payload_strict_compliance_and_no_leakage` | 缺少历史输入 current_graph_config_for_gemini.json。 |

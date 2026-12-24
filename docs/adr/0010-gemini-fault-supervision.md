# 0010 Gemini 故障诊断与受限恢复

日期：2026-11-01。沿用 LangGraph 1.2.18、Google Gen AI SDK 2.34.0、FastAPI、SQLite 与一个分析 worker，不增加第二套智能体编排框架。

## 问题与实现

上轮真实 Interactions 请求在工具结果续接后返回 `status=failed`、`errors.code=unimplemented`、`usage={}`。原始回执已经保存，但费用核验先抛出 `USAGE_UNKNOWN`，原始错误没有进入模型故障分支。不能由此推断 HTTP501、模型不支持工具，或确定某个参数就是唯一原因。

现在将供应商任务状态与费用状态分别保留。`InteractionFailure` 携带公开错误、交互 ID、请求/响应 SHA 与费用状态；付费响应和图响应均先落盘，失败调用标记为 `provider_failed`。空用量不按零结算。旧 SDK 失败记录可从已保存且 SHA 匹配的响应只读呈现，不修改历史数据库或回执。

## 官方协议与职责

- Google SDK 负责模型请求、服务端会话和已知 interaction ID 的读取。新计划使用 `typed_tool_content_v1`，按照官方函数调用示例以文本内容块返回 JSON 工具结果，并保留 `call_id` 和 `previous_interaction_id`。旧计划继续使用其原冻结协议。
- LangGraph 使用官方 `error_handler`、`NodeError` 和 `Command` 将已识别的供应商失败转到同一张图中的 `__failure_diagnose` 与 `__failure_recover`，SQLite 保存检查点。没有应用外的 GPT 运行时控制回路。
- Gemini 3.8 Flash 负责诊断并选择动作；程序执行动作、来源/预算核验、文件导出及人工审核门。模型不能修改源码、运行任意命令、改变行为规则或代替人工通过。

官方参考：[Cloud Interactions 开发指南](https://docs.cloud.google.com/gemini-enterprise-agent-platform/models/capabilities/interactions/developer-guide)、[函数调用](https://ai.google.dev/gemini-api/docs/function-calling)、[LangGraph 错误处理](https://docs.langchain.com/oss/python/langgraph/thinking-in-langgraph)、[持久执行](https://docs.langchain.com/oss/python/langgraph/durable-execution)。

## 新计划的可确认范围

`enable_gemini_supervisor=true` 的预览冻结 `agent_fault_policy=gemini_supervisor_v1`、诊断范围、独立计费说明及提示词。API 缺省为 false，兼容旧客户端。页面提供开关；旧配置可先补入可编辑的“故障诊断与恢复”草案，再校验、发布。草案操作保留八类行为、时长、工作流和已有自定义诊断正文，不自动发布或调用云端。

诊断每个故障最多一次，使用独立的纯文本 Interactions 请求，不带视频、原始轨迹、原始 thought、工具或失败会话的 `previous_interaction_id`。诊断单独预留、派发和结算，计入本轮预算。原调用费用未知时，原预留仍占预算；诊断不能释放旧预留或授权视频重发。这个次数限制是单个故障的诊断限制，不是行为任务的总生成上限。

模型可选择的动作：

| 动作 | 执行条件与结果 |
|---|---|
| `stop` | 保存模型诊断并停止，保留输出和费用状态。 |
| `poll_known_interaction` | 只读已知 ID，独立保存新回执；核回完整且相符的用量和成功响应后复用原调用继续，不新建该视频生成。仍失败或用量未知则停止。 |
| `retry_foreground` | 仅限原后台任务失败且费用已结算的操作，换前台 SDK 模式新建一次付费调用。选项只作用于该次尝试，后续工具续接和分页恢复普通模式。 |

读取同一 ID 得到的用量若与已结算金额不同，保留旧金额和新回执，标记费用冲突并停止，不静默重定价。核回用量与原始用量分别留存，用量收据标明来源 SHA。诊断本身失败时直接保存现场，不能递归生成诊断或伪造模型结论。

## 完成与验收

2026-11-01素材复用故障补充：GCS/项目元数据GET的读取异常独立标记为`metadata_read_failed_no_retry`，保留安全的接口类别、主机、异常类及已经收到的HTTP状态，不保存凭据、查询串或异常原文。POST和付费生成的未知结果策略不变。此前回执丢失了底层原因，事后只读复核三个元数据接口均为200；不能据此认定历史唯一根因。

仅新计划在可编辑故障正文中包含“模型启动前的元数据读取故障”约定时，冻结`preparation_fault_policy=gemini_metadata_read_recovery_v1`，把`prepare_evidence`接入同一LangGraph故障节点。Gemini通过独立纯文本诊断选择停止或将同一素材的只读核验重做一次；明确权限/配置拒绝只允许停止。重读不上传、不删除、不重发生成，仍失败直接报告恢复失败，不再次诊断。失败回执标明`origin=gcs_metadata`与`billing_state=not_dispatched`，不伪造Google交互ID、模型请求或响应SHA。旧计划没有此标记，不自动扩大恢复权限或迁移旧失败任务。

人工中断依据 `invoke()` 返回的 `__interrupt__` 和检查点任务共同识别；仍有待执行节点时不记为完成。诊断完成与恢复成功分开展示；供应商错误与费用未知也分开展示。

2026-11-01无存储响应修复：真实`store=false/background=false`纯文本诊断已返回`status=completed`、模型正文和完整用量，但没有`id`。旧适配器无条件要求ID，将其误报为`sdk_create_missing_id_no_retry`。现在只对无前序会话、无工具的前台无存储完成文本接受无ID响应；不生成假ID、不附加可续接的`sdkInteraction`。后台、未完成、工具或有前序会话的响应仍须有真实ID。该修复针对响应解析，不证明Google另一个`unimplemented`终态故障已经解决。

借鉴Argon已验证的恢复原则：先分清生成前读取、已知拒绝、已派发未知结果和本地解析错误；优先复用已持久化的有效响应，不重复执行工具或生成。本次旧诊断只在原冻结请求、SDK请求、模型和检查点一致时本地恢复已返回的`stop`，按实际用量结算该条诊断，并用LangGraph的`update_state(as_node=...)`接回原停止分支。原始响应、原失败步骤、视频调用未知费用及运行结束时间保留，新增生成0次。Argon旧REST的裸签名/无签名工具兼容路径不套用到Interactions；新正常响应直接走SDK适配，无需此旧记录恢复入口。

验证使用真实安装的 SDK、LangGraph、SQLite、FFmpeg 和模拟 Google 传输，覆盖终态失败、未知费用只诊断、预算不足、越权动作拒绝、诊断不可用、读取恢复、前台恢复、JSON 反馈、原失败回执保留和结算冲突。模拟恢复不证明 Google 的 `unimplemented` 已消失，也不证明行为识别准确率。本轮不重发旧未知请求；真实兼容性仍需另一次明确确认的测试。

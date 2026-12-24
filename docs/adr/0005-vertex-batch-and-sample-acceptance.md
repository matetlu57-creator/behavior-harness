# ADR 0005：批量素材、人工样本验收与 Vertex Batch

日期：2026-10-29。

状态：批次管理、异步传输协议与 LangGraph 合成素材离线链已实现。真实云端提交保持关闭，未获得真实 Batch + AGENTIC 组合的实测回执。

## 目标与约束

用户新增批量上传和分析，要求先提供样本结果，由用户人工确认识别效果后，再启动大规模分析；批量模型推理采用 Google 的 Batch 优惠路线。此前“先离线测试、暂不调用云端”的限制继续生效。增加功能不视为已批准上传整批实验材料或付费。

复用 ADR 0004 的唯一 LangGraph 编排。React 页面负责素材配对、需求和确认；FastAPI 负责验证和计划；SQLite 保存不可变业务收据；FFmpeg 负责本地视频操作。不给每种行为、每个视频再安装另一套 Agent、任务平台或向量记忆服务。

## 已核实的供应商事实

- Google 官方把 Gemini 3.8 Flash 列为支持 Batch inference 的模型。其模型页也列出多模态视频、函数调用和 agentic video 能力；分别支持这些能力，不能直接证明当前 v1beta1/AGENTIC/工具续接与 Batch 的组合已验收。[模型说明](https://docs.cloud.google.com/gemini-enterprise-agent-platform/models/gemini/3-8-flash)。
- Batch 是异步模型计费路径，官方说明相较实时推理约有 50% 折扣；可排队最多 72 小时，开始运行后通常在 24 小时内处理，多阶段依赖可能需要多轮等待。单作业最多 200,000 行，GCS JSONL 输入最多 1 GB。存储、网络、促销和欢迎赠金不能由这些数字推断。[Batch 文档](https://docs.cloud.google.com/vertex-ai/generative-ai/docs/multimodal/batch-prediction-gemini)。
- Vertex 使用私有 GCS 上的 JSONL，每行 `{"request": {...}}`，模型请求可以引用 `gs://` 视频。输出通过 `request`、`response`、`status` 表示各行结果。不能套用 Gemini Developer Files API 或别家 `custom_id` 的协议。[输入输出和作业接口](https://docs.cloud.google.com/vertex-ai/generative-ai/docs/multimodal/batch-prediction-from-cloud-storage)。
- 本地预算信息使用 global 未计促销或赠金的保守标价：Batch 输入每百万 token $0.75、输出 $3.75，对照普通按量 $1.50/$7.50。当前活动实际账单可能不同；本轮没有产生模型费用。[价格表](https://cloud.google.com/model-garden/pricing)。

核查日期为本记录日期。实际运行前仍须核对账户、可用位置、模型、价格和赠金适用性。

## 决定

1. 一个批次包含多个独立输入记录。每个子目录恰好对应一个原视频、tracks.json、metadata.json，可附 annotation.json。前端批量选目录，逐组复用现有上传 API，不把同名 JSON 合并。保留每组哈希、配对警告与单独失败信息；原输入不覆盖。
2. 公共分析要求对各组生成计划，冻结每组实际帧/秒范围、行为、提示词、图版本、样本集合、最大调用数与估算预算。计划冻结后需要调整时，复用素材创建新批次；不复制大视频，不继承旧审批。
3. 每组仍使用现有真实 StateGraph。模型节点在固定 operation 上 `interrupt` 等待 Batch 回执。传输队列只汇总同一轮、同一阶段已就绪的请求，不决定下一业务节点；条件分支、补证、身份失效和人工节点仍由 LangGraph 路由。
4. 先统一处理多个视频的身份提案，再处理就绪的独立复核、行为识别、精查或工具续接。每个证据范围的身份结果供该范围所有目标行为共享，不为每个行为重复修复身份。首版本机每个 Batch 作业最多 100 行、50 MB，保持一个分析 worker；这比供应商上限保守。
5. 不以输出顺序匹配请求。保存完整请求与原生 parts，按回显请求的规范化指纹对应持久操作；只忽略供应商增加的可选 null 值。未知、重复、篡改行拒绝整份导入；明确失败行和缺失行分别保留失败、未知，不当作行为阴性，不自动重试或切换实时 API。
6. 只有样本全部完成，用户才可以提交验收决定。决定绑定计划、结果和执行模式。通过后仍需要单独确认剩余素材；已完成样本不再分析。原始样本或其导出文件改变后，不允许沿用原验收扩量。合成素材的软件验收只可放行剩余合成素材，不能放行真实云端分析。
7. 批次停止标记持久化。取消排队和已准备的本地模拟作业，并在逐行执行、结果提交处再次检查；保留已经完成的文件和收据。停止后用新批次重测。

## 实现边界

`graph_planning.py` 提取原有单对话离线计划持久化，供单个和批量任务共用，避免复制提示词冻结和身份契约。`graph_runtime.py` 增加离线异步交换口；既有单素材离线路径保留。`batch_queue.py` 仅允许 `offline_fixture + vertex_batch_fixture_v1`。

`vertex_batch.py` 提供官方 REST 的作业创建、查询、取消适配与 JSONL 编解码，无新依赖、无自动凭据发现、无 HTTP 重试、无 `generateContent` 回退。测试使用 MockTransport。当前生产 API 不构造此客户端；真实素材准备好计划后，提交仍返回 `BATCH_CAPABILITY_PENDING`，不会创建运行或云作业。此离线阶段没有实现并验收真实上传、真实作业轮询、云端结果下载及费用预留/结算，不把协议测试称为云端接通。

后续真实传输必须先通过小样本组合兼容测试；绑定确切项目、模型/API/媒体配置、私有桶、对象 generation、作业名称、终态和下载哈希；在每轮创建前持久化调用/预算预留。创建超时或回执未知时保留预留并核对原作业，禁止重发。赠金和云账单不能由应用侧估算保证。

## 验证

离线验收详见[批处理操作与验收](../BATCH_PROCESSING_20261029.md)。覆盖目录分组、两组样本合并请求、真实 LangGraph 暂停恢复、原生上下文、乱序回显、失败/缺失/重复、已保存输出复用、取消时点、样本人工门控、版本/文件变化拒绝扩量及四文件导出。软件通过不能替代小鼠行为、身份或裁剪准确率验收。

# ID 专项测试

本次只测试已登记真实素材的局部身份修正，停止在身份提交处。执行契约为 `langgraph_identity_probe_v1`；现有离线图、旧手写分阶段执行器和批量分发器均不被改为真实调用。

执行顺序由实际 LangGraph `StateGraph` 管理：精确计划确认 → 上传已准备的派生证据 → 身份提案 → 全新上下文独立复核 → 程序校验和局部版本保存。检查点保存在 `data/identity-probe-checkpoints.sqlite`，逐次上传、请求、响应、预算与用量继续使用 `harness_calls`。本测试不调用旧执行器的阶段循环。

系统提示词冻结自页面已保存的 LangGraph 配置。行为专用说明属于后续行为节点，本次不发送行为任务。每次生成的完整实际请求仍保存到 `data/harness_context/<run_id>/<call_id>/request.json`。

调用上限为两次：一次身份提案和一次独立复核；不包含函数续接或补证轮次。视频保留 `v1beta1/AGENTIC`；不确定、提案不完整或复核不接受即停止。未知付费请求保留预留，不自动重发。估算预算使用现有保守标价，不预先扣减欢迎赠金或优惠；存储、网络和动态单次超出预留的费用不能视为账单硬上限。

本次本地准备目录：`artifacts/identity_test/20261030_v1/`。它包含当前快照、原始局部轨迹、观测单元、派生视频收据、提示词预览和登记后的冻结计划。真实模型运行需用户另行确认本次文件、0–20 秒范围、最多两次生成和 1.00 美元模型估算预算。该确认尚未发生时，运行状态为 `awaiting_confirmation`，不会进入默认 worker 队列。

入口命令（必须在获得与冻结计划匹配的明确授权后执行 `run`）：

```powershell
.venv/Scripts/python.exe scripts/probe_identity.py register artifacts/identity_test/20261030_v1
.venv/Scripts/python.exe scripts/probe_identity.py run <run_id> --authorization-sha256 <已确认计划的哈希>
```

登记操作只做一次，重复登记不会创建可重派的副本。已运行、失败或未知的同一测试不接受 `run` 重跑。重新测试需要独立版本和新的明确授权。

本轮实际遇到的预检中断另有受限恢复入口：`--resume-pre-dispatch` 只接受尚无任何生成派发、同一请求仍为 `token_counted` 且检查点停在身份提案的 `TOKEN_LIMIT` 错误，复用已上传媒体及相同请求/计数。`--diagnose-rejection` 仅对已知 HTTP400、仍有原授权调用余额的情况显式启用；它创建新的调用收据并消耗原上限，不重新上传。两者都不能续跑未知请求，也不能越过调用上限。

只有两阶段都通过时才保存 `identity.json`、`tracks.corrected.json`、`proposal.json`、`review.json`。修正版保留每个原始检测框、七个关键点和置信度，另外记录 `visual_track_id`、`observation_id`、`local_mouse_id`、`identity_status`；`track_id` 写入局部 ID。原始输入文件不被改写。本次没有行为片段或行为四文件包。

程序校验只证明完整观测覆盖、同帧主身份唯一、引用和版本匹配。独立 AI 复核仍不等于人工验收或生物学身份真值。

验证包括真实本地媒体处理和实际 LangGraph 执行，Google 边界使用模拟传输，覆盖精确确认、证据改变、独立复核、ID 切换修正版、复核拒绝、未知结果和预算停止；这些测试通过不能视为真实视频 ID 准确率通过。

## 真实调用结果与兼容复测

用户随后批准 v1 的 0–20 秒、最多两次生成及 1.00 美元模型估算预算。真实执行的结果如下：

- 私有桶归属校验、一次派生视频上传和 token 预检成功；媒体仍是已核验的 600 帧、30 FPS。
- 修复了初始化顺序错误：必须先打开生产 HTTP 客户端，才能设置 StageSession 的 300 秒读取等待时间。生产适配器回归用 `httpx.MockTransport` 覆盖该顺序。
- 静态 8 FPS 预检返回 297,716 token，暴露原 200,000 本地上限与模型 1,048,576 上下文不符。已保留输出额度并改为模型上下文限制，保守标价、预算与调用上限不变。一次预留为 0.6096168 美元，不能保证旧 1 美元足够完成两阶段。
- 实际两次 `generateContent` 都返回 HTTP400 `INVALID_ARGUMENT`。没有成功模型响应、身份提案、独立复核或修正轨迹。两次预留均已释放，模型费按已知 HTTP拒绝暂估为 0，云账单没有核验；存储和网络另计。
- 第一条错误只有状态码；第二条通过仅对生成错误启用的响应钩子保存了脱敏正文，服务端仍只给出通用 `Request contains an invalid argument.`。错误正文不会包含发送的 Authorization 令牌，回归测试验证令牌脱敏。
- 只读 Cloud Logging 查询没有找到本次错误条目。带完整生成配置的 STATIC 与 AGENTIC `countTokens` 诊断均为 HTTP200。这不等同生成请求兼容性通过。

v1 真实收据：`artifacts/identity_test/20261030_v1/live_test_receipt.json`。原请求、错误及运行账本均保留，没有第三条生成派发。

现有证据尚不能确认 HTTP400 的唯一根因。根据 [官方结构化输出限制](https://docs.cloud.google.com/gemini-enterprise-agent-platform/models/capabilities/control-generated-output)，较大数组限制等约束可能使有效 Schema 返回 400。v2 因此去除供应商解码 Schema 中的数组/数值边界，只保留类型、必需字段、枚举、可空性和对象结构；本地 Pydantic 的全部数量及数值限制继续生效。新 ID 计划冻结两阶段的具体 Schema，实际载荷从快照读取，避免配置在确认后漂移。这是尚需真实生成验证的兼容方案，不是已证实的云端根因修复。

v2 目录为 `artifacts/identity_test/20261030_v2/`：素材、轨迹与系统提示词不变，新增最多两次生成、拟定模型估算预算 1.50 美元，仍只运行 ID 专项。该版本等待另行确认；不能借用已耗尽的 v1 次数。

## v2 授权后的真实结果

用户随后批准 v2。实际执行 1 次生成，成功收到并保存 HTTP200 模型响应；原生视频工具用量中包含 1,320 VIDEO token。该样本没有再次出现 v1 的 HTTP400，但这不证明所有请求组合的兼容性。

该响应仍不能提交为身份结果：

- `finishReason=MAX_TOKENS`，JSON 在第 91 个分段中途截断。只能从前缀恢复 90 个完整分段用于诊断，不能拼造缺失内容。
- 在这些完整分段内，程序发现 163 个同帧/同局部ID的主观测冲突组。例如源帧105中，`u0000`（原视觉ID1）与 `u0027`（原视觉ID29）被同时赋为局部ID1；两处检测框位于不同位置。诊断图及原始框坐标保存在 v2 目录。
- 模型文本中的 `decision=resolved` 没有被程序接受。没有独立AI复核、身份提交或修正轨迹导出；原始数据不改写。

保守模型费用估算为 0.981996 美元：`(285715 + 287099) × 1.5 / 1e6 + 16370 × 7.5 / 1e6`。`toolUsePromptTokenCount` 包含了再次装入的大量文本；不能只按初始 prompt 或再次叠加 totalTokenCount 计价。该次金额超过原 0.6095736 美元预留，因此停止后续调用；没有超过 1.50 美元总预算。剩余一次生成没有使用，费用没有假定赠金/促销抵扣，云账单仍未核验，存储与网络另计。

针对已观察到的问题，后续新登记的 ID 计划默认冻结以下参数；旧计划不重写：

- `context_encoding=compact_facts_v1`：轨迹只发送一份，`kinematic_context_json` 使用当前请求内引用，JSON紧凑编码。真实载荷由345,087字节减至200,159字节，减少42.00%；解开引用后全部事实逐项相等，全部观测成员、轨迹采样和系统提示词保留。
- `max_output_tokens=16384`：扩大单阶段输出额度。历史未设此字段的运行仍使用8192。
- `reservation_policy=agentic_two_pass_v1`：按两次输入/输出额度加20%余量估算预留，覆盖本次实际见到的原生视频文本重载。它是基于实测校准的估算，不能充当动态用量上界；超出仍停止，不自动续发。

未再派发云端请求来验证这些本地改进，也没有自动新增付费计划。`offline_optimization_preview/` 只是无损对照与配置预览，不是再次识别结果。当前实测结论为：视频输入链路能够返回模型响应，ID提案的完整性与身份一致性仍未达到验收要求，不能进入行为识别或批量分析。

[Google视频处理文档](https://docs.cloud.google.com/gemini-enterprise-agent-platform/models/capabilities/video-understanding)对短片和需要均匀逐帧处理的场景建议静态处理，并提醒精细运动分析考虑更高FPS。因此，后续应把视频处理模式与身份一致性分开验证；本轮按用户授权保持AGENTIC，没有自行切换模式。

官方依据：[Gemini 3.8 Flash 模型限制](https://docs.cloud.google.com/gemini-enterprise-agent-platform/models/gemini/3-8-flash)；[模型价格](https://cloud.google.com/model-garden/pricing)。模型使用单一已固定的 Flash 型号，200K 前后同档计价；保守预算仍按未假定赠金/促销的标价计算。

## v3 STATIC 与明确取消总预算

用户随后明确授权重新进行同一范围的 AI ID 修正，采用 STATIC，取消此次总预算。新版本不改写 v1/v2 的冻结计划。提案与独立复核均使用 `v1beta1/STATIC`，显式 `videoMetadata.fps=24`；Google API 的有效 FPS 范围为 `(0,24]`。20秒对应约480个采样时刻，不等于全部600个30FPS源帧都被模型检查。原始轨迹仍保留全部观测。

新冻结快照以 `budget_usd=null`、`budget_policy=unbounded_user_authorized` 表示用户明确取消总费用上限，不伪造一个极大数字。调用前依然计数及登记预留，响应后依然按真实 usage 结算；已知费用超过估算预留不会触发此次预算暂停。用量未知、请求结果未知、程序身份校验失败、独立复核不通过仍停止；最多两次生成，不能无限重试。普通页面任务及历史有预算任务继续保留原来的预算规则。

实际载荷此前硬编码 AGENTIC，现改为读取冻结的 provider profile，并在 STATIC 时写入实际采样率；预检与生成使用同一 STATIC 采样率。保留 v2 简化供应商 Schema 及全部本地约束，输出上限为32768，以减少已观察到的长提案截断风险；这不保证模型一定完整或身份正确。当前已发布提示词保持原文。

HTTP400 的可核验结论仍是“原请求两次返回 INVALID_ARGUMENT，简化 Schema 后同素材请求返回200”。官方明确指出大数组/数值约束可使 Schema 触发400；这支持 Schema 复杂度为主要嫌疑，但没有服务端字段级诊断，不能证明它是唯一根因。STATIC 测试验证新配置是否兼容，不能作为身份准确率证明。结果以 `artifacts/identity_test/20261030_v3_static/` 的真实收据为准。

v3 实际已执行一次生成，HTTP200、`finishReason=STOP`，输出为完整JSON。STATIC预检190082 token；实际prompt184251（VIDEO31680、TEXT152571），output12586，按标价估算模型费0.3707715美元。费用已结算、剩余预留为0；未因总预算或单次预留停止。

提案完整覆盖116单元/4888观测，但全部状态都是`unknown`，`decision=unresolved`。无任何被分配的局部ID，因此“没有同帧主身份冲突”不能作为身份质量通过证据。模型给出的密集交叉/遮挡理由是模型声明，不是已证实的视频不可修复结论。程序按未决门控停止，第二次独立复核没有执行，没有提交身份或导出修正轨迹；没有行为/批量分析。原始三文件哈希再次核对一致，当前页面的已发布提示词未改写。

本次完整质量门通过441项pytest（失败/错误/跳过均为0）、Ruff格式与静态检查、前端格式、TypeScript和Vite构建；针对本次变更的27项检查通过，独立审查无阻塞。软件及API兼容验证通过，AI身份修复未通过，二者必须分开记录。

最终本地验证：`.venv/Scripts/python.exe scripts/run_quality.py --ci` 全部 PASS；pytest 共 434 项，失败/错误/跳过均为 0，另完成独立代码与账本审查。原视频和两个 JSON 重新计算的 SHA-256 与登记值一致。上述结果是软件质量证据，不改变 v1 实际云端测试失败的结论。已在没有活动任务的情况下重启本项目拥有的 API 和唯一 worker，页面地址仍为 `http://127.0.0.1:5173/`。

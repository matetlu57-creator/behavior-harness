# 0009 Flash SDK 应用智能体与服务端会话

日期：2026-11-01。状态：本地实现、离线供应商协议验收；新 SDK 组合尚未真实云端验收。

## 需求与决策

用户要求保留 Argon 结果、新运行改回 Gemini 3.8 Flash，并让应用内智能体自动执行，不依赖 Codex/GPT 逐轮发指令。继续使用 LangGraph 作为唯一业务编排器，复用 FastAPI、一个分析 worker、SQLite 检查点与 FFmpeg。新增官方 `google-genai==2.34.0` 传输层及 `google_sdk_interactions_v1` 新计划入口，不叠加 ADK 或第二套智能体调度器。

模型统一为 `gemini-3.8-flash`：整片动态理解、八类发现、精查、摘要和导出工具决策全部使用同一基座。程序负责实际工具执行、结构/来源核验及人审门，不用数值轨迹分类行为，不新增身份修复。不存在应用运行时 OpenAI/GPT 调用；Codex仅用于开发和支持。

已发布配置 v13 仅从 v12 改变选中的模型字段。两套用户提示词正文、v12 和既有运行快照均保留。旧计划继续使用其原供应商协议和费用策略，不自动迁移到 SDK。

用户随后要求真实运行期间由Gemini处理故障、Codex不得人工修复续跑。v14在Flash的可编辑工具提示词追加故障与交付回执说明，八类定义、裁剪正文及持续时长均不改写。真实测试开始前冻结源码与配置；开始后Codex只读监控、统计和汇报。

## 文件与接口

页面的预览入口从当前已登记三文件和发布配置生成不可变计划，冻结源哈希、全片范围、八类、提示词/图 SHA、Cloud 项目、价格、预算及恢复策略。API不重编码视频、不构造供应商、不付费。用户明确确认后，复用现有 `analysis_runs` 队列，由唯一 worker 准备证据并运行同一 StateGraph。

完整视频只移除音轨，视频流复制、无 ID 叠层、不按时间切块。通过现有私有 GCS 可续传上传为一个对象，SDK 使用 `gs://` 和 AGENTIC 输入。Gemini可调用登记 JSON 的按帧/时点和元信息工具对应 ID；检测框、关键点及速度不成为程序行为判据。源文件只读，行为片段按已精查边界另行裁剪。

用户给出的 [文件输入方式](https://ai.google.dev/gemini-api/docs/file-input-methods?hl=zh-cn) 同时列出内联、Files API、GCS 注册和 URL。现有选择是 Agent Platform + 私有 GCS，因此直接引用 GCS，沿用本机 ADC，不新增 Developer API Key、服务代理授权或 Files API 注册。SDK调用仍指向 `aiplatform.googleapis.com`，名称变更不改变这项服务标识。

新接口：

2026-11-01增量：SDK预览可选`reuse_upload_call_id`，绑定同一三文件哈希、全片帧段、原画面及云项目的已核验上传。冻结已有本机证据回执及其哈希，派发时复核本机内容和云对象MD5后直接使用旧`gs://`，不重新上传或转码。省略此字段保持原上传流程；这是输入证据复用，不复用旧模型会话、授权或结果。

- `POST /conversations/{id}/autonomous-agent/preview`：仅冻结预览。
- `POST /conversations/{id}/autonomous-agent/confirm`：按预览 SHA 明确确认并排队。
- `POST /conversations/{id}/runs/{run_id}/autonomous-agent/continue-gate`：只确认当前自定义 `human_review` 节点，不能代替逐片审核。

所有接口均在 `/api/v1` 下。旧离线图入口仍只接受合成夹具。新入口不会自动解除旧同源未知请求锁，也不会启动批量。

对已存在未知调用的同一视频，可另行准备 `independent_retest` 预览，精确冻结原call/request/source/range及新plan/model/graph。只有用户另行确认重复费用风险且当前全部锁与冻结列表逐值一致，才允许这一份新计划；原未知行、预留和费用状态保持，任何新出现的未知调用不在许可内。这是新的独立测试，不是重发或结算旧请求。

## SDK 与原生上下文

使用公开 `genai.Client(enterprise=True, project=..., location='global')`，复用现有已认证 HTTPX 客户端、认证刷新、错误回执和分项超时。SDK包装层使用公开 raw-response 接口保存完整 JSON 和 usage，避免已知类型模型丢掉新增字段。

新会话先发送视频和当前任务；续接使用 `previous_interaction_id`，只发送新增用户内容或带原 `call_id` 的 `function_result`。服务端会话引用绑定 run、授权 SHA 和输入哈希，不能把旧 REST 原生历史或其他任务会话接入新计划。完整请求、服务端响应及其 SHA 在服务器逐调用保存。

SDK 2.34.0 的两处行为已用真实 SDK + MockTransport 验证：

1. `HttpRetryOptions(attempts=1)` 不能单独关闭 Interactions 重试；另用公开 `interactions.sdk_configuration.retry_config.strategy='none'`。count/create/get 的 400、429、503、连接和读取超时均为单次发送。
2. `background=True` 不允许搭配 `automatic_continuation=False`。后台模式公开文档说明跳过客户端续接循环，故后台省略该参数，前台显式关闭。离线验证 queued 和 requires_continuation 均只发一个 POST。服务器在同一 interaction 内的视频处理用量仍可能动态增长，不能把一个 POST 等同一次内部取帧。

后台 create 返回 ID 后立即保存，再用 GET 查询同一 ID。轮询断开或进程重启可只读取回这个已知 interaction；没有拿到并保存 ID 的未知 create 不自动重发。每个新 create 都先走应用账本预留、派发和 usage 结算；GET 恢复不新建付费调用行。

## 缓存、压缩与恢复

隐式缓存由 Google处理，实际缓存 token 原样记入回执；未报告的 SDK 缓存用量保留未知，不能写成已确认零缓存。服务端会话不是免费上下文，也不保证缓存命中。本轮没有创建另收费的显式缓存；显式缓存的创建、TTL费用和AGENTIC组合需要独立确认和供应商实测。

保留既有 Gemini 摘要节点。达到冻结字节容量的60%，或估计原生上下文达到700,000 token时，在完整回执边界由同一 Flash生成摘要。优先用 `initial_input_tokens + output + thought` 估计上下文；没有 initial_input 字段时用总输入作保守上界，可能提前压缩。全表、覆盖游标、初始理解来源及工具回执仍由服务器保留；摘要后用同一视频和绑定摘要开启新服务端会话。摘要不是原生内部状态的无损压缩。

`known_safe_v1` 在页面明确列出并进入确认范围：

- 未派发的预检：同一请求、检查点和调用行最多恢复2次。
- 已知429：原目标最多重试1次，至少等待60秒并遵守Retry-After，新尝试单独记账；400、权限和配置错误停止。
- 已结算但 JSON/grounding 无效：把拒绝原因交给同一 Flash，在相同节点操作内最多纠正2次；旧响应保留，不接受未通过本地核验的结果。
- 已知 interaction ID 的恢复只 GET；未知 create 或不完整 usage 保留锁和费用未知，不重新生成。
- `gemini_tools_v1`把工具的OSError/损坏ZIP转为脱敏结构化回执交回同一Gemini。程序输出审核失败至多两次回到原导出模型节点，Gemini调用已有幂等工具核验/重试，所有失败和新工具调用独立留痕。模型可调用 `report_run_failure`提交诊断并结束图；无法用受限工具修复的已登记损坏包、磁盘和权限问题必须报告停止，不静默重写产物或给模型源码修改权限。
- 人工节点、逐片审核、取消及范围/预算限制仍由程序执行，模型不能修改源码、执行任意命令、放大范围、通过人审或发布训练集。

没有固定总生成次数上限；完成条件仍是八类检索进度和全部候选精查完成。单响应容量、上下文容量及无效输出纠正次数不是任务总生成配额。`requires_continuation` 长解码本轮不接续，保留响应/用量并停止；不能据此声称支持 Argon 的超64K长解码，更不能切换模型。

## 费用与验收

逐次保存实际原始 usage 和兼容标准化字段，估算输入、输出/思考和工具输入费用，不能重复叠加 total_tokens。当前价格估算仍按冻结普通标价、不扣缓存、促销或赠金；是保守模型估算，非 Cloud Billing 已出账、实际扣款或赠金余额。存储和网络另计。

Argon上一轮结果及费用账本保持。该轮65个成功响应均返回 Argon版本，Google云监控独立核到65个200、2个400和1个429，与68条生成记录匹配；66.596056美元是原冻结标价估算，未核实账单。此核查没有再次生成。

本轮用实际 LangGraph/SQLite/FFmpeg/ZIP 和真实安装的SDK、模拟Google传输验证：页面确认仅排队、Flash-only请求、原画面单文件、工具配对、导出和人审停点、JSON纠正、预检与重启恢复、429冷却、已知ID仅GET、未知create停止。模拟供应商不具有小鼠视觉识别能力，不能证明八类召回率、裁剪边界正确或正式新SDK请求一定被Google接受。

官方资料：[SDK](https://googleapis.github.io/python-genai/)、[Cloud Interactions](https://docs.cloud.google.com/gemini-enterprise-agent-platform/reference/models/interactions-api)、[Flash模型卡](https://docs.cloud.google.com/gemini-enterprise-agent-platform/models/gemini/3-8-flash)、[Google价格](https://cloud.google.com/gemini-enterprise-agent-platform/generative-ai/pricing)。

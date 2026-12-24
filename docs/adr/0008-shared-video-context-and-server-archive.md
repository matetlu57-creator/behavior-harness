# 0008 共享视频上下文、模型摘要和服务器整包交付

日期：2026-10-31。状态：本地实现与离线验收；新增组合尚未经过真实 Vertex 验收。

用户要求完整搜索八类行为，识别与裁剪以首次 Gemini 动态浏览得到的上下文为来源；上下文过长时压缩；由 Gemini 调用工具将结果先存服务器、审核后整包下载。追逐新标准为视觉上快速运动与连续定向追随同时成立。

## 决策

保留 LangGraph 唯一业务编排器、现有 GenerateContent 原生协议适配、FastAPI/SQLite、FFmpeg。新增可选 `shared_video_summary_v1` / `gemini_tools_archive_v1`，只影响新冻结计划。用户仍可在页面编辑初始理解、摘要、交付和逐行为提示词，指定合法图并确认运行；旧任务、原始素材、费用未知预留及人审决定保持。

合法主图：准备登记文件 → `video_understand` → `behavior_detect`（按连续时间页检索全部八类）→ `event_refine`（逐批复核全部候选）→ `export_files`（模型调用暂存工具）→ `output_audit` → `deliver_archive`（模型调用审核清单、最终打包工具）→ 人工逐片复核 → 生成审核版本。无候选分支保留八类覆盖记录并交付空结果清单。工具循环与摘要节点均由 StateGraph 路由，未新增调度状态机。

初始整片理解单独生成并按输入/证据/响应来源计算摘要。后续阶段持续携带完整原生 Content 边界、签名及 opaque 视频状态，保持系统提示词稳定，以用户部分的 `current_stage` 指定当前动作。每次后续结构化结果须引用初始理解 SHA，候选/边界仍需原视频证据，JSON 仅用于 Gemini 的 ID/时间/框对应。程序不实现行为判定或自动身份关联。

达到冻结上下文字节容量的 60% 时，在完整模型响应或工具结果保存后的边界进入 `__context_compress`。Gemini 返回绑定初始理解与当前检查点的摘要；原生历史内容寻址归档，候选全表/精查游标/覆盖及工具回执不经摘要改写。然后用同一原视频、初始理解、模型摘要与确定性进度开始新原生会话。摘要是衍生叙述，不能表示原生视频内部状态已无损压缩。未知请求没有完整响应，不能走压缩或自动重发。

`stage_behavior_exports({})` 只在导出阶段接受，使用服务器已有精查集合，按模型明确边界调用既有四文件工具。`audit_run_exports({version: draft})` 返回稳定清单 SHA 和样本数，完整清单留服务器；`finalize_run_archive` 使用该 SHA 原子生成 ZIP64、CRC/哈希及不可变回执。模型没有任意路径、shell、文件发布或人工确认权限。每个片段目录仅四文件，清单、审核、来源上下文和费用快照位于包外层。模型返回句柄，不生成二进制视频/ZIP或逐帧重写轨迹。

浏览器直接 GET，服务器 `FileResponse` 流式发送，支持 HEAD、Range/If-Range 和 SHA ETag。不会先把整包读入网页 Blob；已就绪压缩包不依赖后续模型请求成功，结构化参数错误不会删除它。新策略取消旧 3000 帧自动拆片，明确裁剪边界受授权源范围约束；旧策略及手动导出保留原限制。

## 为什么暂不换 Interactions

Google 官方文档支持 Interactions 的服务器历史 ID、后台生成及 GET 取回，但目前是 Preview；Vertex 参考与 SDK 的 agentic 视频/结构化输出字段仍有差异，SDK 还存在隐式多 hop 和重连行为。用户当前问题可在现有单一适配层修复，故不引入第二套协议迁移。未来若需要服务器生成资源 ID 的恢复能力，应另冻结协议/保存期限/逐次费用语义并真实验证。当前 GenerateContent 没有生成资源 ID，读流断开后仍可能费用未知。

官方资料：

- [Vertex 视频理解与原生上下文](https://docs.cloud.google.com/gemini-enterprise-agent-platform/models/capabilities/video-understanding)
- [Interactions REST](https://docs.cloud.google.com/gemini-enterprise-agent-platform/reference/models/interactions-api)
- [官方 SDK 续接约束](https://github.com/googleapis/python-genai/blob/main/google/genai/_interactions_continuation.py)

## 验收边界

离线用实际 LangGraph、SQLite、FFmpeg、ZIP64 与 ASGI 路由验证，不使用真实小鼠画面判定行为。覆盖超过旧固定调用上限、跨阶段原生消息、模型摘要前后的来源/候选/游标、非法工具参数、未审核/错误集合打包拦截、完整包成员、断点传输以及模型未知后已有整包仍可下载。费用快照标明截至打包时刻，后续模型确认轮费用继续记入实时账本。

这些证据验证软件流程，不能证明 Gemini 快速追逐判断正确、八类都存在、裁剪生物学边界正确或没有漏检。批量生产仍需真实样本及用户逐片确认。此次修复不自动恢复第29次费用未知请求，也不改写旧候选以套用新速度条件。

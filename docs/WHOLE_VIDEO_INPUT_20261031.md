# 整视频输入、动态理解与裁剪去重

**当前职责与输入更正（2026-10-31）**：用户要求harness提供文件与工具，由Gemini完成视频理解、读取JSON对应目标ID、行为识别与边界判断。新配置使用`evidence_style: original_pixels`（原画面仅去音，视频流复制，不叠ID）和`json_access: gemini_tools_v1`。模型可用`read_source_metadata`、`read_tracks`和`read_tracks_at_times`读取已登记的JSON；时点批量查询默认只返回原始ID和框，按需包括关键点，以控制上下文。harness仅做数据读取、编排、确定性裁剪与输出审核，不做本地目标关联或行为推断。以下带ID整片路径作为v8历史兼容保留，不能作为新配置的默认输入描述。当前真实传输保持暂停。

本增量按用户要求采用一次上传的完整视频证据：Vertex AI + 现有私有 Cloud Storage，保持纯视觉分析及原始 visual track_id，不重新修复身份。网络字节分块不等于按时间切割视频。

## 已核对的官方能力

- Gemini Developer API 的 [Files API](https://ai.google.dev/gemini-api/docs/files) 支持单文件 2 GB、项目总量 20 GB、保存 48 小时。这是另一条 API 路线，不能把它的上传接口或额度直接套在 Vertex 上。
- [Vertex 视频理解](https://docs.cloud.google.com/gemini-enterprise-agent-platform/models/capabilities/video-understanding) 支持私有 GCS 文件 URI；v1beta1 的视频 part 可使用 `mediaProcessing: AGENTIC`。动态浏览按任务适应性选取证据，不能宣称均匀逐帧检查。
- [Gemini 3.8 Flash 模型页](https://docs.cloud.google.com/gemini-enterprise-agent-platform/models/gemini/3-8-flash) 给出 1,048,576 token 上下文、65,536 输出 token，以及视频时长上限。时长并非输入 token 的保证；仍应执行预检并记录实际 usage。
- [GCS resumable upload](https://docs.cloud.google.com/storage/docs/resumable-uploads) 将一个对象的字节分多次 HTTP 请求传输。8 MiB 为本实现传输块，最后一块可更小；生成请求一直引用同一个 `gs://` 对象。

本机整片证据上限设为 **2 GiB**，是 harness 的本地限制，不是 Vertex 官方文件限额。旧分窗模式的 100 MiB 限制继续保留。GCS 对象容量也不等于模型可接受的媒体上限。

## 实际工作流

上传/登记原视频、tracks.json、metadata.json → 核对来源及视频映射 → 冻结完整范围与提示词、确认运行 → 准备一个静音且带原始视觉 ID 的完整证据 MP4 → 同一个私有 GCS 对象 → AGENTIC 视频理解与行为发现 → 片段边界精查 → 裁剪前冲突核验 → 本地视频和三 JSON → 实际文件审核 → 人工审核 → 发布新的审核版本。

`video_understanding` 是发现阶段同一次生成先返回的结构化摘要，不新增独立付费理解阶段或另一套流程编排器。摘要包括场景、可见对象、时间观察与可见性局限；均为模型待审结论，不是逐帧覆盖证明。精查使用同一完整文件 URI，开始新的阶段上下文；同阶段的工具续接保留完整 opaque/native parts 与签名。文件复用只避免重复上传，不保证后续请求免收视频输入费用。

启用 `evidence_mode: whole_video_v1` 时只接受全部源帧。局部范围不会被自动扩大。发现及精查各最多 100 项，输出上限 65,536 token；达到候选上限不能声称穷尽收集。现有连续片段导出器的单件 3000 帧上限仍保留，超长事件按来源帧拆为相邻输出，不允许把分离动作拼接凑持续时长。

使用 `streamGenerateContent` 收取完整 JSON 分块数组：保留原始 chunk、按顺序保留 native parts；仅使用终结时或之后的累计 usage，不求和；显式 error、无终结或断流视为结果未知，不自动重试。缺失最终用量保留费用未知。

整片模式的静态 token 预检基线为 1 fps（低帧率源取更小值），只作本地费用预留参考；正式生成仍为 AGENTIC，不固定采样帧率。为保持一次完整文件输入，本模式只开放 `read_task_memory` 应用工具；补看使用 Gemini 同一文件内的原生动态导航，禁止调用会生成新时间切片的 `request_evidence`。分窗旧模式继续保留原补证工具。

## 不重叠规则

`clip_overlap_policy: same_behavior_shared_id_v1` 按冻结的 `export_set_id` 检查整个输出集合，覆盖它的全部分析窗口。新计划默认使用自己的计划 ID 作为集合；需要多个独立 run 组成同一交付时，必须在计划冻结时明确相同集合。历史测试版本分别保留，不能把有意重做的一轮测试误当旧结果的续写。

冲突必须同时满足：源视频 SHA 相同、行为相同、共享任一参与视觉 ID、最终裁剪源帧半开区间相交。比如 `[A,B]` 和 `[A,C]` 会比较；`end == next.start` 允许。最终裁剪包含前后补充画面，不能只比较动作核心。不能为去重而静默缩短、合并或改 ID。

在编码前检查所有计划输出；编码后确认实际帧范围；程序审核从实际 annotation/metadata 重新读取集合；人工修改 ID 的提交在保存决定前检查，生成审核版本前再检查。发生冲突时保留旧文件和可修改的人审断点。参与者不完整只能说明已检查已知 ID，不能宣称完全无重叠；正式接受需人工补齐 ID。

## 验证与外部边界

新增测试使用模拟 HTTP、真实 LangGraph、真实本地 FFmpeg；并将真实 Video Project 22 的完整 17864 帧仅在本机准备为一个证据文件。它们不证明 Google 服务兼容性或行为准确率。

页面保持离线夹具执行限制。没有自动开启云队列或 Batch，也没有把旧窗口授权套用到新整片计划。真实测试需明确整片范围、同一文件、AGENTIC、调用上限、费用策略及旧未知调用可能重复收费的许可；旧未知账本和预留原样保留。最终授权与实际 token/费用由独立回执记录。

Session URL 是上传权限凭据，仅保存在 `data/private/resumable`，不进入模型上下文、公开日志或交付物。中断后再次显式调用同一上传方法会先查询同一会话 offset；没有自动重新创建对象或自动生成重试。

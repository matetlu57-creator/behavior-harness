# 四文件片段、横向工作流与私有文件 URI

2026-10-26 用户要求最终交付三个 JSON 和裁剪后的原视频，提供 E: 上的 Approach 四文件目录作为格式参考；同时要求工作流简洁横向排列。讨论后，用户明确选择 Vertex AI + 私有 Cloud Storage，以优先使用符合条件的 Cloud 赠金。

## 四文件输出

每个不可变片段目录和下载 ZIP 中恰有：`annotation.json`、`metadata.json`、`tracks.json`、`clip.mp4`。审计、索引恢复记录及验收报告保存在外层，不增加第五个包内文件。

目前界面入口为“导出与诊断 → 四文件片段导出”。选择真实素材登记项目、完整输入和 `[开始帧, 结束帧)` 后生成。例如 `[8,16)` 是八帧；输出帧号重置为 0–7，旧格式 annotation/source 的 end 按包含结束帧写入，时间 end 表示结束边界。保留该时段全部检测观测，YOLO 的独立关键点置信度合入七个 `[x,y,confidence]`；关键点顺序按源 metadata 保留，不交换左右耳。

这只是用户手动指定的待复核材料导出，`confidence` / `review_status` 为 `unreviewed`，行为状态为 `not_analyzed`。不继承参考 annotation 的 `certain` 或审核声明，不自动认定生物学身份。参与者可留空并保留未决；角色仅按用户声明记录。旧消费程序的角色映射尚未做独立验收，四文件结构通过不代表完整消费者兼容性。

视频使用原画面进行按帧裁剪，不叠加框、不做空间缩放；当前输出为 H.264 / yuv420p / CRF18，明确不包含音轨。每次最多 3000 帧，每个媒体子进程最多 180 秒，要求可核验的恒定帧率、连续帧、偶数画面尺寸及匹配的源元数据。会完整检查源与输出的帧数和时间戳，变帧率、源时间或帧率冲突均停止，不通过复制/丢帧掩盖问题。大型原视频完整核验可能超时。

源视频、JSON 的哈希在生成前后复核，原始文件不改写。生成目录使用随机 ID 且不覆盖旧结果。数据库新增 `clip_exports` 表（user_version=2），保留旧项目/配置/任务；导出 ZIP 哈希在下载前复核。索引事务失败会保留完整文件并记录可恢复索引，页面提供“恢复登记”，无需重新裁剪；恢复写事务和并发回归确保只有一个请求插入并审计。

提供的参考片段解码为 35 帧、30 FPS、首 PTS 0.033008 秒；metadata 声明约 29.9674597 FPS。因此仅用作格式参考，不声称原时间轴一致，也没有修改参考文件。原始文件哈希及探测结果在 `artifacts/acceptance/export_gcs_ui_20261026/reference_media_probe.json`。

## 简洁横向工作流

默认显示从左到右六步：素材预检 → 身份核验 → 行为判断 → 补证与精查 → 检查与复核 → 四文件输出。点击步骤只显示说明，不触发模型。18 节点图收进默认折叠的“高级节点编辑”；移除缩略图、点阵背景和彩色节点，并使用横向连接。已有竖向布局只在编辑视图中整理，保存/发布后才生成新版本；没有重写既有工作流或草稿。自动分析执行仍未启用。

## Vertex AI + 私有 Cloud Storage

准确渠道名为 `vertex_gcs_file_uri`，不是 Gemini Developer Files API。Gemini 通过 `fileData.fileUri = gs://...` 读取上传对象，无内联视频字节。项目 `example-harness-project`，模型 `gemini-3.8-flash`，Vertex 位置 `global`。新建专用桶 `example-harness-project-mh-video-000000000000` 位于 US-CENTRAL1，STANDARD，统一桶级权限，强制阻止公开访问；没有创建服务账号、修改 IAM 或升级结算。

桶设置对象 age=1 天后具备生命周期删除条件；这是异步清理资格，并非精确 24 小时删除保证。此新临时桶关闭版本控制和软删除保留，云端临时副本删除后不保留恢复副本，本地原件不受影响。创建先持久化唯一桶名和一次性 SQLite 请求记录；未知结果不重新创建。上传必须验证桶与项目及私有配置，使用 `ifGenerationMatch=0`，并核对大小、generation、MD5 和本地 SHA-256。初始受控上传上限 100 MiB。

本机 API 的文件接口状态页只读取本地配置和已保存的独立测试记录，不上传研究视频。核心 REST 传输与独立脚本已经实现和测试；自动身份/行为工作队列仍关闭。httpx 已由开发依赖移入应用依赖，锁文件版本不变。FFmpeg/ffprobe 来自 Gyan Windows essentials 构建，官方校验值匹配，保存在忽略目录 `artifacts/tools/ffmpeg/`，未修改系统 PATH。

## 真实云端验证

仅上传已生成并本机解码验证的六秒红/绿/蓝视频：160×120、4 FPS、24 帧、2941 bytes。没有上传 E: 或 F: 的小鼠视频、轨迹或标注。

第一次上传成功，后续 countTokens 返回 HTTP400，未派发生成。原始失败 JSON 和账本保持不变。一次诊断表明同一 URI 随后可计数，但没有足够证据断定首次400的原因。新增明确的手动续跑操作：只允许此前已上传、计数400、尚无生成/预算预留的同一状态，原子抢占一次资格，GET核验原对象后重新计数并预留预算，绝不重复上传。

续跑只派发了一次生成，HTTP200 / STOP，严格返回 `{"color_order":["red","green","blue"]}`。用量 prompt494、candidate14、thinking74；按当日官方 Vertex 价格估算 $0.0007005，未重复计算 total582。原文件上传总计一次、模型生成总计一次。续跑耗时约14.922秒，包含认证、存储核验、计数与生成，不是纯模型延迟。

模型预算是应用侧估算 $0.02，不包含存储和网络账单，也不证明赠金已抵扣。该色块测试只证明文件传输与读视频链路，不证明短时小鼠行为的采样覆盖、角色识别或科学准确性。

证据：`artifacts/cloud_storage_setup/`、`artifacts/gcs_video_probe_20261026/synthetic_video_gcs_v1.json`（保留的原失败）、`synthetic_video_gcs_v1_continuation.json`（新成功）、`requests.sqlite3`，以及本机解码 QA。两个回执通过 prior_report_sha256 关联，未知生成仍禁止重试。

## 本地验收

浏览器创建独立合成素材项目，实际提交 `[8,16)` 导出，下载 ZIP 后检查：恰好四个文件、CRC通过、八个JSON帧0–7、八个可解码视频帧、4FPS、零起始时间，逐帧颜色均为所选绿色区间。示例与所有来源哈希在 `artifacts/acceptance/export_gcs_ui_20261026/`，不是小鼠科研结果。

测试还覆盖首/末单帧、全段、两种轨迹格式、VFR及时间冲突、源修改、输出清理、输入跨项目隔离、不可伪造人审状态、ZIP外部修改、数据库失败及并发恢复。质量命令为 `.venv/Scripts/python scripts/run_quality.py --ci`，浏览器验收通过 Codex 本地浏览器完成。

官方参考：[Vertex 视频文件引用](https://docs.cloud.google.com/gemini-enterprise-agent-platform/models/capabilities/video-understanding)、[Cloud Storage bucket insert](https://docs.cloud.google.com/storage/docs/json_api/v1/buckets/insert)、[object insert](https://docs.cloud.google.com/storage/docs/json_api/v1/objects/insert)、[赠金适用范围](https://ai.google.dev/gemini-api/docs/billing?hl=zh-cn)。

# 0002 对话主入口与独立候选分析队列

状态：已实施。用户在2026-10-26确认具体素材前20秒、最多1次生成及0.50美元预算后，受限真实链路验收通过；识别准确率未验收。详见 `../CONVERSATION_ACCEPTANCE_20261026.md`。

此前配置工作台偏离了“上传、对话、分析、返回片段”的产品使用方式。现改为对话主入口，复用本地导入、行为草案、私有文件接口与真实媒体导出原语。

原 `/jobs` 和 worker 明确定义为 mock，现有 GCS 工具只许可 synthetic-probes。它们继续保持原语义。真实对话使用独立表、运行状态机和受用户授权约束的 Vertex 适配器，不借用旧探测收据，也不把人工标签导出冒充模型结果。

源轨迹 ID 不是生物学身份。第一条实际分析路径返回有证据来源的模型候选，允许身份 / 参与者未决；包内状态保持未复核。完整身份修复、逐帧精确行为认定和科学效度仍需独立验收。

模型调用以冻结计划和预算为边界；未知派发不自动重试，保留预留。所有导出在不可变发布前写入模型候选来源与请求 / 响应哈希，继续满足每段三个 JSON 加原画面裁剪视频。

依据 Google 官方视频理解文档，使用 gs:// fileData，视频在文本前，显式 videoMetadata.fps；原件保留在本机。预算按 Gemini 3.8 Flash Global Standard 未折扣标价 input 1.5 / output 7.5 USD per million tokens 预留；页面列出的2026-12-31前减半价格通过后续 credits 提供，不预先假定返还或欢迎赠金。应用估算不是 Cloud 硬账单上限，也不是赠金余额或抵扣证明。来源：

- https://docs.cloud.google.com/gemini-enterprise-agent-platform/models/capabilities/video-understanding
- https://cloud.google.com/gemini-enterprise-agent-platform/generative-ai/pricing

# Gemini 输出校验自修复能力

这项能力由主 Gemini 的原视频会话执行，框架负责检测冲突、提供真实约束和校验修正结果。独立技术诊断分支继续处理服务端/工具协议故障。不会将本机 Codex 的 Skill 文件冒充为 Gemini 已可用的工具。

## tool_policy

【结构化输出校验自修复】
收到validation_feedback时，将其作为框架对上一份输出的校验结果处理。上一份输出已保存在服务器，不因反馈被改写。先读取error_code、message及明确的失败项，针对该问题修正同一任务的输出，不重新猜测整个任务、不把旧输出当作人工确认，也不要求Codex代替你判断视频。
对于ANALYSIS_PROGRESS_INVALID，读取progress_constraints内的expected_start_seconds、target_end_seconds、reported_progress和failed_checks。起点复制精确的expected_start_seconds；若确已处理到视频末尾，终点复制精确target_end_seconds并设has_more=false，不能把595.466666…这样的数值四舍五入成两位小数后宣告完成。若仍有未处理范围，如实填写实际处理终点并设has_more=true，不用调整数字来伪装浏览完成。候选、参与ID、行为边界和coverage保持原样，只修正进度协议；不扩大授权范围或修改行为定义。
使用本次服务端会话及已有视频上下文。若问题需要补证，只调用本阶段实际声明的只读/补证工具，不编造工具或执行任意代码；已明确给出的精确终点和当前游标不需要重复查询。按原JSON Schema返回完整修正结果，不额外输出思维链或自定义字段。修正仍会经过同一校验，未通过则继续根据下一份反馈处理；框架沿用每次节点操作最多两次已结算输出纠正，无法完成时如实保留未决，不绕过审核。

## context_memory

【自修复上下文】
保留当前校验错误、失败输出引用、准确范围/游标、失败项、已尝试的修正及尚未通过的状态。未通过校验的进度与候选不得写成已接受事实；压缩摘要不能把“已返回”升级成“已通过”。修复在原视频会话中续接，原响应、后续纠正响应及各自用量分开保留。

## 工程接线

- `ProgressConflict`从检索页入口提供精确约束，失败前不修改事件、游标或页记录。
- `RealBehaviorRuntime.model`把该错误交给既有`validation_feedback`续接回路，原生SDK会话引用保留；新纠正调用独立记账。
- worker可将已经结算、回执哈希完整、检查点仍停在同一发现节点的历史进度失败交回该回路。复用原响应，不重放原请求。原授权、输入哈希、预算/调用上限及未知请求约束继续生效。
- 旧错误处理器可能在失败后追加一个没有后继节点的最终检查点。此时只选取近期历史中与原响应scope绑定的待执行发现检查点，用LangGraph官方`checkpoint_id`恢复；不修改状态、不从头运行。该节点先复用服务器已保存响应，再交回Gemini。长任务分段后去掉旧checkpoint_id、读取新头部，避免反复从旧点开始。原历史保留。依据[LangGraph检查点恢复](https://docs.langchain.com/oss/python/langgraph/use-time-travel)。
- 技术校验通过不代表行为完整性或准确率已通过人工验收。

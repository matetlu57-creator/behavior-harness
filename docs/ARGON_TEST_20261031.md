# Gemini 4 Argon 整片正式测试

当前结论（2026-11-01）：机器阶段已完成，停在逐片人工审核节点。68次真实生成中65次成功、3次已知HTTP拒绝；65个报告modelVersion的成功响应均为`gemini-4-argon`。66个初始候选经精查保留58、拒绝7、未决1；58个四文件草案已打包并通过全包校验。没有代签人工通过，没有启动批量。

2026-10-31 用户要求：“再把Gemini3.8flash换成Gemini4argon。再正式测试。”本次是同一来源的新模型独立测试，旧未知请求不重发、不结算或清理。

## 冻结范围

- 配置第12版；模型精确ID `gemini-4-argon`，Vertex global / v1beta1 / AGENTIC / streamGenerateContent。
- F:\小鼠\Video Project 22_三文件，原始视频及已登记tracks.json、metadata.json；全片0–595.4667秒，17,864帧。
- 模型输入复用已经核验上传的完整原画面视频流复制文件，仅去音轨，无ID叠层，不预先按时间切割。Gemini使用JSON工具对应ID和时间；harness不实现本地行为判定或目标匹配。
- 八类：站立、理毛、攻击、追逐、扎堆、社会聚集、群体同步运动、群体分散。
- 站立/理毛/攻击/追逐>0.7秒；社会聚集/群体同步运动≥3秒；扎堆/群体分散≥5秒。追逐必须视觉快速且连续定向追随，padding不凑时长。
- 不修ID，不启动Batch，不自动提交人工确认。
- 沿用用户无模型总预算、按任务完成而非固定生成次数续接的选择；逐次记录token/耗时/费用，新未知结果停止、不自动重试。

## 模型与费用绑定

新真实入口要求Argon路由、配置所选基座和完整冻结提示词包一致，拒绝“Argon调用＋Flash策略”或未经本配置发布的正文。Flash旧快照及默认探测配置保持；新计划使用Argon独立提示词与MEDIUM思考级别。

标准Global保守计价采用输入$4、输出及思考$20/百万token；缓存输入参考价$0.20/百万token。本轮保守估算不推测AGENTIC缓存归属、不折算缓存/促销/赠金，完整保留原始usage。官方促销展示价通过credits提供，不能当作已核验账单。输入以prompt+toolUsePrompt计算，输出以candidates+thoughts计算，total不重复计费。存储/网络另计。

旧Flash未知调用74f02cc67c654f1faa6cb26df0602bf3（源帧7950–10950）及aa5f4cd4ef9644a7bdb1fb81faa04353（全片）保持原状。新的模型切换说明逐项绑定全部旧锁指纹、源视频、旧范围、新plan、Argon模型、图和证据hash，仅放行本次独立测试；新Argon未知请求不能使用这些旧说明放行。

## 软件与运行证据

准备和运行证据在`artifacts/v12_argon_live_20261031/`：配置、Argon系统提示词、授权范围、来源hash、旧账本保护快照及实际运行回执。当前运行ID：b5e44ad98ee4487ab0066fe6c04d5b04；对话ID：b1b42601f61843debc4fbec367d75340。

限定回归涵盖真实路由MockTransport、Argon计价/导出来源、两本账未知锁、混用提示词拦截、旧Flash兼容及新未知结果停止。正式机器结果以`latest_attempt.json`所指目录的`result.json`、`token_receipt.json`、`verification.json`和下载包为准；`real/`根目录保留首次尝试回执，不能用其旧失败状态代替最终结果。准备成功、接口预检或软件测试均不证明行为准确率。

模型仍由LangGraph唯一编排，实际文件由受限服务器工具执行。产物先保存、四文件审核后整包，模型不输出二进制视频或重写逐帧轨迹。原生Part、签名、函数调用ID和结果完整归档；后续兼容投射单独记录规则、源请求SHA及原生上下文是否保留。

首次真实调用返回`modelVersion=gemini-4-argon`，调用一次`read_source_metadata`。原始流含四个独立签名Part，但函数调用Part自身无签名，原样续接被Google以HTTP400拒绝；该请求为已知拒绝，预留释放，原账本保留。当时尚无初始视频理解和行为候选，不能把metadata读取描述成已完成视频理解。

兼容路径`vertex_argon_unsigned_tool_fresh_session_v1`只对Argon/v1beta1/AGENTIC中已完整闭合、当前轮函数调用均无签名的情况生效：使用同一原视频、当前应用上下文和已完成工具事实建立新原生会话；既有初始理解、候选、进度及来源hash保留。原生内部视频状态不能保留，回执、页面及导出来源明确标注`native_state_preserved=false`；可能增加读片成本。没有猜测、搬移或伪造签名，没有重复执行工具；正常带签名调用维持原续接。缺失工具结果、ID/名称/顺序不符、未知请求均不走此恢复。压缩后已完成工具细节进入模型摘要，原始历史仍归档。

首次尝试回执保留在`real/`。第一次已知400恢复写入`real/protocol_recovery_v1/`：第3次生成已成功返回并保存初始理解，估算$0.540156。第4次进入behavior_detect时收到另一次已知400 `Invalid thought signature`；原请求完整重放了第3次响应的63个原生Content，其中含6个独立裸签名Part。此时累计已知模型费估算$0.605556，两次400各暂估$0，均非账单核验。

下一项最小兼容修复让Argon先执行unsigned-FC闭合检查与必要的fresh路径，否则复用exact bare-only投射：只移除键恰为`thoughtSignature`的独立空载荷Part以及因此产生的空Content；保留signed text、FC/FR、参数、顺序和其余原生Content边界。6个裸Part是已核对差异；修正后的第5次真实请求及其后续多轮已被Google接受，这是本次协议兼容路径的实测结果，不能据此认定所有签名错误只有这一种原因。先前native=false及应用事实继续保留。

completion-driven的显式known400恢复现在逐个绑定已经结算为已知拒绝的paid_call_id、原图请求SHA及新的operation；不同拒绝可分别纠正，同一拒绝不能重复消费恢复，未知或取消仍阻断。旧bounded快照保留原调用上限。旧timestamp-only恢复记录兼容时以请求创建时间区分此前已消费目标与其后新拒绝，并保留原marker及审计。

后续恢复分别写入`real/protocol_recovery_v2/`等独立目录，`latest_attempt.json`指向最新回执。恢复未改变冻结系统提示词、模型、素材或云端范围；使用原正式测试授权，在新请求中逐项记录费用。完整质量门曾得到654 PASS/2 FAIL，失败为新增manifest测试把output_audit时点的2次恢复误比为后续整包阶段的4次；已改为明确检查审核时点，完整门在最终源版本重新运行。

第二次协议修复后，第5次真实生成已成功进入工具交互，后续多次签名工具续接也被Google接受。接着出现一次下一轮token预检网络失败：原paid调用`3625121b17584a33b7e772677579ccb4`为`preparing`、无生成派发标记、无预留，不能将其描述为未知的付费生成。

`resume_model_preflight`在原LangGraph检查点上显式续接同一paid/graph/request，严格检查已保存请求SHA和文件、scope、授权、取消及派发状态；`preparing`重做count，`token_counted`复用count。它保留已经执行的工具及服务器文件，不创建第二次同内容生成。provider初始化先于恢复状态提交，初始化失败不消耗恢复。预检网络错误单独保留原因及耗时，未知付费生成不走此入口。

真实第6次生成已在原paid记录上成功发出，恢复证据位于`real/preflight_recovery_v3/`。该执行使用`source.before-recovery-3.json`冻结的源码；启动后新增的初始化顺序修正只影响未来恢复入口，最终软件验证源码另记为`source.after-init-order-fix.json`，没有改变本轮模型或提示词。

增加已知限流恢复前，完整软件门为684项测试，0失败、0错误、0跳过；repository、Ruff格式与静态检查、前端格式、TypeScript及构建均PASS。独立审查发现的初始化顺序阻断已由先失败再通过的回归关闭。该时点证据在`final-quality.json`、`final-pytest.xml`、`final-quality-summary.json`。

第25次生成完成一次实际上下文压缩，请求正文由930,371字节降至75,459字节，初始视频理解引用保持一致；此处是请求正文大小，不是视频大小。第26次生成收到已知HTTP429 `RESOURCE_EXHAUSTED`，原请求已按已知拒绝结算，费用暂估0美元。completion-driven入口允许对这种已知429显式续接：至少等待本地60秒下限并服从更晚的`Retry-After`，保留原拒绝记录，对完全相同请求/context SHA建立新付费记录；不自动重试、不放行未知结果。60秒是本地策略，不保证Google共享容量恢复。

第四次恢复位于`real/protocol_recovery_v4/`。第27次真实请求被接受并提交全片发现结果：66个候选，其中站立12、理毛14、追逐8、扎堆10、社会聚集15、群体分散7；攻击为未解决，群体同步运动在本次采样证据中无候选。模型报告检查至595.4667秒，不等于逐帧穷尽验证或证明行为不存在。对应的候选CSV及发现摘要在试验根目录，全部为未审核草案，不是正式四文件导出。

最新完整软件门为708项测试，0失败、0错误、0跳过，其他质量命令均PASS。源码与`source.before-recovery-4.json`逐文件SHA一致；证据为`final-rate-limit-quality.json`、`final-rate-limit-pytest.xml`及`final-rate-limit-quality-summary.json`。软件通过不代表真实裁剪和整包已经完成，实时状态以`latest_attempt.json`对应的`status.json`为准。

第46次生成已成功返回后，下一条paid记录`e0f119bb00b94ccbb6727f0e570fb6bf`在countTokens连接阶段发生`ConnectTimeout`：状态`preparing`、无`dispatch_started`、无生成起止时间、预留0。通用TransportError文字含“outcome_unknown”，但账本证据表明未派发付费生成，不能把它当作未知模型结果。采用现有预检恢复入口显式续接同一paid/graph/request，证据在`real/preflight_recovery_v5/`，源码与第4次恢复相同。

在该停点，旧未知run及两本账、既有Argon已完成调用/工具、三个原始文件SHA均经只读复核保持不变；已结算模型保守估算为$47.152992，待预留0。对最近8条精查请求的独立只读核查也证明历史为精确前缀加原生响应和FR，116处历史工具结果与completed账逐值一致，初始root、66候选及全片进度都在实际发送payload中。局部反复补查不是这次核查中可复现的上下文丢失；它的原因和必要性不能由结构校验推出。

第47次原paid续接成功，后续至第50次均完成。下一条`b4c00ff8e2764ceb8bcb5dcd4769458f`再次在countTokens阶段发生约10秒的`ConnectTimeout`，仍无生成派发及预留；当时累计已结算保守估算$50.225232。当前通过同一本地代理的无凭据Google端点探测能完成TLS/HTTP（404根路径响应），但不能由此确定此前网络超时的根因。正式工作流的`set_read_timeout`将建连等待从硬编码10秒调至30秒，模型读等待仍服从已冻结配置、write=120/pool=10均不变，没有重试。默认probe未调用该setter时仍为原设置。

该最小变更先由断言复现10≠30，再通过63项provider、响应截止、传输和预检恢复回归，Ruff检查通过。仅`candidate_provider.py`及对应已有测试发生变化；`source.before-recovery-6.json`冻结167个文件。第六次恢复仍为同一paid/graph/request，证据在`real/preflight_recovery_v6/`。该版源码的完整质量门再次通过：708项测试、0失败/错误/跳过、耗时754.626秒，repository、Ruff、前端格式、TypeScript及构建全PASS；167个冻结文件无漂移。证据在`final-connect-timeout-quality.json`、`final-connect-timeout-pytest.xml`和`final-connect-timeout-quality-summary.json`。这是软件验收，不是行为准确率或正式导出成功的证明。

另核对精查提示词、schema和验证器：逐候选`kept/rejected/unresolved`均合法；顶层`resolved`表示整页处理结果可提交，不要求全部kept。66项纯合成的rejected/unresolved组合可由验证器接受并提交。因此未发现强迫每个候选保留的提示词冲突，但不能由该出口存在推断模型局部补查的原因。

## 重复取证的真实发现及安全修正

后续发现5次完全相同的只读查询`times_seconds=[179.91,180.01]、include_keypoints=false`，仅JSON对象键顺序不同；scope_id、input_revision及evidence_revision均与待续接请求相同。此前未见上下文或工具结果丢失，因此这次新增问题是重复确定性查询没有向模型提供明确的“无新增证据”反馈，不能继续把它笼统描述为精查较慢，也不能由此推断视频中的行为或身份。

使用现有停止派发机制做本次operator修复停点，不关闭HTTP、不取消已发云请求、不修改人工审查：第61次已结算后，第62次在原paid `4db97c9900f74d4882e2256f7fb649d1`的token_counted状态被拦在预留/派发之前，待预留0，累计已知保守模型估算$59.455676。`operator-pause-request.json`及第6次恢复的终态回执保留该停点。这不是新增生成次数上限。

本次operator释放脚本只允许清除本次自有停点标记，要求此后没有新对话动作、没有活动/未知付费生成、原paid仍token_counted且从未派发；不清除用户的新取消。释放本身不发云请求，之后仍须通过已有`resume_model_preflight`的原授权、来源hash、检查点、请求SHA和两本账校验。修正只作用于实际`harness_tools.invoke`路径，同范围只读结果复用并保留完整数据，新增反馈引用原完成回执；不缓存导出/审核等副作用工具，不强制行为结论，不改旧完成行。

该修复仅修改`harness_tools.py`并新增18项单测；先复现两种只读工具重复执行失败，再通过新单测及原生工具续接相邻回归共24项，Ruff和格式检查PASS。对真实工具入口及operator停点释放分别做了只读复核，均未发现实质阻断。`source.before-recovery-7.json`冻结168个源码/测试文件，完整质量门另对该版运行；第7次恢复记录在`real/preflight_recovery_v7/`。首次恢复仍发原token_counted请求，直到下一次相同查询才会生成新反馈，不能把离线PASS当作模型已停止循环的证明。

真实第62次返回后，同参查询命中，原完整数据和反馈进入第63次已派发payload；`repeated-lookup-live-proof.json`绑定该请求SHA及原完成tool ID。第63次随后提交整页66项：kept58、rejected7、unresolved1，进入export_files。保留结果为站立10、理毛14、追逐2、扎堆10、社会聚集15、群体分散7；攻击覆盖仍未决，群体同步运动本次证据未见候选。全部仍待人审。结构化原结果、计数摘要和逐项CSV保存在试验目录，不含thought正文；计数以结构化数组为准，不能使用此前覆盖说明中的文字数量。

第64次由Gemini调用`stage_behavior_exports`，服务器开始四文件落盘，累计已结算保守估算$62.518444。包含重复反馈修正的最终完整软件门为726项测试，0失败/错误/跳过，耗时802.593秒；全部7项质量命令PASS，168个冻结文件无漂移。证据为`final-repeat-feedback-quality.json`、`final-repeat-feedback-pytest.xml`及`final-repeat-feedback-quality-summary.json`。实际整包仍以最新运行回执和最终导出审核为准。

## 最终机器结果与交付核验

- 最终状态`awaiting_confirmation`，机器阶段结束于2026-11-01 00:02:45（北京时间）。保留片段：站立10、理毛14、追逐2、扎堆10、社会聚集15、群体分散7；攻击仍未决，群体同步运动本次证据未见候选。未见不能证明整片不存在该行为。
- 草案整包560,643,430字节（534.7 MiB），58个片段目录，每个目录严格为clip.mp4、annotation.json、metadata.json、tracks.json。ZIP SHA-256：`45a69e29e3bbf6ce5fa76a9a0e31ad61e514455f35f19caa118a442ab00f2be5`。
- `real/preflight_recovery_v7/verification.json`证明：ZIP CRC/归档SHA/每个文件SHA通过；三个JSON帧数及0起始/末帧对齐；全部58段来源为Argon；同源、同类、共享已知ID的重叠冲突0组；三个原始文件及旧未知账本、此前已完成付费/工具行不变。
- 参与ID未完整1段：03:35.7–03:58.3理毛，仍待人工决定。无重叠结论仅针对已知视觉ID，不能外推为生物身份完全核验。所有样本requires_review=true、training_ready=false，没有人工publication。
- 第66/67/68次完成Gemini清单审核、调用整包工具与交付确认；本轮最终模型估算$66.596056，无待结算预留。价格、原始usage及每次请求/响应SHA保留在回执；`model-call-costs.csv`有68行逐次明细及输入/输出标准价估算，`cost-summary.json`为总账。未扣缓存优惠、促销或赠金，云账单未核验，存储/网络另计。旧Flash未知账不混入本轮。
- API已报告prompt 14,992,704、tool prompt 1,437,830、输出43,696、total 16,474,230 tokens。未单独报告的thoughts字段保留null。输入标准价估算$65.722136，输出估算$0.873920；totalTokenCount没有再次计费。
- 到机器阶段结束的墙钟耗时4小时18分32秒（含排障与恢复）；各次实际执行累计3小时15分50秒（不含停点间修复）；生成请求累计1小时48分46秒。这是包含排障和重复取证的单轮记录，不能当作稳定的批量单视频基准。
- 后续本地部署检查发现启动器仍硬编码旧workflow版本而误报Not ready；只修改`scripts/manage.py`复用SUPPORTED_VERSIONS并核对LangGraph引擎/两处版本一致。先复现3 FAIL/5 PASS，再8项针对性回归全PASS，Ruff及repository校验通过。运行时168文件与source7一致；启动器和其新测试单独记录于`source.after-launcher-fix.json`，没有重新派发云分析。
- 项目控制器完成本地API/worker重载，实际健康检查Ready。`download-smoke.json`记录下载GET Range返回206、`bytes 0-63/560643430`和ZIP签名；没有再做整份浏览器下载副本，全包字节完整性由本机CRC/SHA核验。`post-reload-checks.json`证明旧未知账及本轮待人审状态保留。
- 页面已展示58段整包下载；逐片决定入口为LangGraph工作流→真实行为测试与逐片审核→记录逐片决定并继续。本次只查看入口，没有提交任何人工决定。页面新计划演练仍标注离线，真实调用继续受独立范围和费用授权约束。
- Git仍为未有提交的master，保留既有工作区状态；未执行commit/push或GitHub发布。

本次试验已观察到模型在提交首批候选前进行较多分时JSON读取，调用开销随历史增长；不能以接口调用成功宣称找全八类或直接启动批量。实际候选、全片覆盖、精查结果、四文件审核、非重叠审核和最终整包均须另看真实结果。

## 官方核验

- [Argon模型能力与统一token上限](https://docs.cloud.google.com/gemini-enterprise-agent-platform/models/gemini/4-argon)
- [Argon开发指南与思考级别](https://docs.cloud.google.com/gemini-enterprise-agent-platform/models/guides/gemini-4-argon)
- [动态视频理解](https://docs.cloud.google.com/gemini-enterprise-agent-platform/models/capabilities/video-understanding)
- [函数工具与结构化输出](https://docs.cloud.google.com/gemini-enterprise-agent-platform/models/tools/function-calling#use-structured-output)
- [标准价格及促销说明](https://cloud.google.com/model-garden/pricing)
- [原始usage字段](https://docs.cloud.google.com/gemini-enterprise-agent-platform/reference/rest/v1beta1/GenerateContentResponse#usagemetadata)
- [已知HTTP429及共享容量处理建议](https://docs.cloud.google.com/gemini-enterprise-agent-platform/models/deploy/error-code-429)

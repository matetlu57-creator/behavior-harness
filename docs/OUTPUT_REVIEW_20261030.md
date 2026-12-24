# 裁剪与输出审核工作流

本轮依据用户提供的裁剪文档及三个JSON规范实现。用户已确认：像素/速度门槛、0.15秒平滑及0.5秒拆分先作为待标定草案，不启用固定阈值。参考原文保留，不把参考中的15类定义自动扩为本轮识别目标。

## 实际编排

LangGraph为唯一编排核心。新输出契约为dataset_review_v1，工作流版本为langgraph_dataset_review_v1：

准备证据 → 行为识别 → 候选裁剪精查 → 生成待审四文件 → 程序审核输出 → 逐片人工审核 → 生成审核版本 → 完成范围。

有候选必须经过精查。程序审核失败停止，不提供“仍然通过”；没有候选仍记录空范围审核，跳过逐片决定，不制造阴性训练标签。常规单块只增加本地审核步骤，不新增模型调用。批量启动只确认初始软件运行断点，不自动通过输出审核；批量页面可打开对应子对话逐片核对。

## 两个审核层

1. 程序审核实际文件：ZIP恰好四成员及CRC/哈希、H.264/yuv420p、无音轨、真实帧数/尺寸/FPS、三JSON帧时间对齐、原始检测完整保留、真实关键点重排、来源帧段、参与者和审核来源。已经审核且哈希未变的草案仅复验完整性，不重复执行全套语义审核和视频解码。
2. 本机用户逐片决定：查看片段、ID辅助叠层、JSON，确认行为与边界、参与ID和方向角色，选择通过或拒绝，填写审核人标记和说明并主动勾选确认。通用“继续离线流程”不能替代逐片决定。模型工具未开放审核提交或发布权限。

本机人审是用户主动提交的审核声明，并非账户认证或对审核人真实身份的独立验证；也不自动证明标签、生物学身份或科学结论正确。回执与metadata.provenance.review中保存reviewer_identity_assurance=local_self_attestation_no_authentication。manual_review_id为程序在审核时生成的24位样本标识，不是身份凭据。

当前图运行器仍仅离线合成夹具。夹具上的通过只记录offline_software_reviewed，confidence保持unreviewed、requires_review=true，不生成annotation.manual_review_id，不写human_confirmed。真实素材对应的本机人审声明通过后，正式审核版本才按用户结构写human_confirmed、requires_review=false及manual_review_id。本轮不提交任何真实人审声明，不调用云端，不启动付费Batch。

## 三JSON与视频

每个输出版本恰好包含clip.mp4、annotation.json、metadata.json、tracks.json。原候选、原ZIP、源视频和输入JSON保持不变；标准结构草案及审核版本使用新的目录/ZIP/回执。拒绝样本保留原候选与决定，不产生通过版本。

annotation的参与者多态严格按用户列出的分组，而不按行为名称自行重新分类：

|类别|participants|
|---|---|
|Grooming、Locomotion、Rearing|省略或null；当前程序省略|
|Static、Isolation、Dispersal、Group locomotion、Social clustering、Huddling|[]|
|Approach|Approaching / Approached|
|Attack|Attacker / Attacked|
|Chasing|Chasing / Chased|
|Snout-head_contact|Snout_contacting / Head_contacted；方向不明时ContactPairParticipant_DirectionUnresolved含两只|
|Snout-rear_contact|Snout_contacting / Rear_contacted|
|Together|TogetherPairParticipant含两只|

role_key由程序生成role_加32位UUID，不由模型编造。双体方向可由视觉精查提出，并由人工核对；不按编号大小猜方向，无需在任务开始前设置角色。当前默认识别仍是站立、理毛、攻击、追逐、扎堆、社会聚集、群体运动、群体分散八类；其他七类这里只提供格式映射/角色契约兼容，并未新增识别能力。

三个群体内部ID分别映射为训练标签：SocialAggregation → Social clustering，GroupSynchronousMovement → Group locomotion，GroupDispersal → Dispersal。历史任务与原始标签不批量改名。

## 帧、时间与骨架

- 内部裁剪为上传视频帧坐标下的半开区间[start,end)。
- 输出frame_range是0..N-1闭区间，time_range.end=(N-1)/fps，表示末帧时间戳；视频真实时长N/fps另记provenance.clip_duration_seconds。
- source.end_frame=source.start_frame+N-1，source.end_time=source.end_frame/fps。
- original_clip_frame/time和source_clip_local_half_open均相对本次登记上传的视频；若上传视频本身是候选片段，就是该片段局部坐标。recording_absolute_inclusive另存上游大视频坐标。上游大视频未登记时，其来源声明不会被冒充成已重新校验原始录制文件。
- FPS、宽高、帧数使用实际视频数据，不复制示例中的30.01231447732474或1920×1080。
- 七关键点标准顺序为nose、right_ear、left_ear、base_of_neck、left_hip、right_hip、base_of_tail。来源neck/tail等已知同义名可映射；点名不全、左右耳歧义或重复时停止，不能猜索引。重排实际[x,y,confidence]数组，完整保留所有原始ID、检测框、置信度与非参与背景鼠。
- 识别模型仍只接收视频及必要的任务/时间信息；轨迹和关键点仅在本地对齐、审核和导出。审核叠层仅供用户在本地核对，下载视频不烧录编号。

## 提示词与展示格式

用户裁剪提示词适配正文如下，随两套基座模型提示词及新计划冻结；原有逐行为细则保留。当前八类人数仍为单体1只、双体2只、群体至少3只。

```text
【用户裁剪规则：纯视觉、源帧边界】依据视频中可见的身体支撑、肢体/口鼻动作和相对运动关系定位边界；描述角色使用视觉方位和动作，不用编号推断动作。
起点为必要动作首次可确认成立的位置，剔除此前的漫步和预备停顿；结束使用首次不再满足条件的时点作为不包含的边界，不把解除后的画面混入动作。保持onset/offset不确定区间，采样不足不得声称看到了逐帧瞬态。
分别处理追逐转攻击、聚集转扎堆和群体分散；社会聚集/分散保留判断过程所需的可见前态/后态，动作区间与导出区间分开。仅当本次目标包括Approach时，接触首帧不属于Approach，最后无接触帧对应闭区间末帧。
原参考文档的像素/速度、频率、投影比例、面积倍数、0.15秒平滑及0.5秒拆分仅为待标定草案，当前不启用这些门槛；秒数不可按固定5帧套用所有FPS。使用已确认人数，不扩展本轮八类目标，不要求被截断片段编造完整动作闭环。
本输出审核流程的精查项另返回participant_roles：每项只含role_name、track_ids。仅对实际可见且能对应画面标号的方向给出角色；看不清就返回[]并说明，交人工复核，不按ID大小猜主被动。攻击为Attacker/Attacked，追逐为Chasing/Chased；单体及无角色群体返回[]。程序生成role_key。
```

输出约束正文：

```text
【训练结构生成与输出审核】程序依据视频容器和原始逐帧检测生成三个JSON及clip.mp4，模型不重写轨迹、不制造坐标、关键点、置信度、帧率、哈希或审核记录。
annotation使用训练集英文标签；单体participants省略/null，无角色群体为[]，有方向双体为两个规定角色。左右耳等七关键点按已声明来源名称重排到标准顺序，不能只改名称。
外部frame_range为0至N-1闭区间；time_range.end=(N-1)/fps是末帧时间戳，视频实际时长N/fps另记。内部裁剪保持半开源帧段。source.end_frame=start_frame+N-1，source.end_time=end_frame/fps。
输出先经程序逐帧对齐、结构、来源、角色和实际媒体核验，再逐样本人工确认。只有真实行为人工确认回执可写human_confirmed、requires_review=false及24位manual_review_id；软件夹具通过仍待真实复核。失败或拒绝不进入正式训练集，保留原候选与审核依据。
三个独立Markdown代码块仅用于展示/下载预览，顺序为json:annotation.json、json:metadata.json、json:tracks.json；磁盘文件本身是纯JSON。阶段API仍只返回responseSchema指定的结构化结果。
```

模型阶段保持responseSchema结构化JSON协议，不让模型重写大量轨迹。页面“查看三个JSON代码块”由本地文件生成展示，顺序严格为json:annotation.json、json:metadata.json、json:tracks.json；下载文件自身是纯JSON。

## 页面操作

LangGraph工作流 → 编辑提示词与流程 → 载入裁剪与输出审核流程 → 校验发布。新配置发布只影响新计划，不会自动运行。运行到输出审核点后，逐片选择决定，核对参与者/方向，填写审核标记、说明并确认；通过样本可下载新的审核版本。合成素材结果会明确保留软件验收标记。

修改已生成样本的行为或裁剪边界应生成新的候选/计划，不覆盖旧包；目前审核页支持通过、拒绝和参与者/角色纠正。

## 验证边界

本地单元/集成测试验证结构、实际媒体导出、停点和失败阻断，不证明真实八类行为识别准确率。真实模型、真实人工审核、全数据集/Google批处理均未由本轮测试触发。源码、测试、质量门及当前配置的收据保存在artifacts/output_review/20261030_v1。

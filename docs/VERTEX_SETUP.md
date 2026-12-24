# Google Cloud 模型配置（2026-10-26）

用户选择使用 Google Cloud 项目及其符合条件的赠金，因此新入口选择 Vertex AI / Agent Platform Gemini API。原 Gemini Developer API 独立探测记录保持不变。

## 当前边界

本地配置文件为 `data/vertex_provider.json`，不含密钥，不进入 Git。模型 `gemini-3.8-flash`，位置 `global`，普通非流式响应，读取超时 120 秒，无自动重试。已通过下述两个独立调用验证，主应用仍未集成。

`scripts/vertex_cloud.py` 仅提供本地配置、用户登录与只读云端核验，未发送生成请求，也未启用主应用真实分析队列。它不修改 IAM、不启用云 API、不升级结算、不充值、不创建服务账号或密钥。新增身份登录是用户主动完成的 OAuth 授权，凭据保存在忽略目录 `data/private/cloudsdk/`；不要共享、导出或提交该目录。

## 本机使用

已为当前工作区配置用户指定的项目。双击根目录 `vertex-login.cmd`，在 Google 浏览器页面选择有目标项目权限的账号并完成授权。登录成功后，脚本会检查项目状态、结算是否关联、`aiplatform.googleapis.com` 是否启用。请勿把验证码、令牌或密钥发到聊天中。

也可以在项目根目录运行：

```powershell
.venv/Scripts/python.exe scripts/vertex_cloud.py status
.venv/Scripts/python.exe scripts/vertex_cloud.py check
```

`status` 仅检查本地文件存在性，不能证明凭据有效。`check` 需要有效登录，使用官方 REST 的三个只读 GET，无重试；保存白名单字段到 `artifacts/vertex_setup/check_*.json`。403 可能来自权限或相关 API 未开通，不能据此判定没有赠金。即使三项通过，也不能证明目标模型可访问或赠金抵扣已经发生；还需受预算限制的实际生成验证和结算证据。

CLI 采用官方 Windows 64 位免安装包 590.0.1，放在 `artifacts/tools/gcloud-590.0.1/`。不修改系统 PATH 或现有全局 gcloud 配置。子进程使用项目 `.venv` Python，`CLOUDSDK_CONFIG` 只在子进程指向独立目录。已有本项目 ADC 不会被登录助手覆盖。

`scripts/protect-cloud-auth.ps1` 在授权或令牌读取前收紧固定凭据目录及子文件 ACL，只允许当前 Windows 用户和 SYSTEM；拒绝目录内的重解析点。当前凭据文件已实查不再继承磁盘的 Everyone FullControl。此权限修改只作用于本项目的凭据目录。

当前机器准备命令如下（先下载官方文件并校验，哈希不符立即停止）：

```powershell
.venv/Scripts/python.exe -c "from scripts.vertex_cloud import TOOLS,ARCHIVE,CLI_DIR,extract_cli; extract_cli(TOOLS / ARCHIVE, CLI_DIR)"
.venv/Scripts/python.exe scripts/vertex_cloud.py configure --project-id YOUR_PROJECT_ID
```

官方包地址：`https://dl.google.com/dl/cloudsdk/channels/rapid/downloads/google-cloud-cli-590.0.1-windows-x86_64.zip`

SHA-256：`1a2891fe481b8e2f9c54db8e5aacfcd6b6d589688ecef0ca5d988631fa0ebcf0`。

欢迎赠金与产品付费额度不同。新用户的 $300 欢迎赠金不适用于 Gemini Developer API / AI Studio；符合条件的 Cloud 赠金可用于 Agent Platform Gemini API。具体资格、余额、到期和抵扣以用户结算账号为准，脚本不会把 `billingEnabled=true` 当作赠金存在的证明。

## 本次实测结果

用户于 2026-10-26 在浏览器完成 Google 授权。项目 `example-harness-project`（用户提供显示名 `mice`；项目编号 `000000000000`）通过只读检查：项目 ACTIVE，`billingEnabled=true`。首次检查 Vertex API 为 DISABLED。随后仅针对该项目发出一次 `services.enable` 请求启用 `aiplatform.googleapis.com`，HTTP 200；后续只读检查已证实 ENABLED。没有更改结算关联、IAM、充值或创建云端凭据。启用记录见 `artifacts/vertex_setup/enable_vertex_api.json`，前后检查均保留为独立文件。

新增独立脚本 `scripts/probe_vertex.py`，复用已测试的合成图片、严格答案比较、SQLite 原子预算预留与 usage 计费函数。固定仅支持两个 stage，在固定证据目录中每个 stage 最多派发一次；先文本通过再图片。上限为两次生成，共用 $0.02 估算预算规则，读取 120 秒，禁自动重试，未知结果保留预留。`countTokens` 使用 Vertex contents 格式，预留时为简短 schema/config 多加 512 token 再加共享 20% 余量；这不是云端硬性消费上限。

| 测试 | HTTP / 停止原因 | 耗时 | 严格结果 | usage 估算 USD |
| --- | --- | --- | --- | --- |
| 文本 2+2 / JSON | 200 / STOP | 1.953 秒 | `{"status":"ok","sum":4}`，PASS | 0.0000975 |
| 合成图片 B | 200 / STOP | 4.281 秒 | R2M8；绿色圆、红色三角、蓝色方形，顺序及大小写均 PASS | 0.0016275 |

两次返回版本均为 `gemini-3.8-flash`，已完成全部允许的生成 stage，后续运行同一 stage 会拒绝派发。本次未出现生成超时；样本不足以保证所有后续请求的延迟。图片请求 usage 明确包含 IMAGE 1056 token，证明实际图片输入链路已返回正确结果；没有上传研究素材、视频或推理数据。

合计估算 $0.001725，按当日官方全球标准调用介绍价格输入 $0.75 / 百万 token、输出（含 thinking）$3.75 / 百万 token 计算，不重复累加 totalTokenCount。此价格注明有效到 2026-12-31，后续须重新核价。估算不是账单，也不证明赠金已抵扣。旧 Developer API 超时与未知账本完整保留，没有被本次成功覆盖。

证据为 `artifacts/vertex_probe_20261026/text_original.json`、`image_b_nonstream.json`、`requests.sqlite3` 以及 `fixture_b.png`。脚本使用独立 ADC 访问官方 REST，不依赖新增 SDK；主应用 live 分析仍关闭，不等同于真实视频行为分析能力接入。

官方依据：

- [Gemini API 结算说明](https://ai.google.dev/gemini-api/docs/billing?hl=zh-cn)
- [Firebase 对两种 Gemini API 的计费说明](https://firebase.google.com/docs/ai-logic/pricing?api=vertex)
- [Gemini 3.8 Flash 开发指南和 REST 入口](https://docs.cloud.google.com/gemini-enterprise-agent-platform/models/guides/gemini-3-8-flash)
- [Cloud CLI 归档与校验值](https://docs.cloud.google.com/sdk/docs/downloads-versioned-archives)
- [Google ADC 本地授权](https://docs.cloud.google.com/sdk/gcloud/reference/auth/application-default/login)
- [项目结算状态只读接口](https://docs.cloud.google.com/billing/docs/reference/rest/v1/projects/getBillingInfo)

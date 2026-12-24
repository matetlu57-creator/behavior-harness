# Argon 归档候选人工审核

用户指定归档 `b5e44ad98ee4487ab0066fe6c04d5b04/draft-d59c9d7e3a877b75e46c8e8587bbec1e94dac56c0d4658322b212fa400c87f1a`。
归档已有英文行为标签，原文件夹没有按行为组织。新增独立本地审核网站，按原始模型标签分组，不重新识别或重新裁剪。

## 启动与使用

在仓库根目录运行：

```powershell
.venv/Scripts/python scripts/serve_archive_review.py --archive "data/run_archives/b5e44ad98ee4487ab0066fe6c04d5b04/draft-d59c9d7e3a877b75e46c8e8587bbec1e94dac56c0d4658322b212fa400c87f1a" --port 8772
```

打开 <http://127.0.0.1:8772/>。不启动分析 worker、不连接模型、不上传数据。端口 8766 已有其他应用，本次未停止或修改该应用。
源码运行时使用仓库内 `assets/archive_review/`，无需安装依赖或构建主前端。

- 顶部按原模型行为分类，显示每类数量；攻击和群体运动为零段。
- 左侧按时间列出候选，可搜索视觉 ID / 片段编号并筛选审核状态。
- 视频默认显示目标彩框、大号“目标 ID”；其他轨迹为灰色，可隐藏。
- 当前帧目标缺失时显示缺失 ID，目标芯片变灰，不把其他轨迹猜作目标。
- 采用片段相对时间与原始 `tracks.json` 的零起始帧匹配；显示源视频时间和模型行为。
- 支持逐帧、慢放、循环以及保留叠层的“全屏审核”。浏览器原生视频全屏按钮被隐藏，避免进入只有视频、没有叠层的全屏。
- 选择审核后的类别、填写备注，再点击“通过 / 不通过 / 存疑”保存。“重置为待审核”也保留既往决定历史。
- 未保存的类别和备注在当前页面切换片段时暂存，关闭页面前有未保存提示；点击决定按钮才落盘。
- JSON 导出含历史与最新决定；CSV 含全部候选的最新状态。分类标签始终依据模型原标签，人工更正另列。

## 数据边界

实际归档 58 段：Grooming 14，Rearing 10，Chasing 2，Social clustering 15，Huddling 10，Dispersal 7。
原视频与三个 JSON 仅被读取。全部 232 个片段文件与归档 manifest 的 SHA-256 一致，检查证据在 `outputs/archive_review_argon_20261101/source_integrity.json`。

审核记录默认保存到 `outputs/archive_reviews/<manifest-sha256>/reviews.json`；每次保存追加历史，临时文件替换避免半个 JSON。
可通过 `--reviews-dir` 指定其他归档外目录。记录包括 run、片段、manifest 哈希、源文件索引、类别更正、决定、备注、时间和版本序号。
这是单进程、仅本机的审核入口；记录注明 `local_self_attestation_no_authentication`。不写回应用数据库，不发布训练版本，不自动给科学数据增加人审真值声明。
视觉 ID 不是生物学身份；模型可能对应错 ID，页面只能按归档已有框定位，不能恢复缺失轨迹或证明行为正确。

## 验证

```powershell
.venv/Scripts/python -m pytest -q tests/integration/test_archive_review.py
.venv/Scripts/python -m ruff check src/mouse_harness/archive_review.py scripts/serve_archive_review.py tests/integration/test_archive_review.py
node --check assets/archive_review/review.js
node frontend/node_modules/prettier/bin/prettier.cjs --check assets/archive_review
.venv/Scripts/python scripts/run_quality.py --ci
```

针对性测试包含缺失目标不补齐、帧编号错误拒绝叠层、视频 Range 请求、未知文件拒绝、记录重启恢复、修改与重置历史、源文件未改、非法决定 / 类别拒绝、路径越界拒绝。
浏览器另在 `outputs/archive_review_argon_20261101/synthetic_ui/` 的两帧合成视频验证类别更正、存疑提交、刷新恢复和第 1 帧目标消失提示；该记录不是实际小鼠人工审核。
实际素材的逐帧叠层 HTTP 检查与界面检查只说明软件展示正常，不说明模型行为或 ID 对应正确。
本次新增的 4 项针对性测试、Ruff 检查、JavaScript 语法和静态页面格式检查通过。项目总质量命令已启动；其 lint 阶段报告既有 `behavior_test.py:1137/1139` 的 F823（局部 `read_scope`、`save_scope` 在赋值前引用）。未扩大范围修改该执行器。全量回归在页面交付时仍在后台运行，不能计为已经通过；这不影响独立审核服务。
未进行新的云端分析、Git commit、push 或发布。项目创建至今尚无 HEAD，已有 staged/untracked 内容均保留。

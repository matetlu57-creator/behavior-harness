"""Shared native video sessions and explicit, provenance-bound model summaries."""

import copy

from .domain import DomainError
from .dataset_outputs import LAYOUT
from .store import encode
from .workflow_prompts import digest

POLICY = "shared_video_summary_v1"
DELIVERY_POLICY = "gemini_tools_archive_v1"
STAGES = ("video_understand", "context_compress", "deliver_archive")
PROMPTS = {
    "video_understand": """【初始整片动态理解】先动态浏览完整授权视频，建立场景、可见个体、活动区域、遮挡、动作变化与时序索引。先理解整片，不以第一页或已发现的追逐代表全片。不在本阶段导出行为片段，不猜测八类一定都存在。返回video_understanding和本次八类target_behaviors；这份初始理解将成为后续发现、裁剪与输出的共同来源。原始画面无ID叠层，需要ID/帧对应时调用已登记JSON读取工具，行为仍只凭视觉。不要输出思维链。""",
    "context_compress": """【上下文压缩】在已保存的完整响应/工具结果边界，为同一视频任务生成简短可继续使用的中文摘要。保留初始视频理解的来源、已检索范围、八类逐项检查情况、候选/边界的证据与未决问题、有效工具回执以及下一步任务。压缩重复叙述，不编造原始证据、ID、阴性或审核结论。候选全表、源文件、覆盖游标、工具结果和原生历史由服务器完整保存，不必逐项复制。返回initial_context_sha256、context_checkpoint_sha256、summary、open_questions。摘要是有来源的模型衍生信息，不是原生视频内部状态的无损压缩；切换会话后仍可回看同一原视频。""",
    "deliver_archive": """【服务器整包交付】模型负责调用受限工具安排交付，服务器实际执行写盘、媒体/JSON审核及ZIP。先调用audit_run_exports(version=draft)，检查整片八类检索与全部候选精查已完成，并取得manifest_sha256；再用该摘要调用finalize_run_archive。工具拒绝时按结构化错误修正合法参数，不重复索取已存在文件；来源/审核失败应明确报告，不能伪造成功。只在取得真实ready回执后返回ready及archive_id。每个clip文件夹严格只有原画面裁剪视频和三个JSON，清单、审核和费用放包外层。不在模型响应输出逐帧tracks、视频、base64或完整文件集合，不提交人工确认。""",
}
EXPORT_PROMPT = """【模型调用导出】在export_files阶段先调用stage_behavior_exports，工具只接收空对象，使用本阶段已冻结并精查通过的全部候选和裁剪边界。服务器生成四文件草案并返回计数与句柄；收到staged回执后返回status=staged、archive_id=null。不得自己重写轨迹，不提供本机路径或shell命令。无候选也调用此工具，保留空结果与覆盖回执。程序审核后，deliver_archive阶段由你调用整包工具。"""
SHARED_PROMPT = """【共享视频上下文与阶段职责】video_understand先建立初始整片理解；behavior_detect和event_refine必须以该理解、其原生视频上下文和后续可追溯观察为来源，按application_context.current_stage执行。不得用本地算法或轨迹速度数值判断行为。所有后续响应回填initial_context_sha256；初始理解不等于逐帧完整观看，也不取代候选的原画面复核。
同一原生会话持续保留所有Content边界、签名、视频opaque状态与工具调用/结果。接近上下文容量时在完整响应或已保存工具结果边界执行context_compress，然后以初始理解、摘要、确定性进度和同一原视频开启新会话。完整原生历史仍留服务器；摘要不得冒充原生签名或省略未观察范围。此规则取代旧模板中“达到上限只停止、不压缩”“每页新上下文”的做法；未知模型请求仍停止，不重发。
八类均需搜索完整授权时间轴，单体动作、双体互动和群体过程分别检查；不能找到追逐就略过其余七类。每页八类coverage各一条，并保留未决。目标是尽量找全所有符合定义和持续时长的事件，不保证视频必含八类或科学意义零漏检。"""
TOOL_POLICY = """【共享上下文的工具约定】先完成整片理解，再用同一视频上下文寻找八类行为。read_task_memory仅读status/events；read_source_metadata、read_tracks、read_tracks_at_times供你自行对应ID、时间和来源，不能用数值替代视觉行为证据。原片没有编号叠层，不猜测不存在的叠字。整片模式不声明request_evidence，需补看时用原生AGENTIC浏览同一视频。
仅export_files调用stage_behavior_exports；仅deliver_archive调用audit_run_exports和finalize_run_archive。服务器按已精查集合写四文件并审核；模型提交参数和接收回执，不执行任意shell、联网、路径读写、身份修复或人工确认。工具参数错误收到结构化回执后可改正；来源/审核失败明确报告，已完成文件保留。未知模型请求停止，不自动重发。"""
MEMORY_POLICY = """【共享上下文的记忆约定】当前run/input/evidence限定事实来源；初始整片理解固定并携带来源SHA。后续发现、精查与输出沿用原生视频历史及必要候选。接近容量时在已保存响应/工具结果边界让Gemini生成绑定检查点的摘要；服务器保存原始历史、候选全集、八类覆盖、游标和回执，摘要只压缩叙述。重新打开同一视频核验，不能把摘要说成原生状态的无损替代；不跨输入追认个体，不把未处理范围算阴性。"""


def enabled(plan):
    return plan.get("video_context_policy") == POLICY


def checkpoint_facts(data):
    """Compact identifiers bind the full server state without copying every candidate."""
    return {
        "initial_context_sha256": data.get("initial_video_context", {}).get("sha256"),
        "discovery_cursor_seconds": data.get("discovery_cursor_seconds", 0),
        "discovery_complete": data.get("discovery_complete", False),
        "candidate_count": len(data.get("local_candidates", [])),
        "candidates_sha256": digest(data.get("local_candidates", [])),
        "refine_offset": data.get("refine_offset", 0),
        "refined_events_sha256": digest(data.get("events", [])),
        "coverage": copy.deepcopy(data.get("coverage", [])),
    }


def context_facts(data):
    facts = checkpoint_facts(data)
    return {
        "initial_video_context": copy.deepcopy(data.get("initial_video_context")),
        "initial_context_sha256": facts["initial_context_sha256"],
        "context_checkpoint": facts,
        "context_checkpoint_sha256": digest(facts),
        "derived_context": copy.deepcopy(data.get("context_summary")),
        "delivery_receipts": copy.deepcopy(data.get("delivery_receipts", {})),
        "context_compressions": len(data.get("context_summaries", [])),
        **(
            {"provider_context_recovery": copy.deepcopy(data["provider_context_recovery"])}
            if data.get("provider_context_recovery")
            else {}
        ),
    }


def needs_compression(payload, plan):
    # Trigger before hard capacity, leaving room for the summary request and a bounded tool reply.
    native_tokens = max(
        (c.get("sdkInteraction", {}).get("context_input_tokens", 0) for c in payload["contents"]), default=0
    )
    return (
        native_tokens >= 700_000
        or len(encode(payload).encode()) > plan["workflow"]["limits"]["context_bytes"] * 0.6
    )


def validate_anchor(value, context):
    if value["initial_context_sha256"] != context["initial_context_sha256"]:
        raise DomainError("响应没有引用本次初始视频理解。", "VIDEO_CONTEXT_STALE")


def draft(content):
    """Add the new route to a copy; preserve user definitions and old immutable versions."""
    from .graph_definition import four_stage_draft, validate

    config = (
        copy.deepcopy(validate(content))
        if content.get("video_context_policy") == POLICY
        else four_stage_draft(content)
    )
    config.update(
        evidence_mode="whole_video_v1",
        evidence_style="original_pixels",
        json_access="gemini_tools_v1",
        execution_policy="completion_driven_v1",
        clip_overlap_policy="same_behavior_shared_id_v1",
        video_context_policy=POLICY,
        delivery_policy=DELIVERY_POLICY,
        output_layout=LAYOUT,
    )
    config.setdefault("video_context_prompts", copy.deepcopy(PROMPTS))
    from .visual_prompt_profiles import BEHAVIORS, DETECT_CHECKS, VISUAL_STAGES
    from .four_stage_prompts import TOOLS, MEMORY

    for profile in config["model_prompting"]["profiles"].values():
        if "【共享上下文的工具约定】" not in profile["stages"]["tool_policy"]:
            profile["stages"]["tool_policy"] = (
                profile["stages"]["tool_policy"]
                .replace(VISUAL_STAGES["tool_policy"], "")
                .replace(TOOLS, "")
                .strip()
                + "\n"
                + TOOL_POLICY
            )
            profile["stages"]["context_memory"] = (
                profile["stages"]["context_memory"]
                .replace(VISUAL_STAGES["context_memory"], "")
                .replace(MEMORY, "")
                .strip()
                + "\n"
                + MEMORY_POLICY
            )
        profile["stages"]["export_files"] = (
            profile["stages"]["export_files"]
            .replace("模型不接收轨迹数值，", "模型仅为ID对应读取JSON，不将数值用作行为判据，")
            .replace(
                "没有实现自动重提循环；格式/来源错误阻断并报告，模型请求结果未知时禁止自动重发。重新调用须经过新的已确认计划和调用策略，不存在无限自愈。",
                "工具参数错误以结构化回执说明，可在当前授权内改正；来源/审核错误阻断并报告，模型请求结果未知时禁止自动重发。",
            )
        )
        chasing = profile["behaviors"]["Chasing"]
        marker = "【本次追逐条件更新：快速是必要条件】"
        if marker not in chasing["definition"]:
            # Remove the exact obsolete preset clause; retain the user's remaining original text.
            chasing["definition"] = chasing["definition"].replace("或必须高速", "")
            chasing["definition"] += "\n" + marker + "\n" + BEHAVIORS["Chasing"][3]
            chasing["behavior_prompts"]["detect"] += "\n" + marker + "\n" + DETECT_CHECKS["Chasing"]
            chasing["behavior_prompts"]["refine"] += "\n" + marker + "\n" + BEHAVIORS["Chasing"][4]
            chasing["onset_rule"] += "\n首次同时满足视觉快速与连续定向追随。"
            chasing["offset_rule"] += "\n任一必要条件终止即结束，不把慢走或静止计入追逐时间。"
    for key, after in (("video_understand", "prepare_evidence"), ("deliver_archive", "output_audit")):
        if any(n["type"] == key for n in config["nodes"]):
            continue
        parent = next(n["id"] for n in config["nodes"] if n["type"] == after)
        edge = next(e for e in config["edges"] if e["source"] == parent)
        target = edge["target"]
        edge["target"] = key
        config["nodes"].append(
            {"id": key, "type": key, "label": "整片理解" if key == "video_understand" else "整包交付"}
        )
        config["edges"].append({"source": key, "target": target, "condition": "always"})
    return validate(config)

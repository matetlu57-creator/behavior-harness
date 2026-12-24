"""Versioned, constrained user graphs compiled by the LangGraph runtime."""

import copy
import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .domain import DomainError
from .behavior_rules import validate_behavior_definition
from .visual_prompt_profiles import BEHAVIORS, MODELS, VERSION as VISUAL_PROMPT_VERSION
from .workflow_prompts import BEHAVIOR_ONLY_STAGES, LIMITS, STAGES, SYSTEM, digest
from .dataset_outputs import (
    CROP_PROMPT,
    OUTPUT_PROMPT,
    DURATION_OUTPUT_PROMPT,
    DURATION_PROFILE,
    PROFILE as DATASET_PROFILE,
)

VERSION = "langgraph_offline_v1"
BEHAVIOR_VERSION = "langgraph_behavior_only_v1"
DATASET_VERSION = "langgraph_dataset_review_v1"
SUPPORTED_VERSIONS = {VERSION, BEHAVIOR_VERSION, DATASET_VERSION}
IDENTITY_NODES = {"identity_repair", "identity_review", "commit_identity"}
DATASET_NODES = {"output_audit", "human_event_review", "publish_training_dataset"}
REGISTRY = {
    "prepare_evidence": ("准备证据", "本地视频、原始轨迹及关键点"),
    "identity_repair": ("身份修正", "模拟身份提案；云端未启用"),
    "identity_review": ("独立身份复核", "全新上下文复核提案"),
    "commit_identity": ("校验并提交身份", "程序检查观测覆盖、唯一性和版本"),
    "behavior_detect": ("行为识别", "组合所选行为判据"),
    "event_refine": ("片段精查", "候选和裁剪边界检查"),
    "export_files": ("导出四文件", "本地连续视频和三个JSON"),
    "finish_scope": ("完成范围", "记录覆盖并处理下一块"),
    "local_check": ("本地一致性检查", "可添加到流程中的确定性校验"),
    "human_review": ("人工确认", "持久暂停，等待页面明确确认"),
    "output_audit": ("程序审核输出", "实际视频、三JSON、源帧、骨架及角色核对"),
    "human_event_review": ("逐片人工审核", "确认动作、边界和角色；软件验收与真实人审分开"),
    "publish_training_dataset": ("生成审核版本", "仅通过审核的样本生成新的四文件版本"),
    "video_understand": ("整片动态理解", "建立后续八类发现与裁剪共同引用的视频上下文"),
    "deliver_archive": ("模型整包交付", "Gemini调用受限审核/打包工具，服务器保存并提供下载"),
}
REQUIRED = (
    set(REGISTRY) - {"local_check", "human_review", "video_understand", "deliver_archive"} - DATASET_NODES
)


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Node(Strict):
    id: str = Field(pattern=r"^[a-z][a-z0-9_]{0,49}$")
    type: str
    label: str = Field(min_length=1, max_length=80)


class Edge(Strict):
    source: str
    target: str
    condition: Literal["always", "candidates", "no_candidates"] = "always"


class Prompts(Strict):
    system: str = Field(min_length=1, max_length=20000)
    stages: dict[str, str]


class Limits(Strict):
    calls_per_chunk: int = Field(strict=True, ge=1, le=8)
    tool_calls_per_stage: int = Field(strict=True, ge=0, le=4)
    evidence_rounds: int = Field(strict=True, ge=0, le=1)
    context_bytes: int = Field(strict=True, ge=10000, le=1500000)
    model_read_timeout_seconds: int = Field(strict=True, ge=1, le=600)


class ModelPromptProfile(Prompts):
    behaviors: dict[str, dict]


class ModelPrompting(Strict):
    base_model: Literal["gemini-3.8-flash", "gemini-4-argon"]
    profiles: dict[str, ModelPromptProfile]


class GraphConfig(Strict):
    name: str = Field(min_length=1, max_length=100)
    identity_policy: Literal["repair", "preserve_visual_ids"] = "repair"
    nodes: list[Node] = Field(min_length=5, max_length=24)
    edges: list[Edge] = Field(min_length=5, max_length=32)
    prompts: Prompts
    limits: Limits
    model_prompting: ModelPrompting | None = None
    export_profile: Literal["dataset_review_v1", "dataset_review_v2"] | None = None
    output_layout: Literal["behavior_clip_folders_v1"] | None = None
    clip_overlap_policy: Literal["same_behavior_shared_id_v1"] | None = None
    evidence_mode: Literal["whole_video_v1"] | None = None
    evidence_style: Literal["original_pixels"] | None = None
    json_access: Literal["gemini_tools_v1"] | None = None
    execution_policy: Literal["completion_driven_v1"] | None = None
    video_context_policy: Literal["shared_video_summary_v1"] | None = None
    delivery_policy: Literal["gemini_tools_archive_v1"] | None = None
    video_context_prompts: dict[str, str] | None = None
    target_event_count: int | None = Field(default=None, ge=1, le=1000)
    category_count_policy: Literal["count_before_list_v1"] | None = None
    participant_grounding_policy: Literal["grounded_participants_v1"] | None = None


def defaults(*, identity_policy="preserve_visual_ids"):
    stages = copy.deepcopy(STAGES)
    stages["event_refine"] = (
        stages["event_refine"]
        .replace("behavior_candidates", "event_review_context_json")
        .replace("event_start_seconds/event_end_seconds", "event.start_seconds/event.end_seconds")
    )
    stages["tool_policy"] += "\n仅支持完整画面的时间补证；空间ROI及越范围取证应保留未决。\n"
    system = SYSTEM
    order = list(REGISTRY)[:8]
    if identity_policy == "preserve_visual_ids":
        stages.update(BEHAVIOR_ONLY_STAGES)
        system = system.replace(
            "视觉track_id仅是输入线索。local_mouse_id是当前证据块内的局部身份，不是跨视频生物学身份。AI复核不等于人工审核或实验真值。",
            "直接使用原始视觉track_id作为待核对线索，不修正编号，不生成local_mouse_id，不要求身份复核或RFID；候选不等于人工确认或实验真值。",
        )
        order = [k for k in order if k not in IDENTITY_NODES]
    edges = [
        {"source": a, "target": b, "condition": "always"}
        for a, b in zip(order, order[1:], strict=False)
        if a != "behavior_detect"
    ]
    edges += [
        {"source": "behavior_detect", "target": "event_refine", "condition": "candidates"},
        {"source": "behavior_detect", "target": "export_files", "condition": "no_candidates"},
    ]
    return {
        "name": "提示词识别与裁剪 · LangGraph"
        if identity_policy == "preserve_visual_ids"
        else "身份优先 · LangGraph 离线验收",
        "identity_policy": identity_policy,
        "nodes": [{"id": k, "type": k, "label": REGISTRY[k][0]} for k in order],
        "edges": edges,
        "prompts": {"system": system, "stages": stages},
        "limits": dict(LIMITS),
    }


def validate(content):
    try:
        config = GraphConfig.model_validate(content).model_dump(exclude_none=True)
    except ValidationError as exc:
        raise DomainError("流程字段或数值无效：" + str(exc.errors()[0]["msg"]), "GRAPH_INVALID") from exc
    if config.get("output_layout") and not config.get("export_profile"):
        raise DomainError("按行为分类输出需要四文件输出审核流程。", "GRAPH_INVALID")
    prompt_sets = [config["prompts"]]
    if config.get("video_context_policy"):
        from .video_context import STAGES as CONTEXT_STAGES

        if (
            config.get("execution_policy") != "completion_driven_v1"
            or config.get("delivery_policy") != "gemini_tools_archive_v1"
            or config.get("clip_overlap_policy") != "same_behavior_shared_id_v1"
            or not config.get("model_prompting")
            or set(config.get("video_context_prompts", {})) != set(CONTEXT_STAGES)
            or any(not v.strip() or len(v) > 20000 for v in config["video_context_prompts"].values())
        ):
            raise DomainError(
                "共享视频上下文需要完整可编辑阶段提示词、整片完成策略和模型整包交付。", "GRAPH_INVALID"
            )
    elif config.get("delivery_policy") or config.get("video_context_prompts"):
        raise DomainError("模型整包交付与阶段提示词需要共享视频上下文策略。", "GRAPH_INVALID")
    if config.get("execution_policy") and (
        config["identity_policy"] != "preserve_visual_ids" or config.get("evidence_mode") != "whole_video_v1"
    ):
        raise DomainError("按任务完成续接仅用于保留原ID的整片行为工作流。", "GRAPH_INVALID")
    if profiles := config.get("model_prompting"):
        if config["identity_policy"] != "preserve_visual_ids" or set(profiles["profiles"]) != set(MODELS):
            raise DomainError(
                "双模型纯视觉提示词只用于无ID修正的流程，且两套模型正文须完整。", "GRAPH_INVALID"
            )
        for profile in profiles["profiles"].values():
            prompt_sets.append(profile)
            if set(profile["behaviors"]) != set(BEHAVIORS):
                raise DomainError("本套模型提示词须包含八个已登记行为，编号不改名。", "GRAPH_INVALID")
            for key, behavior in profile["behaviors"].items():
                validate_behavior_definition(behavior)
                if behavior["behavior_id"] != key or not behavior.get("behavior_prompts"):
                    raise DomainError("模型行为编号须与定义对应，并完整填写观察和精查正文。", "GRAPH_INVALID")
    for prompts in prompt_sets:
        if (
            not set(STAGES).issubset(prompts["stages"])
            or not set(prompts["stages"]).issubset(set(STAGES) | {"fault_diagnose", "protocol_repair"})
            or any(
                not isinstance(v, str) or not v.strip() or len(v) > 20000 for v in prompts["stages"].values()
            )
            or not prompts["system"].strip()
        ):
            raise DomainError("系统及阶段提示词必须完整，每项不超过20000字。", "GRAPH_INVALID")
        # Raw template expressions are not a second, unvalidated rendering engine.
        if any(re.search(r"\{\{.*?\}\}", s) for s in [prompts["system"], *prompts["stages"].values()]):
            raise DomainError("请直接引用application_context字段，不填写未定义的模板变量。", "GRAPH_INVALID")
    nodes = {n["id"]: n for n in config["nodes"]}
    if len(nodes) != len(config["nodes"]) or any(n["type"] not in REGISTRY for n in nodes.values()):
        raise DomainError("节点编号重复或类型未登记。", "GRAPH_INVALID")
    types = [n["type"] for n in nodes.values()]
    raw = config["identity_policy"] == "preserve_visual_ids"
    required = REQUIRED - IDENTITY_NODES if raw else REQUIRED
    if config.get("video_context_policy"):
        required |= {"video_understand", "deliver_archive"}
    elif set(types) & {"video_understand", "deliver_archive"}:
        raise DomainError("整片理解与模型交付节点需要新版共享视频上下文策略。", "GRAPH_INVALID")
    if config.get("export_profile"):
        if not raw or not config.get("model_prompting"):
            raise DomainError("输出审核流程需要纯视觉双模型提示词配置。", "GRAPH_INVALID")
        required |= DATASET_NODES
    elif set(types) & DATASET_NODES:
        raise DomainError("输出审核节点需要明确的dataset_review输出契约。", "GRAPH_INVALID")
    if (config.get("clip_overlap_policy") or config.get("evidence_mode")) and (
        not raw or not config.get("export_profile")
    ):
        raise DomainError("整片输入及共享ID区间核验需要原始ID与四文件审核流程。", "GRAPH_INVALID")
    if (config.get("evidence_style") or config.get("json_access")) and (
        config.get("evidence_mode") != "whole_video_v1" or not raw or not config.get("export_profile")
    ):
        raise DomainError("原始画面与Gemini JSON工具用于整视频、原始ID及输出审核流程。", "GRAPH_INVALID")
    if any(types.count(k) != 1 for k in required) or raw and set(types) & IDENTITY_NODES:
        raise DomainError("必要节点必须恰好一次；原始ID流程不能包含身份修正或提交节点。", "GRAPH_INVALID")
    outgoing = {k: [] for k in nodes}
    incoming = {k: 0 for k in nodes}
    for edge in config["edges"]:
        if edge["source"] not in nodes or edge["target"] not in nodes:
            raise DomainError("连线引用了不存在的节点。", "GRAPH_INVALID")
        outgoing[edge["source"]].append(edge)
        incoming[edge["target"]] += 1
    lookup = {n["type"]: n["id"] for n in nodes.values() if n["type"] in required}
    start, finish = lookup["prepare_evidence"], lookup["finish_scope"]
    if incoming[start] or any(not incoming[k] for k in nodes if k != start):
        raise DomainError("流程必须从准备证据开始，所有节点必须连通。", "GRAPH_INVALID")
    for key, n in nodes.items():
        routes = outgoing[key]
        if n["type"] == "behavior_detect":
            valid = len(routes) == 2 and {e["condition"] for e in routes} == {"candidates", "no_candidates"}
        else:
            valid = not routes if key == finish else len(routes) == 1 and routes[0]["condition"] == "always"
        if not valid:
            raise DomainError(
                "识别节点须有有/无候选两条分支，其他节点须有唯一后继，完成节点无后继。", "GRAPH_INVALID"
            )
    needs = {
        "identity_repair": {"prepare_evidence"},
        "identity_review": {"identity_repair"},
        "commit_identity": {"identity_review"},
        "behavior_detect": {"prepare_evidence"} if raw else {"commit_identity"},
        "event_refine": {"behavior_detect"},
        "export_files": {"behavior_detect"},
        "finish_scope": {"export_files"},
        "output_audit": {"export_files"},
        "human_event_review": {"output_audit"},
        "publish_training_dataset": {"human_event_review"},
    }
    if config.get("export_profile"):
        needs["finish_scope"] = {"publish_training_dataset"}
    if config.get("video_context_policy"):
        needs.update(
            video_understand={"prepare_evidence"},
            behavior_detect={"video_understand"},
            deliver_archive={"output_audit"},
            human_event_review={"deliver_archive"},
        )
    reached, visits = set(), 0

    def walk(key, seen, stack, has_candidates=None):
        nonlocal visits
        visits += 1
        if visits > 2000 or key in stack:
            raise DomainError("用户连线存在循环；补证循环只能使用框架中的有界通道。", "GRAPH_INVALID")
        kind = nodes[key]["type"]
        if not needs.get(kind, set()) <= seen:
            raise DomainError("连线绕过了必要的身份、识别或导出前置。", "GRAPH_INVALID")
        if kind == "export_files" and has_candidates is True and "event_refine" not in seen:
            raise DomainError("有候选分支必须先经过片段精查。", "GRAPH_INVALID")
        reached.add(key)
        for edge in outgoing[key]:
            branch = {"candidates": True, "no_candidates": False}.get(edge["condition"], has_candidates)
            walk(edge["target"], seen | {kind}, stack | {key}, branch)

    walk(start, set(), set())
    if reached != set(nodes):
        raise DomainError("流程存在无法到达的节点。", "GRAPH_INVALID")
    return config


def output_review_draft(content):
    from .visual_prompt_profiles import presets

    config = copy.deepcopy(validate(content))
    config.setdefault("model_prompting", presets())
    config.setdefault("export_profile", DATASET_PROFILE)
    output_prompt = DURATION_OUTPUT_PROMPT if config["export_profile"] == DURATION_PROFILE else OUTPUT_PROMPT
    for profile in config["model_prompting"]["profiles"].values():
        if CROP_PROMPT not in profile["stages"]["event_refine"]:
            profile["stages"]["event_refine"] += "\n" + CROP_PROMPT
        if output_prompt not in profile["stages"]["export_files"]:
            profile["stages"]["export_files"] += "\n" + output_prompt
    if not any(n["type"] == "output_audit" for n in config["nodes"]):
        export = next(n["id"] for n in config["nodes"] if n["type"] == "export_files")
        edge = next(e for e in config["edges"] if e["source"] == export)
        original = edge["target"]
        edge["target"] = "output_audit"
        chain = ["output_audit", "human_event_review", "publish_training_dataset"]
        config["nodes"] += [{"id": key, "type": key, "label": REGISTRY[key][0]} for key in chain]
        config["edges"] += [
            {"source": a, "target": b, "condition": "always"}
            for a, b in zip(chain, [*chain[1:], original], strict=True)
        ]
    return validate(config)


def four_stage_draft(content):
    from .four_stage_prompts import SYSTEM as FOUR_STAGE_SYSTEM, SUPPLEMENTS

    config = output_review_draft(content)
    config["export_profile"] = DURATION_PROFILE
    for profile in config["model_prompting"]["profiles"].values():
        if FOUR_STAGE_SYSTEM not in profile["system"]:
            profile["system"] += "\n" + FOUR_STAGE_SYSTEM
        profile["stages"]["export_files"] = profile["stages"]["export_files"].replace(
            OUTPUT_PROMPT, DURATION_OUTPUT_PROMPT
        )
        for stage, text in SUPPLEMENTS.items():
            if text not in profile["stages"][stage]:
                profile["stages"][stage] += "\n" + text
    return validate(config)


def prompt_pack(config, revision):
    selected = config.get("model_prompting")
    source = selected["profiles"][selected["base_model"]] if selected else config["prompts"]
    prompts = copy.deepcopy(source)
    if config.get("identity_policy") == "preserve_visual_ids":
        prompts["stages"].pop("identity_repair", None)
        prompts["stages"].pop("identity_review", None)
    pack = {
        "version": f"langgraph-prompts-{revision}",
        **prompts,
        "published_templates": {},
        "instruction_role": "system",
    }
    if selected:
        pack.update(
            base_model=selected["base_model"],
            analysis_basis="video_pixels_only",
            profile_version=VISUAL_PROMPT_VERSION,
        )
    if config.get("video_context_policy"):
        pack["video_context_prompts"] = copy.deepcopy(config["video_context_prompts"])
    return {**pack, "sha256": digest(pack)}

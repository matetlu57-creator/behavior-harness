"""Narrow replay compatibility for Vertex's bare agentic navigation signatures."""

import copy
import json

from .domain import DomainError
from .store import encode
from .workflow_prompts import digest

ARGON_UNSIGNED_TOOL_POLICY = "vertex_argon_unsigned_tool_fresh_session_v1"


def prepare_vertex_replay(payload, profile):
    target = (
        profile.get("model"),
        profile.get("api_version"),
        profile.get("media_processing"),
    )
    if target == ("gemini-4-argon", "v1beta1", "AGENTIC"):
        projected, receipt = _fresh_argon_tool_session(payload)
        if receipt:
            return projected, receipt
    # Both profiles returned metadata-only Parts after native video navigation.
    # Keep signed empty text and function calls in their original payload Parts.
    if target not in (
        ("gemini-3.8-flash", "v1beta1", "AGENTIC"),
        ("gemini-4-argon", "v1beta1", "AGENTIC"),
    ):
        return payload, None
    contents, omitted = [], []
    for ci, content in enumerate(payload["contents"]):
        parts = []
        for pi, part in enumerate(content.get("parts", [])):
            if content.get("role") == "model" and set(part) == {"thoughtSignature"}:
                omitted.append(
                    {
                        "content_index": ci,
                        "part_index": pi,
                        "part_sha256": digest(part),
                        "reason": "vertex_agentic_signature_without_payload",
                    }
                )
            else:
                parts.append(part)
        if parts:
            contents.append({**content, "parts": parts})
    if not omitted:
        return payload, None
    projected = copy.deepcopy({**payload, "contents": contents})
    return projected, {
        "policy": "vertex_agentic_bare_signature_projection_v1",
        "original_contents_sha256": digest(payload["contents"]),
        "sent_contents_sha256": digest(projected["contents"]),
        "omitted_parts": omitted,
        "raw_response_and_existing_checkpoints_preserved": True,
    }


def _fresh_argon_tool_session(payload):
    """Replace an unreplayable closed tool step with sourced application facts.

    The provider emitted no signature on any function-call Part in this turn.
    Separate opaque signatures cannot safely be assigned to those calls. This
    starts a new native session; the original payload remains the audit source.
    """
    contents = payload["contents"]
    all_calls = [
        part
        for content in contents
        if content.get("role") == "model"
        for part in content.get("parts", [])
        if "functionCall" in part
    ]
    if not all_calls:
        return payload, None
    context, context_index = None, None
    for index in range(len(contents) - 1, -1, -1):
        content = contents[index]
        if content.get("role") != "user":
            continue
        for part in reversed(content.get("parts", [])):
            if not isinstance(part.get("text"), str):
                continue
            try:
                value = json.loads(part["text"])
            except ValueError:
                continue
            if isinstance(value, dict) and isinstance(value.get("application_context"), dict):
                context, context_index = value["application_context"], index
                break
        if context is not None:
            break
    if context is None:
        if any("thoughtSignature" in part for part in all_calls):
            return payload, None
        raise DomainError(
            "无签名工具续接缺少当前任务上下文，未派发。", "VERTEX_UNSIGNED_TOOL_RECOVERY_INVALID"
        )
    current_calls = [
        part
        for content in contents[context_index + 1 :]
        if content.get("role") == "model"
        for part in content.get("parts", [])
        if "functionCall" in part
    ]
    # A signed first parallel call legitimately covers later unsigned calls.
    if not current_calls or any("thoughtSignature" in part for part in current_calls):
        return payload, None

    pending, tool_observations, model_observations, videos = [], [], [], []
    replying = False
    for content in contents:
        role = content.get("role")
        raw_sha = digest(content)
        for part in content.get("parts", []):
            if role == "model":
                if "functionCall" in part:
                    call = part["functionCall"]
                    if (
                        replying
                        or not isinstance(call, dict)
                        or not isinstance(call.get("id"), str)
                        or not call["id"]
                        or not isinstance(call.get("name"), str)
                        or not call["name"]
                        or not isinstance(call.get("args"), dict)
                        or any(c[0]["id"] == call["id"] for c in pending)
                    ):
                        raise DomainError(
                            "无签名工具调用缺少唯一对应或并行步骤未闭合，未派发。",
                            "VERTEX_UNSIGNED_TOOL_RECOVERY_INVALID",
                        )
                    pending.append((call, raw_sha))
                if part.get("text") and not part.get("thought"):
                    model_observations.append(
                        {
                            "text": part["text"],
                            "text_sha256": digest(part["text"]),
                            "status": "model_proposed_unreviewed",
                            "raw_content_sha256": raw_sha,
                        }
                    )
            elif role == "user" and "functionResponse" in part:
                response = part["functionResponse"]
                if (
                    not pending
                    or not isinstance(response, dict)
                    or response.get("id") != pending[0][0]["id"]
                    or response.get("name") != pending[0][0]["name"]
                    or not isinstance(response.get("response"), dict)
                ):
                    raise DomainError(
                        "工具结果未按原调用ID、名称和顺序完整闭合，未派发。",
                        "VERTEX_UNSIGNED_TOOL_RECOVERY_INVALID",
                    )
                call, call_sha = pending.pop(0)
                replying = bool(pending)
                tool_observations.append(
                    {
                        "call_id": call["id"],
                        "name": call["name"],
                        "arguments": call["args"],
                        "arguments_sha256": digest(call["args"]),
                        "result": response["response"],
                        "result_sha256": digest(response["response"]),
                        "raw_content_sha256": call_sha,
                        "response_content_sha256": raw_sha,
                    }
                )
            elif role == "user":
                if pending:
                    raise DomainError(
                        "工具结果尚未闭合，不能改为新的任务消息。", "VERTEX_UNSIGNED_TOOL_RECOVERY_INVALID"
                    )
                if part.get("fileData", {}).get("mimeType") == "video/mp4":
                    if part.get("mediaProcessing") != "AGENTIC":
                        raise DomainError(
                            "原视频动态处理模式不一致，未派发。", "VERTEX_UNSIGNED_TOOL_RECOVERY_INVALID"
                        )
                    if part not in videos:
                        videos.append(part)
    if pending or not videos:
        raise DomainError(
            "工具结果未闭合或缺少同一原视频，未建立新会话。", "VERTEX_UNSIGNED_TOOL_RECOVERY_INVALID"
        )

    context = copy.deepcopy(context)
    previous = context.get("provider_context_recovery", {})
    if (
        not isinstance(previous, dict)
        or previous.get("policy", ARGON_UNSIGNED_TOOL_POLICY) != ARGON_UNSIGNED_TOOL_POLICY
        or type(previous.get("recovery_count", 0)) is not int
        or previous.get("recovery_count", 0) < 0
        or any(
            not isinstance(previous.get(key, []), list)
            for key in ("completed_tool_observations", "model_observations", "history_sources")
        )
    ):
        raise DomainError("原派生上下文回执无效，未覆盖已有事实。", "VERTEX_UNSIGNED_TOOL_RECOVERY_INVALID")
    original_sha = digest(contents)
    recovery = {
        **previous,
        "policy": ARGON_UNSIGNED_TOOL_POLICY,
        "native_state_preserved": False,
        "recovery_count": previous.get("recovery_count", 0) + 1,
        "original_contents_sha256": original_sha,
        "history_sources": [*previous.get("history_sources", []), {"original_contents_sha256": original_sha}],
        "completed_tool_observations": [
            *previous.get("completed_tool_observations", []),
            *tool_observations,
        ],
        "model_observations": [*previous.get("model_observations", []), *model_observations],
    }
    context["provider_context_recovery"] = recovery
    projected = copy.deepcopy(payload)
    projected["contents"] = [
        {
            "role": "user",
            "parts": [*copy.deepcopy(videos), {"text": encode({"application_context": context})}],
        }
    ]
    return projected, {
        "policy": ARGON_UNSIGNED_TOOL_POLICY,
        "reason": "provider_returned_unsigned_function_call",
        "native_state_preserved": False,
        "recovery_count": recovery["recovery_count"],
        "original_contents_sha256": original_sha,
        "sent_contents_sha256": digest(projected["contents"]),
        "closed_call_refs": [
            {key: value for key, value in observation.items() if key not in {"arguments", "result"}}
            for observation in tool_observations
        ],
        "raw_signatures_preserved_in_original_records": True,
        "raw_response_and_existing_checkpoints_preserved": True,
    }

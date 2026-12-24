"""Google SDK transport for one Gemini-only, checkpointed application agent.

LangGraph owns the loop. This adapter sends one paid create at a time and uses
server interaction IDs, rather than reconstructing opaque video signatures.
"""

import copy
import json
import time
from pathlib import Path

from .candidate_provider import VertexCandidateProvider
from .domain import DomainError
from .gcs_transport import TransportError
from .store import encode
from .workflow_prompts import digest
from .agent_faults import PROTOCOL, JSON_TOOL_PROTOCOL

RUNTIME = "google_sdk_interactions_v1"
MODEL = "gemini-3.8-flash"


def json_schema(value):
    """Convert the existing Vertex schema dialect at the SDK boundary."""
    if isinstance(value, list):
        return [json_schema(v) for v in value]
    if not isinstance(value, dict):
        return value
    result = {k: json_schema(v) for k, v in value.items() if k != "nullable"}
    if isinstance(result.get("type"), str):
        result["type"] = result["type"].lower()
    if value.get("nullable"):
        result = {"anyOf": [result, {"type": "null"}]}
    return result


def interaction_request(payload, profile, binding, *, protocol=None):
    contents = payload["contents"]
    previous, boundary = None, -1
    for index, content in enumerate(contents):
        if ref := content.get("sdkInteraction"):
            if ref["binding"] != binding or ref["model"] != MODEL:
                raise DomainError("服务端会话不属于本次冻结任务。", "SDK_CONTEXT_BINDING_INVALID")
            previous, boundary = ref["id"], index
    steps = []
    for content in contents[boundary + 1 :]:
        if content.get("role") == "model":
            continue
        if content["role"] != "user":
            raise DomainError("新SDK会话不可接续旧REST原生历史。", "SDK_CONTEXT_BINDING_INVALID")
        blocks = []
        for part in content["parts"]:
            if "functionResponse" in part:
                if blocks:
                    steps.append({"type": "user_input", "content": blocks})
                    blocks = []
                response = part["functionResponse"]
                encoded = encode(response["response"])
                envelope = (
                    protocol == JSON_TOOL_PROTOCOL
                    or payload.get("sdk_runtime_options", {}).get("tool_result_encoding") == "json_envelope"
                )
                if envelope:
                    # The provider bridge rejects empty Struct/List values in parsed
                    # tool JSON. Keep the entire original value in one lossless string.
                    encoded = encode({"tool_result_json": encoded})
                steps.append(
                    {
                        "type": "function_result",
                        "call_id": response["id"],
                        "name": response["name"],
                        "result": [{"type": "text", "text": encoded}]
                        if protocol == PROTOCOL or envelope
                        else encoded,
                        "is_error": bool(response["response"].get("error")),
                    }
                )
            elif "text" in part:
                blocks.append({"type": "text", "text": part["text"]})
            elif "fileData" in part:
                file = part["fileData"]
                if part.get("mediaProcessing") != "AGENTIC" or not file["fileUri"].startswith("gs://"):
                    raise DomainError("SDK整片输入须为本次私有GCS动态视频。", "SDK_VIDEO_INPUT_INVALID")
                blocks.append(
                    {
                        "type": "video",
                        "uri": file["fileUri"],
                        "mime_type": file["mimeType"],
                        "processing": "agentic",
                    }
                )
        if blocks:
            steps.append({"type": "user_input", "content": blocks})
    config = payload["generationConfig"]
    tools = [
        {
            "type": "function",
            "name": f["name"],
            "description": f.get("description", ""),
            "parameters": json_schema(f["parameters"]),
        }
        for tool in payload.get("tools", [])
        for f in tool.get("functionDeclarations", [])
    ]
    if payload.get("toolConfig", {}).get("functionCallingConfig", {}).get("mode") == "NONE":
        tools = []
    request = {
        "model": profile["model"],
        "input": steps,
        "background": payload.get("sdk_runtime_options", {}).get("background", True),
        "store": payload.get("sdk_runtime_options", {}).get("store", True),
        "system_instruction": "\n".join(p.get("text", "") for p in payload["systemInstruction"]["parts"]),
        "tools": tools,
        "response_format": {
            "type": "text",
            "mime_type": "application/json",
            "schema": json_schema(config["responseSchema"]),
        },
        "generation_config": {
            "max_output_tokens": config["maxOutputTokens"],
            "thinking_level": config.get("thinkingConfig", {}).get("thinkingLevel", "MEDIUM").lower(),
            "thinking_summaries": "none",
        },
        **({"previous_interaction_id": previous} if previous else {}),
    }
    if payload.get("sdk_runtime_options", {}).get("output_mode") == "json_text":
        target_schema = request.pop("response_format")["schema"]
        request["input"].append(
            {
                "type": "user_input",
                "content": [
                    {
                        "type": "text",
                        "text": "本轮云端结构化输出格式已取消以恢复协议。仍须严格输出本Schema的JSON；本地审核规则保持不变。"
                        + encode(target_schema),
                    }
                ],
            }
        )
    return request


def response_body(raw, binding, request_sha256, *, request=None):
    """Normalize public output for the existing graph; archive raw usage unchanged."""
    parts = []
    steps = raw.get("steps", [])
    answered = {s["call_id"] for s in steps if s["type"] == "function_result"}
    # GET returns a chronological stored resource, including prior calls/results
    # and model-output fragments. Only the latest input boundary owns new text.
    boundary = max(
        (i for i, s in enumerate(steps) if s["type"] in {"user_input", "function_result"}), default=-1
    )
    for index, step in enumerate(steps):
        if (
            step["type"] == "function_call"
            # A completed video-processing turn can still contain a client tool
            # request. Its unanswered call, not the top-level label, owns routing.
            and raw["status"] in {"requires_action", "completed"}
            and step["id"] not in answered
        ):
            parts.append(
                {"functionCall": {"id": step["id"], "name": step["name"], "args": step["arguments"]}}
            )
        elif step["type"] == "model_output" and index > boundary:
            parts += [{"text": c["text"]} for c in step.get("content", []) if c["type"] == "text"]
    if not parts and raw.get("output_text"):
        parts = [{"text": raw["output_text"]}]
    usage = raw.get("usage", {})
    fields = {
        "total_input_tokens": "promptTokenCount",
        "total_output_tokens": "candidatesTokenCount",
        "total_thought_tokens": "thoughtsTokenCount",
        "total_tool_use_tokens": "toolUsePromptTokenCount",
        "total_cached_tokens": "cachedContentTokenCount",
        "total_tokens": "totalTokenCount",
    }
    normalized = {dest: usage[key] for key, dest in fields.items() if key in usage}
    identifier = raw.get("id")
    stored = isinstance(identifier, str) and bool(identifier)
    if not stored and not (
        request is not None
        and request.get("store") is False
        and request.get("background") is False
        and not request.get("previous_interaction_id")
        and not request.get("tools")
        and raw.get("status") == "completed"
        and parts
        and all(set(p) == {"text"} for p in parts)
        and any(p["text"].strip() for p in parts)
    ):
        raise TransportError("sdk_create_missing_id_no_retry")
    stored_resumable = stored and raw.get("status") in {"completed", "requires_action"}
    ref = {
        "id": identifier,
        "model": MODEL,
        "binding": binding,
        "context_input_tokens": usage.get("initial_input_tokens", usage.get("total_input_tokens", 0))
        + usage.get("total_output_tokens", 0)
        + usage.get("total_thought_tokens", 0),
        "context_size_basis": "initial_input_plus_output_and_thought"
        if "initial_input_tokens" in usage
        else "conservative_total_input_plus_output_and_thought",
    }
    return {
        "candidates": [
            {
                "finishReason": "STOP" if raw["status"] in {"completed", "requires_action"} else "OTHER",
                # store=false can return completed text without a resumable server ID.
                "content": {
                    "role": "model",
                    "parts": parts,
                    **({"sdkInteraction": ref} if stored_resumable else {}),
                },
            }
        ],
        "usageMetadata": normalized,
        "modelVersion": raw.get("model"),
        "sdk_interaction": {
            "id": identifier,
            "status": raw["status"],
            "request_sha256": request_sha256,
            "raw_response": raw,
            "history_projection": {
                "policy": "current_turn_unanswered_tools_v2",
                "input_boundary": boundary,
                "answered_tool_calls_excluded": len(answered),
            },
            "cache_usage_reported": "total_cached_tokens" in usage,
            "cached_tokens": usage.get("total_cached_tokens"),
        },
    }


class SdkInteractionProvider(VertexCandidateProvider):
    """Keep GCS/authentication and ledger hooks; replace model transport only."""

    def __init__(self, *args, sdk_factory=None, poll_interval=3, **kwargs):
        super().__init__(*args, **kwargs)
        if self.profile["model"] != MODEL or self.profile["api_version"] != "v1beta1":
            raise DomainError("新智能体只允许冻结的Gemini 3.8 Flash路由。", "SDK_MODEL_INVALID")
        self.sdk_factory, self.poll_interval = sdk_factory, poll_interval
        self.read_seconds = 600

    def __enter__(self):
        super().__enter__()
        from .google_sdk import GoogleSdkTransport

        factory = self.sdk_factory or GoogleSdkTransport
        token = self.client.headers["Authorization"].split(" ", 1)[1]
        self.sdk = factory(self.settings, self.profile, self.client, token)
        return self

    def __exit__(self, *args):
        if hasattr(self, "sdk"):
            self.sdk.close()
        super().__exit__(*args)

    def configure_session(self, snapshot):
        self.protocol = snapshot["plan"].get("sdk_protocol")
        self.binding = digest(
            {
                "run_id": snapshot["run_id"],
                "authorization": snapshot["authorization_sha256"],
                "input_hashes": snapshot["plan"]["input_hashes"],
            }
        )

    def set_read_timeout(self, seconds):
        super().set_read_timeout(seconds)
        self.read_seconds = seconds

    def prepare_call(self, payload, folder, **_):
        self.folder = Path(folder)
        self.request = interaction_request(payload, self.profile, self.binding, protocol=self.protocol)
        self.payload_sha = digest(payload)
        request_hash = digest(self.request)
        existing = self.folder / "sdk-request.json"
        if existing.exists() and digest(json.loads(existing.read_text(encoding="utf-8"))) != request_hash:
            raise DomainError("已保存SDK请求变化，未续接。", "SDK_CONTEXT_BINDING_INVALID")
        existing.write_text(encode(self.request), encoding="utf-8")
        return {
            "transport": RUNTIME,
            "sdk": "google-genai==2.34.0",
            "request_sha256": request_hash,
            "previous_interaction_id": self.request.get("previous_interaction_id"),
            "store": self.request["store"],
            "background": self.request["background"],
            "protocol": self.protocol,
            "continuation_policy": "background_single_create_without_sdk_loop"
            if self.request["background"]
            else "foreground_single_create_without_sdk_loop",
            "sdk_automatic_retries": 0,
            "explicit_cache_created": False,
        }

    def count(self, payload, *, baseline_fps=8.0):
        clean = copy.deepcopy(payload)
        for content in clean["contents"]:
            content.pop("sdkInteraction", None)
        body = self.sdk.count(clean, baseline_fps=baseline_fps)
        self.preflight_receipt = {
            "mode": "STATIC",
            "baseline_fps": baseline_fps,
            "agentic_usage_predicted": False,
            "transport": "google_genai_sdk",
            "opaque_server_state_counted": False,
        }
        return body.get("totalTokens")

    def generate(self, payload):
        return self._generate(payload, allow_create=True)

    def poll_existing(self, payload):
        return self._generate(payload, allow_create=False)

    def inspect_interaction(self, identifier):
        """One model-selected read; it cannot create or continue an interaction."""
        return self.sdk.get(identifier)

    def _generate(self, payload, *, allow_create):
        if digest(payload) != self.payload_sha:
            raise DomainError("SDK请求与账本不一致。", "SDK_CONTEXT_BINDING_INVALID")
        saved = self.folder / "sdk-create-response.json"
        if saved.exists():
            raw = json.loads(saved.read_text(encoding="utf-8"))
        else:
            if not allow_create:
                raise DomainError("没有已保存的服务端会话ID，只读恢复禁止生成。", "SDK_POLL_RESUME_BLOCKED")
            raw = self.sdk.create(self.request)
            saved.write_text(encode(raw), encoding="utf-8")
        if raw["status"] in {"queued", "in_progress"} and (
            not isinstance(raw.get("id"), str) or not raw["id"]
        ):
            raise TransportError("sdk_create_missing_id_no_retry")
        deadline = time.monotonic() + self.read_seconds
        while raw["status"] in {"queued", "in_progress"}:
            if time.monotonic() >= deadline:
                raise TransportError("sdk_poll_pending", cause_type="PollDeadline")
            # Polling this known ID never creates another model interaction.
            time.sleep(self.poll_interval)
            try:
                raw = self.sdk.get(raw["id"])
            except TransportError as exc:
                raise TransportError("sdk_poll_pending", exc.http_status, cause_type=exc.cause_type) from exc
            (self.folder / "sdk-poll-response.json").write_text(encode(raw), encoding="utf-8")
        return response_body(raw, self.binding, digest(self.request), request=self.request)

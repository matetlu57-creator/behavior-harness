"""Vertex file-URI adapter for explicitly authorized conversation runs, without probe reuse."""

import base64
import hashlib
import importlib.util
import os
import re
import copy
import time
import httpx
from functools import lru_cache
from pathlib import Path
from urllib.parse import quote

from . import gcs_transport as transport
from .config import ROOT, data_root
from .domain import DomainError
from .provider_profile import current_profile, model_base, validate_profile

MODEL = "gemini-3.8-flash"
MAX_OUTPUT_TOKENS = 8192
MAX_UPLOAD_BYTES = 100 * 1024 * 1024
PRICE_SOURCE = "https://cloud.google.com/gemini-enterprise-agent-platform/generative-ai/pricing"


def cloud_settings():
    try:
        return transport.load_config(data_root() / "cloud_storage.json")
    except (OSError, ValueError, KeyError):
        raise DomainError(
            "本机私有 Cloud Storage 尚未配置，请在高级设置检查云端配置。", "CLOUD_NOT_CONFIGURED", 409
        ) from None


@lru_cache(maxsize=1)
def _auth_helper():
    path = ROOT / "scripts/vertex_cloud.py"
    spec = importlib.util.spec_from_file_location("mouse_harness_isolated_adc_helper", path)
    if spec is None or spec.loader is None:
        raise DomainError("本机 ADC 助手不可用。", "AUTH_UNAVAILABLE", 503)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def access_token(settings):
    if os.environ.get("MOUSE_HARNESS_AUTH_MODE") == "compute_metadata":
        from .cloud_auth import access_token as metadata_access_token

        return metadata_access_token()
    helper = _auth_helper()
    try:
        vertex = helper.load_settings()
        if vertex["project_id"] != settings["project_id"]:
            raise ValueError("project mismatch")
        return helper.access_token(vertex)
    except (ValueError, OSError):
        raise DomainError(
            "Google 本机授权不可用或项目不一致，请重新检查登录；不要发送密钥。", "AUTH_UNAVAILABLE", 503
        ) from None


def pricing_snapshot(model=MODEL):
    # Promotional rates are provided as later credits. Reserve the undiscounted
    # list rate so neither a promotion nor the user's welcome credit is assumed.
    if model == "gemini-4-argon":
        return {
            "model": model,
            "input_per_million_usd": 4.0,
            "output_per_million_usd": 20.0,
            "cached_input_per_million_usd": 0.20,
            "source": PRICE_SOURCE,
            "tier": "global_standard",
            "credit_application_verified": False,
            "pricing_basis": "undiscounted_list_rate_no_credits_assumed",
            "usage_cost_basis": "conservative_standard_input_rate_cached_tokens_not_discounted",
        }
    if model != MODEL:
        raise DomainError("当前模型没有核验过的计价快照。", "MODEL_PRICING_UNAVAILABLE")
    return {
        "input_per_million_usd": 1.5,
        "output_per_million_usd": 7.5,
        "source": PRICE_SOURCE,
        "tier": "global_standard",
        "credit_application_verified": False,
        "pricing_basis": "undiscounted_list_rate_no_credits_assumed",
    }


def reserve_estimate(input_tokens, pricing, *, output_tokens=MAX_OUTPUT_TOKENS, input_passes=1):
    # Both approved models use a 1,048,576-token context and a 65,536 output cap.
    # Freeze each model's standard rates separately; leave room for output.
    if type(output_tokens) is not int or not 1 <= output_tokens <= 65536 or input_passes not in (1, 2):
        raise DomainError("模型输出额度或原生视频预留系数无效。", "TOKEN_LIMIT")
    if type(input_tokens) is not int or not 0 < input_tokens <= 1048576 - output_tokens:
        raise DomainError("该证据块的输入 token 数无效或超过模型上下文上限。", "TOKEN_LIMIT")
    return round(
        (
            input_passes * input_tokens * pricing["input_per_million_usd"]
            + input_passes * output_tokens * pricing["output_per_million_usd"]
        )
        / 1_000_000
        * 1.2,
        9,
    )


def usage_cost(body, pricing):
    usage = body.get("usageMetadata")
    if not isinstance(usage, dict):
        return None
    values = [
        usage.get("promptTokenCount"),
        usage.get("candidatesTokenCount"),
        usage.get("thoughtsTokenCount", 0),
        usage.get("toolUsePromptTokenCount", 0),
    ]
    if any(type(value) is not int or value < 0 for value in values):
        return None
    return round(
        (
            (values[0] + values[3]) * pricing["input_per_million_usd"]
            + (values[1] + values[2]) * pricing["output_per_million_usd"]
        )
        / 1_000_000,
        9,
    )


class VertexCandidateProvider:
    mode = "vertex_ai"

    def __init__(self, settings, *, profile=None, token_getter=access_token, http_transport=None):
        self.settings = transport.validate_config(settings)
        self.profile = validate_profile(profile if profile is not None else current_profile())
        self.token_getter, self.http_transport = token_getter, http_transport
        self.client = None
        self.stream_responses = False

    def __enter__(self):
        self.client = transport.create_client(self.token_getter(self.settings), self.http_transport)
        self._token_refreshed_at = time.monotonic()
        self.client.event_hooks["request"].append(self._refresh_authorization)
        return self

    def _refresh_authorization(self, request):
        # A full-resolution resumable upload can exceed an access token's lifetime.
        is_cloud_mode = os.environ.get("MOUSE_HARNESS_AUTH_MODE") == "compute_metadata"
        if is_cloud_mode or (time.monotonic() - self._token_refreshed_at >= 45 * 60):
            token = self.token_getter(self.settings)
            self.client.headers["Authorization"] = f"Bearer {token}"
            request.headers["Authorization"] = f"Bearer {token}"
            self._token_refreshed_at = time.monotonic()

    def __exit__(self, *args):
        if self.client:
            self.client.close()

    def upload(self, path, run_id, attempt_id, before_dispatch):
        if any(not re.fullmatch(r"[a-f0-9]{32}", value) for value in (run_id, attempt_id)):
            raise DomainError("分析对象编号无效。")
        path = Path(path)
        if not path.is_file() or path.suffix != ".mp4" or not 0 < path.stat().st_size <= MAX_UPLOAD_BYTES:
            raise DomainError("派生证据视频须为 100 MiB 内的 MP4。", "UPLOAD_LIMIT")
        if transport.inspect_bucket(self.client, self.settings)["state"] != "ready":
            raise DomainError("私有桶及项目归属核验未通过，未上传素材。", "PRIVATE_BUCKET_UNVERIFIED", 409)
        name = f"conversation-analysis/{run_id}/{attempt_id}.mp4"
        uri = f"gs://{self.settings['bucket_name']}/{name}"
        digest = hashlib.md5(usedforsecurity=False)
        sha = hashlib.sha256()
        size = path.stat().st_size
        expected_sha = hashlib.sha256(path.read_bytes()).hexdigest()
        with path.open("rb") as stream:
            if stream.read(8)[4:8] != b"ftyp":
                raise DomainError("证据视频不具有 MP4 签名。")
            stream.seek(0)

            def blocks():
                remaining = size
                while remaining:
                    block = stream.read(min(262144, remaining))
                    if not block:
                        raise ValueError("file changed")
                    remaining -= len(block)
                    digest.update(block)
                    sha.update(block)
                    yield block
                if stream.read(1):
                    raise ValueError("file changed")

            before_dispatch(uri)
            body = transport.request_json(
                self.client,
                "POST",
                f"https://storage.googleapis.com/upload/storage/v1/b/{self.settings['bucket_name']}/o",
                params={
                    "uploadType": "media",
                    "name": name,
                    "ifGenerationMatch": "0",
                    "fields": "bucket,name,generation,size,md5Hash",
                },
                content=blocks(),
                headers={"Content-Type": "video/mp4", "Content-Length": str(size)},
            )
        if (
            body.get("bucket") != self.settings["bucket_name"]
            or body.get("name") != name
            or str(body.get("size")) != str(size)
            or not re.fullmatch(r"[1-9]\d*", str(body.get("generation", "")))
            or body.get("md5Hash") != base64.b64encode(digest.digest()).decode("ascii")
            or sha.hexdigest() != expected_sha
        ):
            raise transport.TransportError("upload_receipt_unverified_no_retry")
        return uri

    def count(self, payload, *, baseline_fps=8.0):
        self._check_video_mode(payload)
        if type(baseline_fps) not in (int, float) or not 0 < baseline_fps <= 24:
            raise DomainError("静态预检帧率须在0到24之间。", "PREFLIGHT_INVALID")
        contents = copy.deepcopy(payload["contents"])
        for content in contents:
            for part in content.get("parts", []):
                if (
                    part.get("fileData", {}).get("mimeType") == "video/mp4"
                    and part.get("mediaProcessing") == "AGENTIC"
                ):
                    # Agentic navigation depends on the answer. This is only a static
                    # budget baseline, never a claim about frames actually inspected.
                    part["mediaProcessing"] = "STATIC"
                    part["videoMetadata"] = {"fps": baseline_fps}
        self.preflight_receipt = {
            "api_version": self.profile["api_version"],
            "mode": "STATIC",
            "baseline_fps": baseline_fps,
            "agentic_usage_predicted": False,
        }
        body = transport.request_json(
            self.client,
            "POST",
            model_base(self.settings, self.profile) + ":countTokens",
            json_body={
                "contents": contents,
                "systemInstruction": payload["systemInstruction"],
                **(
                    {
                        "tools": copy.deepcopy(payload["tools"]),
                        "generationConfig": copy.deepcopy(payload["generationConfig"]),
                    }
                    if "tools" in payload
                    else {}
                ),
            },
        )
        return body.get("totalTokens")

    def upload_whole(self, path, run_id, attempt_id, before_dispatch):
        from .gcs_resumable import upload_whole

        return upload_whole(
            self.client,
            self.settings,
            path,
            run_id,
            attempt_id,
            before_dispatch,
            progress=getattr(self, "upload_progress", None),
        )

    def set_upload_progress(self, callback):
        self.upload_progress = callback

    def enable_streaming(self):
        self.stream_responses = True

    def verify_existing_upload(self, path, uri):
        prefix = f"gs://{self.settings['bucket_name']}/"
        if not uri.startswith(prefix) or not re.fullmatch(
            r"conversation-analysis/[a-f0-9]{32}/[a-f0-9]{32}\.mp4", uri[len(prefix) :]
        ):
            raise DomainError("复用证据必须位于本项目现有私有桶。", "EVIDENCE_REUSE_INVALID")
        if transport.inspect_bucket(self.client, self.settings)["state"] != "ready":
            raise DomainError("复用证据的私有桶核验未通过。", "PRIVATE_BUCKET_UNVERIFIED")
        name = uri[len(prefix) :]
        body = transport.request_json(
            self.client,
            "GET",
            f"https://storage.googleapis.com/storage/v1/b/{self.settings['bucket_name']}/o/{quote(name, safe='')}",
            params={"fields": "bucket,name,generation,size,md5Hash"},
        )
        path = Path(path)
        with path.open("rb") as stream:
            expected_md5 = base64.b64encode(
                hashlib.file_digest(stream, lambda: hashlib.md5(usedforsecurity=False)).digest()
            ).decode("ascii")
        if not (
            body.get("bucket") == self.settings["bucket_name"]
            and body.get("name") == name
            and str(body.get("size")) == str(path.stat().st_size)
            and re.fullmatch(r"[1-9]\d*", str(body.get("generation", "")))
            and body.get("md5Hash") == expected_md5
        ):
            raise DomainError("已上传证据与本地哈希绑定文件不一致。", "EVIDENCE_REUSE_INVALID")
        return {"uri": uri, **body}

    def generate(self, payload):
        self._check_video_mode(payload)
        body = transport.request_json(
            self.client,
            "POST",
            model_base(self.settings, self.profile)
            + (":streamGenerateContent" if self.stream_responses else ":generateContent"),
            json_body=payload,
            # Stream progress can outlive the socket's inactivity timeout.
            # Keep HTTP read inactivity bounded without cutting off active data.
            max_response_seconds=None if self.stream_responses else max(150, self.client.timeout.read),
            array_response=self.stream_responses,
        )
        if not self.stream_responses:
            return body
        return collect_stream(body)

    def set_read_timeout(self, seconds):
        if type(seconds) is not int or not 120 <= seconds <= 600 or self.client is None:
            raise DomainError("模型等待时间配置无效。", "PROVIDER_TIMEOUT_INVALID")
        # Real preflights exhausted the 10-second proxy/TLS connection window.
        # Allow that handshake more time without retrying either API operation.
        self.client.timeout = httpx.Timeout(connect=30, read=seconds, write=120, pool=10)

    def _check_video_mode(self, payload):
        for content in payload.get("contents", []):
            for part in content.get("parts", []):
                if part.get("fileData", {}).get("mimeType") != "video/mp4":
                    continue
                actual = part.get("mediaProcessing", "STATIC")
                if actual != self.profile["media_processing"] or (
                    actual == "AGENTIC" and "fps" in part.get("videoMetadata", {})
                ):
                    raise DomainError("请求视频模式与已确认配置不同，未发送。", "PROVIDER_PROFILE_MISMATCH")


def collect_stream(chunks):
    """Keep ordered native parts and the last cumulative usage, never sum chunks."""
    merged, candidate = {}, {"content": {"role": "model", "parts": []}}
    terminal = False
    for chunk in chunks:
        if not isinstance(chunk, dict) or "error" in chunk:
            raise transport.TransportError("incomplete_model_stream_no_retry")
        choices = chunk.get("candidates", [])
        if not isinstance(choices, list) or len(choices) > 1:
            raise transport.TransportError("incomplete_model_stream_no_retry")
        for choice in choices:
            if not isinstance(choice, dict):
                raise transport.TransportError("incomplete_model_stream_no_retry")
            if choice.get("index", 0) != 0 or not isinstance(choice.get("content", {}), dict):
                raise transport.TransportError("incomplete_model_stream_no_retry")
            if terminal and choice.get("content", {}).get("parts"):
                raise transport.TransportError("incomplete_model_stream_no_retry")
            if choice.get("finishReason"):
                terminal = True
                merged.pop("usageMetadata", None)
            candidate.update({k: copy.deepcopy(v) for k, v in choice.items() if k != "content"})
            content = choice.get("content", {})
            candidate["content"].update({k: copy.deepcopy(v) for k, v in content.items() if k != "parts"})
            parts = content.get("parts", [])
            if not isinstance(parts, list) or any(not isinstance(p, dict) for p in parts):
                raise transport.TransportError("incomplete_model_stream_no_retry")
            candidate["content"]["parts"].extend(copy.deepcopy(parts))
        merged.update({k: copy.deepcopy(v) for k, v in chunk.items() if k != "candidates"})
    if not candidate.get("finishReason"):
        raise transport.TransportError("incomplete_model_stream_no_retry")
    return {**merged, "candidates": [candidate], "stream_chunks": copy.deepcopy(chunks)}

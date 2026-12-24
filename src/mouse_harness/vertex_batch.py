"""Vertex Batch wire contract. Pure codecs and an explicitly constructed REST adapter.

The application keeps cloud dispatch disabled until an authorized AGENTIC canary.
This module never discovers credentials or falls back to online generateContent.
"""

import copy
import json
import re

import httpx

from .domain import DomainError
from .store import encode
from .workflow_prompts import digest

MODEL = "gemini-3.8-flash"
PROFILE = {"model": MODEL, "api_version": "v1beta1", "media_processing": "AGENTIC"}
DOCS = "https://docs.cloud.google.com/vertex-ai/generative-ai/docs/multimodal/batch-prediction-gemini"
PRICE_SOURCE = "https://cloud.google.com/model-garden/pricing"
MAX_ROWS = 200000
MAX_BYTES = 1_000_000_000


def capabilities():
    return {
        "route": "vertex_batch_gcs",
        "model": MODEL,
        "api_version": "v1beta1",
        "media_processing": "AGENTIC",
        "documented_batch_support": True,
        "combined_agentic_batch_verified": False,
        "cloud_execution_enabled": False,
        "checked_on": "2026-10-29",
        "documentation": DOCS,
        "pricing": {
            "location": "global",
            "currency": "USD",
            "input_per_million_usd": 0.75,
            "output_per_million_usd": 3.75,
            "standard_input_per_million_usd": 1.5,
            "standard_output_per_million_usd": 7.5,
            "basis": "conservative_list_rate_without_promotion_or_credits",
            "source": PRICE_SOURCE,
            "credits_verified": False,
            "storage_network_excluded": True,
        },
        "max_rows_per_job": MAX_ROWS,
        "max_input_bytes": MAX_BYTES,
        "queue_expiry_hours": 72,
        "typical_processing_hours": 24,
        "blocking_reason": "需先完成真实小样本 Batch + AGENTIC 兼容验收，并单独确认素材、项目、私有桶、调用上限和预算。",
    }


def _without_null(value):
    # Vertex's echoed request can add optional null fields. Array order, native
    # signatures, tools and every non-null value remain part of the fingerprint.
    if isinstance(value, dict):
        return {k: _without_null(v) for k, v in value.items() if v is not None}
    if isinstance(value, list):
        return [_without_null(v) for v in value]
    return value


def request_hash(request):
    return digest(_without_null(request))


def input_jsonl(requests):
    if not requests or len(requests) > MAX_ROWS:
        raise DomainError("Batch 请求数量超出限制。", "BATCH_LIMIT")
    hashes = [request_hash(r) for r in requests]
    if len(set(hashes)) != len(hashes):
        raise DomainError("无法唯一对应的相同 Batch 请求，未提交。", "BATCH_DUPLICATE_REQUEST")
    value = "".join(encode({"request": r}) + "\n" for r in requests).encode("utf-8")
    if len(value) > MAX_BYTES:
        raise DomainError("Batch JSONL 超过 1 GB。", "BATCH_LIMIT")
    return value


def parse_output(value, expected):
    """Match echoed requests by fingerprint, never by output order or row number.

    expected maps wire-request fingerprint to a persistent local operation ID.
    Missing rows stay unresolved; a row error is never a negative behavior result.
    """
    found = {}
    try:
        if isinstance(value, bytes):
            value = value.decode("utf-8")
        for line in value.splitlines():
            if not line.strip():
                continue
            row = json.loads(line)
            if not isinstance(row, dict) or not isinstance(row.get("request"), dict):
                raise ValueError("missing echoed request")
            sha = request_hash(row["request"])
            if sha not in expected or sha in found:
                raise ValueError("unknown or duplicate echoed request")
            status = row.get("status")
            ok = status in (None, "", {}) or isinstance(status, dict) and status.get("code") == 0
            body = row.get("response")
            if ok and not isinstance(body, dict):
                raise ValueError("missing response")
            found[sha] = {
                "id": expected[sha],
                "state": "response_saved" if ok else "row_failed",
                "response": body if ok else None,
                "status": status,
            }
    except (UnicodeError, ValueError, TypeError) as exc:
        raise DomainError("Batch 输出与已冻结请求不匹配，整份输出未提交。", "BATCH_OUTPUT_INVALID") from exc
    for sha, identifier in expected.items():
        if sha not in found:
            found[sha] = {
                "id": identifier,
                "state": "outcome_unknown",
                "response": None,
                "status": "missing_row",
            }
    return list(found.values())


def fixture_request(payload, call_id):
    """Construct an unmistakable GCS-shaped fixture without uploading anything."""
    value = copy.deepcopy(payload)
    for content in value.get("contents", []):
        for part in content.get("parts", []):
            file = part.get("fileData", {})
            if file.get("fileUri", "").startswith("offline://"):
                file["fileUri"] = f"gs://offline-batch-fixture/{call_id}/synthetic.mp4"
    return value


def job_request(project, location, input_uri, output_uri, display_name, *, model=MODEL):
    if not re.fullmatch(r"[a-z][a-z0-9-]{4,61}[a-z0-9]", project):
        raise DomainError("Cloud 项目 ID 无效。", "BATCH_CONFIG_INVALID")
    if location not in {"global", "us", "eu"} or model != MODEL:
        raise DomainError("未验收的 Batch 模型或位置。", "BATCH_CONFIG_INVALID")
    for uri in (input_uri, output_uri):
        if not re.fullmatch(r"gs://[a-z0-9][a-z0-9._-]{1,220}[a-z0-9]/[^\s?#]+", uri):
            raise DomainError("Batch 输入输出必须使用私有 GCS 对象路径。", "BATCH_GCS_REQUIRED")
    host = "aiplatform.googleapis.com" if location == "global" else f"{location}-aiplatform.googleapis.com"
    return (
        f"https://{host}/v1beta1/projects/{project}/locations/{location}/batchPredictionJobs",
        {
            "displayName": display_name[:128],
            "model": f"publishers/google/models/{model}",
            "inputConfig": {"instancesFormat": "jsonl", "gcsSource": {"uris": [input_uri]}},
            "outputConfig": {"predictionsFormat": "jsonl", "gcsDestination": {"outputUriPrefix": output_uri}},
        },
    )


class VertexBatchClient:
    """No retries, credential discovery, uploads or synchronous model fallback.

    Intended for a later explicitly authorized live canary. The production batch
    endpoints do not construct this adapter in this offline release.
    """

    def __init__(self, project, location, token_supplier, *, client=None):
        self.project, self.location, self.token_supplier = project, location, token_supplier
        self.client = client or httpx.Client(timeout=60, transport=httpx.HTTPTransport(retries=0))
        self.owns_client = client is None

    def close(self):
        if self.owns_client:
            self.client.close()

    def create(self, input_uri, output_uri, display_name):
        endpoint, body = job_request(self.project, self.location, input_uri, output_uri, display_name)
        return self._request("POST", endpoint, body)

    def _job_url(self, name):
        prefix = f"projects/{self.project}/locations/{self.location}/batchPredictionJobs/"
        if (
            not isinstance(name, str)
            or not name.startswith(prefix)
            or not re.fullmatch(r"[a-zA-Z0-9_-]+", name[len(prefix) :])
        ):
            raise DomainError("Batch 作业回执越过了指定项目或位置。", "BATCH_JOB_INVALID")
        endpoint, _ = job_request(
            self.project, self.location, "gs://unused/input.jsonl", "gs://unused/output/", "read"
        )
        return endpoint + "/" + name[len(prefix) :]

    def get(self, name):
        return self._request("GET", self._job_url(name))

    def cancel(self, name):
        return self._request("POST", self._job_url(name) + ":cancel", {})

    def _request(self, method, url, body=None):
        try:
            result = self.client.request(
                method,
                url,
                json=body,
                headers={"Authorization": "Bearer " + self.token_supplier()},
            )
        except httpx.HTTPError as exc:
            raise DomainError(
                "Batch 操作回执未知；保留预留，禁止自动重发或改用实时接口。", "BATCH_OUTCOME_UNKNOWN", 409
            ) from exc
        if not result.is_success:
            # A server error can follow an accepted create; treating it as
            # undispatched would risk a second paid job after a retry.
            code = "BATCH_REJECTED" if 400 <= result.status_code < 500 else "BATCH_OUTCOME_UNKNOWN"
            raise DomainError(f"Batch 服务返回 HTTP {result.status_code}；未自动重试。", code, 409)
        try:
            value = result.json()
        except ValueError as exc:
            raise DomainError("Batch 回执无法解析，禁止自动重发。", "BATCH_OUTCOME_UNKNOWN", 409) from exc
        if not isinstance(value, dict):
            raise DomainError("Batch 回执结构未知，禁止自动重发。", "BATCH_OUTCOME_UNKNOWN", 409)
        if method == "POST" and not url.endswith(":cancel"):
            try:
                self._job_url(value.get("name", ""))
            except DomainError as exc:
                raise DomainError(
                    "Batch 创建已返回但作业名称未知，禁止自动重发。", "BATCH_OUTCOME_UNKNOWN", 409
                ) from exc
        return value

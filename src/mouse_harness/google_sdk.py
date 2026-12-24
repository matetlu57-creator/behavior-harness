"""Single-attempt official Google SDK transport; orchestration stays in LangGraph."""

import copy
import json
import re

import httpx
from google import genai
from google.genai import types
from google.oauth2.credentials import Credentials

from .domain import DomainError
from .gcs_transport import TransportError


class GoogleSdkTransport:
    def __init__(self, settings, profile, httpx_client, token):
        # Settings/profile are the already-authorized frozen plan, not new routing inputs.
        self.profile = dict(profile)
        self.client = httpx_client
        self._request_started = False
        self.sdk = genai.Client(
            enterprise=True,
            project=settings["project_id"],
            location="global",
            credentials=Credentials(token=token),
            http_options=types.HttpOptions(
                api_version=profile["api_version"],
                httpx_client=httpx_client,
                retry_options=types.HttpRetryOptions(attempts=1),
            ),
        )
        # In SDK 2.34.0 Interactions translates attempts=1 into one *retry*.
        # Its public retry strategy is needed in addition to the models setting.
        self.sdk.interactions.sdk_configuration.retry_config.strategy = "none"
        self.client.event_hooks["request"].append(self._retain_client_options)

    def _retain_client_options(self, request):
        self._request_started = True
        # CountTokens otherwise replaces all shared timeout components with None.
        # Run after the existing 45-minute refresh hook so the SDK's initial token
        # cannot overwrite the refreshed client Authorization on later requests.
        request.extensions["timeout"] = self.client.timeout.as_dict()
        authorization = self.client.headers.get("Authorization")
        if authorization:
            request.headers["Authorization"] = authorization

    def _extract_sanitized_http_context(self, exc, status):
        resp = getattr(exc, "response", None)
        headers = getattr(resp, "headers", {}) if resp is not None else {}
        req_id = (
            headers.get("x-request-id")
            or headers.get("request-id")
            or headers.get("x-goog-request-id")
            or headers.get("x-server-error")
            or getattr(exc, "request_id", None)
        )
        body_text = ""
        if resp is not None:
            try:
                body_text = (
                    resp.text
                    if hasattr(resp, "text")
                    else getattr(resp, "content", b"").decode("utf-8", "replace")
                )
            except Exception:
                body_text = ""
        if not body_text:
            body_text = getattr(exc, "message", None) or str(exc)

        # Sanitize tokens, secrets, URL query parameters, and private object paths
        redacted = re.sub(r"(?i)(bearer\s+)[A-Za-z0-9_\-\.]+", r"\1[REDACTED]", body_text)
        redacted = re.sub(
            r"(?i)(key=|token=|credential=|secret=|password=)[^&\s'\"]+", r"\1[REDACTED]", redacted
        )
        redacted = re.sub(r"https?://[^\s\"']+\?[^\s\"']*", "[REDACTED_URL_WITH_PARAMS]", redacted)
        redacted = re.sub(r"gs://[^\s\"']+", "[GCS_OBJECT_URI]", redacted)

        error_status = ""
        error_message = ""
        try:
            parsed = json.loads(redacted)
            if isinstance(parsed, dict) and "error" in parsed and isinstance(parsed["error"], dict):
                err = parsed["error"]
                error_status = str(err.get("status") or "")
                error_message = str(err.get("message") or "")
        except Exception:
            pass

        if not error_message:
            error_message = redacted[:1000]

        return {
            "http_status": status,
            "request_id": str(req_id)[:128] if req_id else None,
            "cause_type": type(exc).__name__,
            "error_status": error_status[:64] if error_status else None,
            "error_message": error_message[:2000],
            "rejection_kind": "known_http501_rejection"
            if status == 501
            else f"known_http_{status}_rejection",
        }

    def _invoke(self, operation):
        self._request_started = False
        try:
            return operation()
        except TransportError:
            raise
        except Exception as exc:
            # Interactions errors do not inherit the models APIError class in
            # 2.34.0. Keep this conversion at the SDK boundary without importing
            # private exception classes or exposing bodies, URLs or credentials.
            status = getattr(exc, "status_code", getattr(exc, "code", None))
            if type(status) is int and 400 <= status <= 599:
                request_context = self._extract_sanitized_http_context(exc, status)
                raise TransportError(
                    "http_error_no_retry",
                    status,
                    cause_type=type(exc).__name__,
                    request_context=request_context,
                ) from None
            if not self._request_started and isinstance(exc, (ValueError, TypeError)):
                raise DomainError("SDK请求参数未通过本地校验，未发送。", "SDK_REQUEST_INVALID") from None
            if isinstance(exc, (httpx.HTTPError, OSError, ValueError, TypeError)) or type(
                exc
            ).__module__.startswith("google.genai."):
                cause = exc.__cause__ if isinstance(exc.__cause__, httpx.HTTPError) else exc
                raise TransportError(
                    "request_outcome_unknown_no_retry", cause_type=type(cause).__name__
                ) from None
            raise

    def count(self, payload, baseline_fps=8.0):
        if type(baseline_fps) not in (int, float) or not 0 < baseline_fps <= 24:
            raise DomainError("静态预检帧率须在0到24之间。", "PREFLIGHT_INVALID")
        contents = copy.deepcopy(payload["contents"])
        for content in contents:
            for part in content.get("parts", []):
                if (
                    part.get("fileData", {}).get("mimeType") == "video/mp4"
                    and part.get("mediaProcessing") == "AGENTIC"
                ):
                    part["mediaProcessing"] = "STATIC"
                    part["videoMetadata"] = {"fps": baseline_fps}
        self.preflight_receipt = {
            "api_version": self.profile["api_version"],
            "mode": "STATIC",
            "baseline_fps": baseline_fps,
            "agentic_usage_predicted": False,
        }

        def send():
            response = self.sdk.models.count_tokens(
                model=self.profile["model"],
                contents=contents,
                config=types.CountTokensConfig(
                    system_instruction=payload["systemInstruction"],
                    **(
                        {"tools": payload["tools"], "generation_config": payload.get("generationConfig")}
                        if "tools" in payload
                        else {}
                    ),
                ),
            )
            return response.model_dump(
                mode="json", by_alias=True, exclude_none=True, exclude={"sdk_http_response"}
            )

        return self._invoke(send)

    def _raw(self, operation, **arguments):
        response = operation(**arguments)
        try:
            result = response.json()
            if not isinstance(result, dict):
                raise TransportError("invalid_response_no_retry", response.status_code)
            return result
        finally:
            response.close()

    def create(self, request):
        # The public SDK rejects False together with background=True. Background
        # explicitly bypasses its client continuation loop and returns one ID.
        options = {} if request.get("background") is True else {"automatic_continuation": False}
        return self._invoke(
            lambda: self._raw(self.sdk.interactions.with_raw_response.create, **options, **request)
        )

    def get(self, identifier):
        return self._invoke(lambda: self._raw(self.sdk.interactions.with_raw_response.get, id=identifier))

    def close(self):
        self.sdk.close()
        # SDK Client intentionally leaves an injected HTTPX client open. This
        # provider owns that client; its outer context may safely close it again.
        self.client.close()

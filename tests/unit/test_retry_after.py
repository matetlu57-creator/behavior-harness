"""Known 429 recovery waits for the later of the local floor and HTTP Retry-After."""

import json
from datetime import datetime
from types import SimpleNamespace

import httpx
import pytest

from mouse_harness.behavior_test import RealBehaviorRuntime, _retry_after_deadline


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        (None, "2026-10-31T12:01:00+00:00"),
        ("0", "2026-10-31T12:01:00+00:00"),
        ("30", "2026-10-31T12:01:00+00:00"),
        ("120", "2026-10-31T12:02:00+00:00"),
        (" 120 ", "2026-10-31T12:02:00+00:00"),
        ("Sat, 31 Oct 2026 12:03:00 GMT", "2026-10-31T12:03:00+00:00"),
        ("Sat, 31 Oct 2026 11:59:00 GMT", "2026-10-31T12:01:00+00:00"),
        ("invalid-date", "2026-10-31T12:01:00+00:00"),
        ("-10", "2026-10-31T12:01:00+00:00"),
        ("1.5", "2026-10-31T12:01:00+00:00"),
    ],
)
def test_retry_after_seconds_dates_and_invalid_headers_keep_the_minimum_wait(header, expected):
    assert _retry_after_deadline("2026-10-31T12:00:00+00:00", header) == datetime.fromisoformat(expected)


@pytest.mark.parametrize("header", [None, "120", "Sat, 31 Oct 2026 12:03:00 GMT"])
def test_error_capture_keeps_only_retry_after_alongside_existing_redacted_fields(tmp_path, header):
    runtime = SimpleNamespace(session=SimpleNamespace(root=tmp_path, current_attempt="fixture-paid"))
    headers = {"Secret-Diagnostic": "must-not-be-recorded"}
    if header is not None:
        headers["Retry-After"] = header
    request = httpx.Request(
        "POST",
        "https://aiplatform.googleapis.com/v1beta1/models/fixture:streamGenerateContent",
        headers={"Authorization": "Bearer fixture-secret"},
    )
    response = httpx.Response(429, headers=headers, text="fixture-secret rejected", request=request)
    RealBehaviorRuntime.capture_error(runtime, response)
    captured = json.loads((tmp_path / "fixture-paid" / "provider-error.json").read_text(encoding="utf-8"))
    assert captured["http_status"] == 429
    assert captured.get("retry_after") == header
    assert set(captured) == {"http_status", "endpoint", "response_text_redacted"} | (
        {"retry_after"} if header is not None else set()
    )
    assert "fixture-secret" not in json.dumps(captured)
    assert "must-not-be-recorded" not in json.dumps(captured)

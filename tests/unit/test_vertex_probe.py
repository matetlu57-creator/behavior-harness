import json
import sqlite3

import httpx
import pytest

from scripts import probe_vertex as probe


@pytest.fixture
def authorized(monkeypatch):
    monkeypatch.setattr(
        probe, "load_settings", lambda: {"project_id": "test-project-123", "model": "gemini-3.8-flash"}
    )
    monkeypatch.setattr(probe, "access_token", lambda _: "private-access-token")


def test_image_cannot_run_before_text(tmp_path):
    with pytest.raises(ValueError, match="Text must pass"):
        probe.run("image_b_nonstream", tmp_path)


def test_success_uses_vertex_and_reserves_before_generation(tmp_path, authorized, monkeypatch):
    # Distinct rates prove Vertex does not silently fall back to Developer API defaults.
    monkeypatch.setattr(probe, "INPUT_RATE", 2 / 1_000_000)
    monkeypatch.setattr(probe, "OUTPUT_RATE", 10 / 1_000_000)
    calls = []

    def respond(request):
        calls.append(request)
        assert request.url.host == "aiplatform.googleapis.com"
        assert request.headers["Authorization"] == "Bearer private-access-token"
        assert "test-project-123/locations/global" in request.url.path
        if request.url.path.endswith(":countTokens"):
            return httpx.Response(200, json={"totalTokens": 10})
        with probe.connect(tmp_path) as db:
            assert db.execute("SELECT status FROM attempts").fetchone()[0] == "reserved_before_dispatch"
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {"finishReason": "STOP", "content": {"parts": [{"text": '{"status":"ok","sum":4}'}]}}
                ],
                "usageMetadata": {"promptTokenCount": 13, "candidatesTokenCount": 9, "totalTokenCount": 22},
            },
        )

    assert probe.run("text_original", tmp_path, httpx.MockTransport(respond))
    assert len(calls) == 2
    with pytest.raises(ValueError, match="already"):
        probe.run("text_original", tmp_path, httpx.MockTransport(respond))
    assert len(calls) == 2
    report = (tmp_path / "text_original.json").read_text()
    assert "private-access-token" not in report
    assert json.loads(report)["credit_application_verified"] is False
    assert json.loads(report)["estimated_usage_cost_usd"] == pytest.approx((13 * 2 + 9 * 10) / 1_000_000)
    assert json.loads(report)["reserved_usd"] == pytest.approx(((10 + 512) * 2 + 128 * 10) * 1.2 / 1_000_000)


def test_timeout_retains_reservation_and_never_retries(tmp_path, authorized):
    calls = []

    def respond(request):
        calls.append(request)
        if request.url.path.endswith(":countTokens"):
            return httpx.Response(200, json={"totalTokens": 10})
        raise httpx.ReadTimeout("private-access-token", request=request)

    assert not probe.run("text_original", tmp_path, httpx.MockTransport(respond))
    assert len(calls) == 2
    with sqlite3.connect(tmp_path / "requests.sqlite3") as db:
        state, settled, reserved = db.execute(
            "SELECT status,settled_usd,reserved_usd FROM attempts"
        ).fetchone()
    assert state == "outcome_unknown_no_retry"
    assert settled is None and reserved > 0
    assert "private-access-token" not in (tmp_path / "text_original.json").read_text()

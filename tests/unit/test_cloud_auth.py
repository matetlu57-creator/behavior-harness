from unittest.mock import MagicMock, patch
import pytest
from google.auth.exceptions import GoogleAuthError
from mouse_harness.cloud_auth import access_token, _metadata_credentials
from mouse_harness.candidate_provider import access_token as candidate_access_token
from mouse_harness.domain import DomainError


def test_cloud_auth_refresh_and_cache():
    _metadata_credentials.cache_clear()
    mock_creds = MagicMock()
    mock_creds.valid = False
    mock_creds.token = "test-token-123"

    def fake_refresh(req):
        mock_creds.valid = True

    mock_creds.refresh.side_effect = fake_refresh

    with patch("google.auth.compute_engine.Credentials", return_value=mock_creds):
        token1 = access_token()
        assert token1 == "test-token-123"
        assert mock_creds.refresh.call_count == 1
        token2 = access_token()
        assert token2 == "test-token-123"
        assert mock_creds.refresh.call_count == 1
    _metadata_credentials.cache_clear()


def test_cloud_auth_error_wrapped():
    _metadata_credentials.cache_clear()
    mock_creds = MagicMock()
    mock_creds.valid = False
    mock_creds.refresh.side_effect = GoogleAuthError("metadata unreachable")
    with patch("google.auth.compute_engine.Credentials", return_value=mock_creds):
        with pytest.raises(DomainError) as exc_info:
            access_token()
        assert exc_info.value.code == "AUTH_UNAVAILABLE"
        assert "metadata unreachable" not in exc_info.value.message
    _metadata_credentials.cache_clear()


def test_candidate_provider_bypasses_auth_helper(monkeypatch):
    monkeypatch.setenv("MOUSE_HARNESS_AUTH_MODE", "compute_metadata")
    with patch(
        "mouse_harness.candidate_provider._auth_helper",
        side_effect=RuntimeError("Should not call ADC helper"),
    ):
        with patch("mouse_harness.cloud_auth.access_token", return_value="meta-token"):
            token = candidate_access_token({"project_id": "proj-123"})
            assert token == "meta-token"


def test_candidate_provider_cloud_auth_refresh_without_45m_wait(monkeypatch):
    from mouse_harness.candidate_provider import VertexCandidateProvider
    import httpx

    tokens = ["init-token", "same-cached-token-2700", "new-token-3660"]
    token_call_count = 0

    def fake_token_getter(_settings):
        nonlocal token_call_count
        t = tokens[min(token_call_count, len(tokens) - 1)]
        token_call_count += 1
        return t

    current_time = 0.0

    def fake_monotonic():
        return current_time

    dummy_transport = httpx.MockTransport(lambda req: httpx.Response(200, json={"candidates": []}))
    settings = {
        "schema_version": 1,
        "provider": "vertex_ai",
        "user_selected_route": "vertex_gcs_file_uri",
        "project_id": "example-harness-project",
        "bucket_name": "example-harness-project-mh-video-000000000000",
        "bucket_location": "US-CENTRAL1",
        "storage_class": "STANDARD",
        "vertex_location": "global",
        "model": "gemini-3.8-flash",
        "lifecycle_delete_days": 1,
        "uniform_bucket_level_access": True,
        "public_access_prevention": "enforced",
        "soft_delete_seconds": 0,
        "upload_max_bytes": 104857600,
        "automatic_retries": 0,
        "live_analysis_enabled": False,
    }

    # Test 1: compute_metadata mode - refreshes headers whenever token changes even before 45min
    monkeypatch.setenv("MOUSE_HARNESS_AUTH_MODE", "compute_metadata")
    with patch("time.monotonic", side_effect=fake_monotonic):
        current_time = 0.0
        token_call_count = 0
        with VertexCandidateProvider(
            settings, token_getter=fake_token_getter, http_transport=dummy_transport
        ) as provider:
            # __enter__ took initial token
            assert provider.client.headers["Authorization"] == "Bearer init-token"
            # At t=2700s: hook calls getter -> returns cached token
            current_time = 2700.0
            req1 = provider.client.build_request("GET", "https://example.com/test1")
            provider._refresh_authorization(req1)
            assert req1.headers["Authorization"] == "Bearer same-cached-token-2700"
            # At t=3660s (only 960s since 2700s): hook must call getter and update Authorization
            current_time = 3660.0
            req2 = provider.client.build_request("GET", "https://example.com/test2")
            provider._refresh_authorization(req2)
            assert req2.headers["Authorization"] == "Bearer new-token-3660"
            assert provider.client.headers["Authorization"] == "Bearer new-token-3660"

    # Test 2: Local ADC mode (no env set) - preserves 45min wait behavior
    monkeypatch.delenv("MOUSE_HARNESS_AUTH_MODE", raising=False)
    with patch("time.monotonic", side_effect=fake_monotonic):
        current_time = 0.0
        token_call_count = 0
        with VertexCandidateProvider(
            settings, token_getter=fake_token_getter, http_transport=dummy_transport
        ) as provider:
            assert provider.client.headers["Authorization"] == "Bearer init-token"
            # At t=960s: < 45min, hook SKIPS getter
            current_time = 960.0
            req = provider.client.build_request("GET", "https://example.com/test")
            provider._refresh_authorization(req)
            assert token_call_count == 1  # Only initial call
            assert provider.client.headers["Authorization"] == "Bearer init-token"

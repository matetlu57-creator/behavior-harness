import socket

import pytest
from fastapi.testclient import TestClient

from mouse_harness.api import create_app

PROXY_ENV_VARS = (
    "HTTP_PROXY",
    "http_proxy",
    "HTTPS_PROXY",
    "https_proxy",
    "ALL_PROXY",
    "all_proxy",
    "NO_PROXY",
    "no_proxy",
)

PROXY_CLEAR_ENV_VARS = (
    "HTTP_PROXY",
    "http_proxy",
    "HTTPS_PROXY",
    "https_proxy",
    "ALL_PROXY",
    "all_proxy",
)


@pytest.fixture(autouse=True)
def guard_offline_network_egress(monkeypatch):
    """Prevent offline test suites from issuing external network calls, honoring loopback test servers."""
    for var in PROXY_CLEAR_ENV_VARS:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("NO_PROXY", "*")
    monkeypatch.setenv("no_proxy", "*")

    original_connect = socket.socket.connect

    def guarded_connect(self, address):
        if isinstance(address, tuple) and address:
            host = str(address[0]).lower()
        else:
            host = str(address).lower()

        if host in ("127.0.0.1", "::1", "localhost") or host.startswith("127."):
            return original_connect(self, address)

        raise RuntimeError(f"External network egress blocked during offline test execution: {address}")

    monkeypatch.setattr(socket.socket, "connect", guarded_connect)


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("MOUSE_HARNESS_DATA", str(tmp_path / "appdata"))
    # Existing API contracts use explicit fake transports. The real app's default
    # stays paused, and offline migration tests exercise that default separately.
    monkeypatch.setenv("MOUSE_HARNESS_LEGACY_CLOUD_ALLOWED", "1")
    with TestClient(create_app()) as value:
        yield value


@pytest.fixture
def project(client):
    response = client.post("/api/v1/projects", json={"name": "离线测试", "mode": "mock"})
    assert response.status_code == 200
    return response.json()


@pytest.fixture
def ready(client, project):
    response = client.post(f"/api/v1/projects/{project['id']}/sample")
    assert response.status_code == 200
    return project


def job_payload(client, project_id, request_id="request-test-123"):
    boot = client.get("/api/v1/bootstrap").json()
    return {
        "project_id": project_id,
        "budget_usd": 0.01,
        "expected_workflow_version": boot["workflow"]["version"],
        "expected_behavior_version": boot["behavior"]["version"],
        "expected_prompt_versions": {p["entity_id"]: p["version"] for p in boot["prompts"]},
        "request_id": request_id,
    }

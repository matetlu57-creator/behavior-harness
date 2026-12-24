import json
import os
import subprocess
import zipfile

import httpx
import pytest

from scripts import vertex_cloud as cloud


def test_configuration_rejects_display_names_and_does_not_replace_existing(tmp_path):
    path = tmp_path / "provider.json"
    for invalid in ("mice", "../project", "project;whoami", "PROJECT123"):
        with pytest.raises(ValueError):
            cloud.configure(invalid, path)
    settings = cloud.configure("test-project-123", path)
    assert settings["live_analysis_enabled"] is False
    assert settings["automatic_retries"] == 0
    before = path.read_bytes()
    assert cloud.configure("test-project-123", path) == settings
    with pytest.raises(ValueError, match="differs"):
        cloud.configure("another-project-123", path)
    assert path.read_bytes() == before
    assert "test-project-123/locations/global" in cloud.endpoint(settings)


def test_isolation_does_not_modify_parent_environment(monkeypatch):
    monkeypatch.setenv("CLOUDSDK_CONFIG", "existing-global-config")
    monkeypatch.setenv("CLOUDSDK_AUTH_ACCESS_TOKEN", "inherited-secret")
    monkeypatch.setenv("CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE", "other-account.json")
    monkeypatch.setenv("CLOUDSDK_AUTH_IMPERSONATE_SERVICE_ACCOUNT", "another-identity")
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", "unrelated-credentials.json")
    monkeypatch.setenv("GOOGLE_CLOUD_QUOTA_PROJECT", "unrelated-project")
    monkeypatch.setenv("CloudSdk_Auth_Access_Token_File", "mixed-case-identity")
    environment = cloud.cli_environment()
    assert environment["CLOUDSDK_CONFIG"] == str(cloud.AUTH_DIR)
    assert "CLOUDSDK_AUTH_ACCESS_TOKEN" not in environment
    assert "CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE" not in environment
    assert "CLOUDSDK_AUTH_IMPERSONATE_SERVICE_ACCOUNT" not in environment
    assert "GOOGLE_APPLICATION_CREDENTIALS" not in environment
    assert "GOOGLE_CLOUD_QUOTA_PROJECT" not in environment
    assert not any(name.upper().startswith("CLOUDSDK_AUTH_") for name in environment)
    assert os.environ["CLOUDSDK_CONFIG"] == "existing-global-config"
    assert os.environ["CLOUDSDK_AUTH_ACCESS_TOKEN"] == "inherited-secret"
    assert os.environ["CLOUDSDK_AUTH_IMPERSONATE_SERVICE_ACCOUNT"] == "another-identity"
    assert os.environ["GOOGLE_CLOUD_QUOTA_PROJECT"] == "unrelated-project"
    assert os.environ["CloudSdk_Auth_Access_Token_File"] == "mixed-case-identity"


def test_archive_checksum_and_traversal_precede_extraction(tmp_path, monkeypatch):
    archive = tmp_path / "bad.zip"
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("okay.txt", "safe")
        bundle.writestr("../escape.txt", "unsafe")
    destination = tmp_path / "destination"
    with pytest.raises(ValueError, match="checksum"):
        cloud.extract_cli(archive, destination)
    monkeypatch.setattr(cloud, "ARCHIVE_SHA256", cloud.hashlib.sha256(archive.read_bytes()).hexdigest())
    with pytest.raises(ValueError, match="Unsafe"):
        cloud.extract_cli(archive, destination)
    assert not destination.exists()
    assert not (tmp_path / "escape.txt").exists()


@pytest.mark.parametrize("member", ["/absolute", "../escape", "C:/absolute", "a\\b", "a:b"])
def test_windows_archive_names_rejected_before_any_extraction(tmp_path, monkeypatch, member):
    archive = tmp_path / "input.zip"
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("valid.txt", "valid")
        bundle.writestr("a/b" if member == "a\\b" else member, "invalid")
    if member == "a\\b":
        # ZipInfo normalizes Windows separators on write; build the raw member name.
        archive.write_bytes(archive.read_bytes().replace(b"a/b", b"a\\b"))
    monkeypatch.setattr(cloud, "ARCHIVE_SHA256", cloud.hashlib.sha256(archive.read_bytes()).hexdigest())
    destination = tmp_path / "destination"
    with pytest.raises(ValueError, match="Unsafe"):
        cloud.extract_cli(archive, destination)
    assert not destination.exists()


def test_optional_symlinks_skipped_regular_cli_extracted(tmp_path, monkeypatch):
    archive = tmp_path / "input.zip"
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("google-cloud-sdk/bin/gcloud.cmd", "test-command")
        link = zipfile.ZipInfo("google-cloud-sdk/optional-link")
        link.create_system = 3
        link.external_attr = 0o120777 << 16
        bundle.writestr(link, "../../outside")
    monkeypatch.setattr(cloud, "ARCHIVE_SHA256", cloud.hashlib.sha256(archive.read_bytes()).hexdigest())
    destination = tmp_path / "destination"
    cloud.extract_cli(archive, destination)
    assert (destination / "google-cloud-sdk/bin/gcloud.cmd").read_text() == "test-command"
    assert not (destination / "google-cloud-sdk/optional-link").exists()
    assert not (tmp_path / "outside").exists()


def test_read_only_checks_redact_bodies_and_do_not_claim_model_or_credit_proof(tmp_path):
    settings = cloud.configure("test-project-123", tmp_path / "provider.json")
    requests = []

    def respond(request):
        requests.append(request)
        assert request.method == "GET"
        assert request.headers["Authorization"] == "Bearer private-access-token"
        if request.url.host == "cloudresourcemanager.googleapis.com":
            body = {"projectId": "test-project-123", "name": "projects/1234", "state": "ACTIVE"}
        elif request.url.host == "cloudbilling.googleapis.com":
            body = {"billingEnabled": True, "billingAccountName": "private-billing-account"}
        else:
            assert "/projects/1234/services/" in request.url.path
            body = {"state": "ENABLED"}
        return httpx.Response(200, json={**body, "private_field": "secret-body-field"})

    report = cloud.check_cloud(settings, "private-access-token", httpx.MockTransport(respond))
    assert len(requests) == 3
    assert report["infrastructure_ready"] is True
    assert report["model_access_verified"] is False
    assert report["credit_balance_verified"] is False
    assert report["generation_calls"] == 0
    output = json.dumps(report)
    for secret in ("private-access-token", "private-billing-account", "secret-body-field"):
        assert secret not in output


def test_permission_denied_is_unknown_and_never_retried(tmp_path):
    settings = cloud.configure("test-project-123", tmp_path / "provider.json")
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(403, json={"error": {"message": "private-access-token"}})

    report = cloud.check_cloud(settings, "private-access-token", httpx.MockTransport(respond))
    assert len(requests) == 2
    assert report["infrastructure_ready"] is False
    assert report["checks"]["vertex_api"]["state"] == "unknown_project_number"
    assert "billing_enabled" not in report["checks"]["billing"]
    assert "private-access-token" not in json.dumps(report)


def test_existing_adc_preserved_and_failed_refresh_output_not_exposed(tmp_path, monkeypatch):
    monkeypatch.setattr(cloud, "AUTH_DIR", tmp_path)
    credentials = tmp_path / "application_default_credentials.json"
    credentials.write_text("sensitive-refresh-token")
    with pytest.raises(ValueError, match="already exists"):
        cloud.login({"project_id": "test-project-123"})
    assert credentials.read_text() == "sensitive-refresh-token"
    monkeypatch.setattr(cloud, "cli_path", lambda: tmp_path / "gcloud.cmd")
    monkeypatch.setattr(cloud, "secure_auth_directory", lambda: None)
    monkeypatch.setattr(
        cloud.subprocess,
        "run",
        lambda *a, **kw: subprocess.CompletedProcess([], 1, "private-access-token", "sensitive-error"),
    )
    with pytest.raises(ValueError, match="refresh failed") as caught:
        cloud.access_token({"project_id": "test-project-123"})
    assert "private-access-token" not in str(caught.value)
    assert "sensitive-error" not in str(caught.value)

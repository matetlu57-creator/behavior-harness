import base64
import hashlib
import json
import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest

from mouse_harness import gcs_transport as gcs
from scripts import probe_gcs_video as probe
from scripts import setup_cloud_storage as setup


@pytest.fixture
def settings(tmp_path):
    return gcs.prepare_config(setup.AUTHORIZED_PROJECT, tmp_path / "storage.json")


def bucket(settings):
    return {**gcs.bucket_body(settings), "projectNumber": "123456789"}


@pytest.mark.parametrize("failure", ["timeout", "invalid_json"])
def test_metadata_failure_retains_safe_endpoint_cause_and_received_status(failure):
    calls = []

    def respond(request):
        calls.append(request)
        if failure == "timeout":
            raise httpx.ReadTimeout("private-token-must-not-escape", request=request)
        return httpx.Response(200, text="private-token-must-not-escape")

    with gcs.create_client("private-token-must-not-escape", httpx.MockTransport(respond)) as client:
        with pytest.raises(gcs.TransportError) as caught:
            gcs.request_json(client, "GET", "https://storage.googleapis.com/storage/v1/b/fixture/o/item")
    error = caught.value
    assert error.state == "metadata_read_failed_no_retry"
    assert error.http_status == (None if failure == "timeout" else 200)
    assert error.cause_type == ("ReadTimeout" if failure == "timeout" else "JSONDecodeError")
    assert error.request_context == {
        "method": "GET",
        "host": "storage.googleapis.com",
        "operation": "object_metadata",
    }
    assert len(calls) == 1 and "private-token" not in str(error)


def storage_handler(settings, requests, *, fail_upload=False, fail_generation=False, count=100):
    def respond(request):
        requests.append(request)
        assert request.headers["Authorization"] == "Bearer test-secret-token"
        if request.url.host == "cloudresourcemanager.googleapis.com":
            return httpx.Response(
                200,
                json={"name": "projects/123456789", "projectId": settings["project_id"], "state": "ACTIVE"},
            )
        if request.method == "GET":
            return httpx.Response(200, json=bucket(settings))
        if request.url.host == "storage.googleapis.com":
            if fail_upload:
                raise httpx.ReadTimeout("test-secret-token must not escape", request=request)
            content = request.read()
            return httpx.Response(
                200,
                json={
                    "bucket": settings["bucket_name"],
                    "name": request.url.params["name"],
                    "generation": "123",
                    "size": str(len(content)),
                    "md5Hash": base64.b64encode(
                        hashlib.md5(content, usedforsecurity=False).digest()
                    ).decode(),
                },
            )
        if request.url.path.endswith(":countTokens"):
            return httpx.Response(200, json={"totalTokens": count})
        if fail_generation:
            raise httpx.ReadTimeout("test-secret-token must not escape", request=request)
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {
                        "finishReason": "STOP",
                        "content": {"parts": [{"text": '{"color_order":["red","green","blue"]}'}]},
                    }
                ],
                "usageMetadata": {
                    "promptTokenCount": 100,
                    "candidatesTokenCount": 12,
                    "thoughtsTokenCount": 7,
                    "totalTokenCount": 119,
                },
            },
        )

    return respond


def mp4(path):
    path.write_bytes(b"\x00\x00\x00\x18ftypisom" + b"synthetic" * 100)
    return path


@pytest.fixture
def fixture(tmp_path):
    directory = tmp_path / "acceptance"
    directory.mkdir()
    video = mp4(directory / "fixture.mp4")
    truth = directory / "truth.json"
    truth.write_text(
        json.dumps(
            {
                "fixture_type": "synthetic_video_only",
                "video_sha256": hashlib.sha256(video.read_bytes()).hexdigest(),
                "expected": {"color_order": ["red", "green", "blue"]},
            }
        )
    )
    return video, truth, directory


@pytest.fixture
def authorized(monkeypatch):
    monkeypatch.setattr(setup, "load_settings", lambda: {"project_id": setup.AUTHORIZED_PROJECT})
    monkeypatch.setattr(setup, "access_token", lambda _: "test-secret-token")
    monkeypatch.setattr(probe, "access_token", lambda _: "test-secret-token")


def test_config_is_stable_nonsecret_and_status_does_not_claim_cloud_verification(tmp_path):
    path = tmp_path / "storage.json"
    first = setup.plan(path)
    assert setup.plan(path) == first
    assert first["cloud_write_requests"] == 0
    assert first["private_bucket_verified"] is False
    assert first["application_live_enabled"] is False
    assert first["proposed_bucket_body"]["softDeletePolicy"] == {"retentionDurationSeconds": "0"}
    bad = {**gcs.load_config(path), "token": "test-secret-token"}
    assert gcs.read_status(bad)["state"] == "invalid_configuration"
    assert "test-secret-token" not in json.dumps(gcs.read_status(bad))


def test_upload_is_private_streamed_and_create_only(settings, tmp_path):
    requests = []
    with gcs.create_client(
        "test-secret-token", httpx.MockTransport(storage_handler(settings, requests))
    ) as client:
        uri = gcs.upload_file(client, settings, mp4(tmp_path / "fixture.mp4"))
    request = requests[-1]
    assert uri == f"gs://{settings['bucket_name']}/{request.url.params['name']}"
    assert request.url.params["ifGenerationMatch"] == "0"
    assert request.url.params["uploadType"] == "media"
    assert "predefinedAcl" not in request.url.params
    assert int(request.headers["Content-Length"]) == len(request.content)
    payload = gcs.video_payload(settings, uri)
    assert payload["contents"][0]["parts"][0] == {"fileData": {"fileUri": uri, "mimeType": "video/mp4"}}
    assert "inlineData" not in json.dumps(payload)
    assert "https://" not in json.dumps(payload)


@pytest.mark.parametrize(
    "change",
    [
        {"projectNumber": "999"},
        {
            "iamConfiguration": {
                "publicAccessPrevention": "inherited",
                "uniformBucketLevelAccess": {"enabled": True},
            }
        },
        {
            "iamConfiguration": {
                "publicAccessPrevention": "enforced",
                "uniformBucketLevelAccess": {"enabled": False},
            }
        },
        {"softDeletePolicy": {"retentionDurationSeconds": "604800"}},
    ],
)
def test_bucket_mismatch_blocks_upload(settings, tmp_path, change):
    requests = []
    base = storage_handler(settings, requests)

    def respond(request):
        if request.url.host == "storage.googleapis.com":
            requests.append(request)
            return httpx.Response(200, json={**bucket(settings), **change})
        return base(request)

    with gcs.create_client("test-secret-token", httpx.MockTransport(respond)) as client:
        with pytest.raises(gcs.TransportError, match="private_bucket_not_verified"):
            gcs.upload_file(client, settings, mp4(tmp_path / "fixture.mp4"))
    assert all(request.method == "GET" for request in requests)


def test_fixed_endpoints_tls_redirects_and_environment(settings, monkeypatch):
    before = os.environ.copy()
    original = httpx.Client
    observed = {}

    def client_factory(**kwargs):
        observed.update(kwargs)
        return original(**kwargs)

    monkeypatch.setattr(gcs.httpx, "Client", client_factory)
    requests = []

    def redirect(request):
        requests.append(request)
        return httpx.Response(302, headers={"Location": "https://attacker.invalid/token"})

    with gcs.create_client("test-secret-token", httpx.MockTransport(redirect)) as client:
        for url in (
            "http://storage.googleapis.com/",
            "https://attacker.invalid/",
            "https://storage.googleapis.com.attacker.invalid/",
            "https://user@storage.googleapis.com/",
            "https://storage.googleapis.com:444/",
        ):
            with pytest.raises(gcs.TransportError, match="unapproved_endpoint"):
                gcs.request_json(client, "GET", url)
        with pytest.raises(gcs.TransportError) as error:
            gcs.inspect_bucket(client, settings)
        assert error.value.http_status == 302
    assert len(requests) == 1
    assert (
        observed["verify"] is True and observed["follow_redirects"] is False and observed["trust_env"] is True
    )
    assert os.environ == before


def test_setup_creates_once_with_private_body_and_unknown_is_not_retried(settings, tmp_path, authorized):
    path, ledger = tmp_path / "storage.json", tmp_path / "setup.sqlite3"
    requests = []

    def respond(request):
        requests.append(request)
        if request.url.host == "cloudresourcemanager.googleapis.com":
            return httpx.Response(
                200,
                json={"name": "projects/123456789", "projectId": settings["project_id"], "state": "ACTIVE"},
            )
        if request.method == "GET":
            return httpx.Response(404, json={"error": "test-secret-token"})
        body = json.loads(request.content)
        assert body == gcs.bucket_body(settings)
        assert "acl" not in body
        assert request.url.params["project"] == settings["project_id"]
        with sqlite3.connect(ledger) as db:
            assert (
                db.execute("SELECT state FROM bucket_creation").fetchone()[0]
                == "create_outcome_unknown_no_retry"
            )
        raise httpx.ReadTimeout("test-secret-token", request=request)

    report = setup.apply(
        settings["project_id"],
        settings["bucket_name"],
        config_path=path,
        ledger_path=ledger,
        transport=httpx.MockTransport(respond),
    )
    assert report["state"] == "create_outcome_unknown_no_retry"
    assert "test-secret-token" not in json.dumps(report)
    with pytest.raises(ValueError, match="already"):
        setup.apply(
            settings["project_id"],
            settings["bucket_name"],
            config_path=path,
            ledger_path=ledger,
            transport=httpx.MockTransport(respond),
        )
    assert sum(request.method == "POST" for request in requests) == 1


def test_probe_success_uses_file_uri_and_one_atomic_budget(
    settings, fixture, tmp_path, authorized, monkeypatch
):
    # Distinct test rates prove the shared helper receives Vertex prices explicitly.
    monkeypatch.setattr(probe, "INPUT_RATE", 2 / 1_000_000)
    monkeypatch.setattr(probe, "OUTPUT_RATE", 10 / 1_000_000)
    video, truth, acceptance = fixture
    requests = []
    directory = tmp_path / "probe"
    base = storage_handler(settings, requests)

    def respond(request):
        if request.url.path.endswith(":generateContent"):
            with probe.connect(directory) as db:
                reserved = db.execute("SELECT reserved_usd FROM attempts").fetchall()
                assert len(reserved) == 1 and 0 < reserved[0][0] <= 0.02
            assert "fileData" in request.content.decode() and "inlineData" not in request.content.decode()
        return base(request)

    report = probe.run(
        video,
        truth,
        directory,
        httpx.MockTransport(respond),
        config_path=tmp_path / "storage.json",
        acceptance_root=acceptance,
    )
    assert report["passed"] is True
    assert report["generation_calls"] == 1 and report["research_material_uploaded"] is False
    assert report["credit_application_verified"] is False
    assert report["estimated_usage_cost_usd"] == pytest.approx((100 * 2 + (12 + 7) * 10) / 1_000_000)
    assert report["reserved_usd"] == pytest.approx(((100 + 512) * 2 + 512 * 10) * 1.2 / 1_000_000)
    assert "test-secret-token" not in (directory / f"{probe.STAGE}.json").read_text()
    with pytest.raises(ValueError, match="already"):
        probe.run(
            video,
            truth,
            directory,
            httpx.MockTransport(respond),
            config_path=tmp_path / "storage.json",
            acceptance_root=acceptance,
        )
    assert sum(request.url.path.endswith(":generateContent") for request in requests) == 1


@pytest.mark.parametrize("phase", ["upload", "generation"])
def test_probe_unknown_never_retries_and_keeps_budget(settings, fixture, tmp_path, authorized, phase):
    video, truth, acceptance = fixture
    requests = []
    directory = tmp_path / "probe"
    transport = httpx.MockTransport(
        storage_handler(
            settings, requests, fail_upload=phase == "upload", fail_generation=phase == "generation"
        )
    )
    report = probe.run(
        video, truth, directory, transport, config_path=tmp_path / "storage.json", acceptance_root=acceptance
    )
    assert "unknown_no_retry" in report["state"] and report["passed"] is False
    with probe.connect(directory) as db:
        attempts = db.execute("SELECT reserved_usd,settled_usd FROM attempts").fetchall()
        assert len(attempts) == (1 if phase == "generation" else 0)
        if attempts:
            assert attempts[0][0] > 0 and attempts[0][1] is None
    with pytest.raises(ValueError, match="already"):
        probe.run(
            video,
            truth,
            directory,
            transport,
            config_path=tmp_path / "storage.json",
            acceptance_root=acceptance,
        )
    assert "test-secret-token" not in (directory / f"{probe.STAGE}.json").read_text()


def test_probe_preflight_rejects_large_token_count(settings, fixture, tmp_path, authorized):
    video, truth, acceptance = fixture
    requests = []
    report = probe.run(
        video,
        truth,
        tmp_path / "probe",
        httpx.MockTransport(storage_handler(settings, requests, count=1_000_000)),
        config_path=tmp_path / "storage.json",
        acceptance_root=acceptance,
    )
    assert report["generation_calls"] == 0
    assert not any(request.url.path.endswith(":generateContent") for request in requests)


def test_input_boundary_and_hash_fail_before_any_cloud_call(fixture, tmp_path):
    video, truth, acceptance = fixture
    (tmp_path / "other").mkdir()
    with pytest.raises(ValueError, match="inside"):
        probe.validate_fixture(video, truth, tmp_path / "other")
    video.write_bytes(video.read_bytes() + b"changed")
    with pytest.raises(ValueError, match="SHA-256"):
        probe.validate_fixture(video, truth, acceptance)


def test_pipeline_claim_race_has_one_winner(tmp_path):
    def attempt(_):
        try:
            probe.claim(tmp_path / "race", "0" * 64, gcs.object_name())
            return True
        except ValueError:
            return False

    with ThreadPoolExecutor(max_workers=2) as executor:
        assert sorted(executor.map(attempt, range(2))) == [False, True]


def test_upload_hash_failure_prevents_body_dispatch(settings, tmp_path):
    requests = []
    with gcs.create_client(
        "test-secret-token", httpx.MockTransport(storage_handler(settings, requests))
    ) as client:
        with pytest.raises(ValueError, match="SHA-256"):
            gcs.upload_file(client, settings, mp4(tmp_path / "fixture.mp4"), expected_sha256="0" * 64)
    assert all(request.method == "GET" for request in requests)


def test_probe_missing_usage_does_not_release_unknown_reservation(settings, fixture, tmp_path, authorized):
    video, truth, acceptance = fixture
    requests = []
    directory = tmp_path / "probe"
    base = storage_handler(settings, requests)

    def respond(request):
        if request.url.path.endswith(":generateContent"):
            requests.append(request)
            return httpx.Response(
                200,
                json={
                    "candidates": [
                        {
                            "finishReason": "STOP",
                            "content": {"parts": [{"text": '{"color_order":["red","green","blue"]}'}]},
                        }
                    ]
                },
            )
        return base(request)

    report = probe.run(
        video,
        truth,
        directory,
        httpx.MockTransport(respond),
        config_path=tmp_path / "storage.json",
        acceptance_root=acceptance,
    )
    assert report["passed"] is True and report["estimated_usage_cost_usd"] is None
    with probe.connect(directory) as db:
        row = db.execute("SELECT reserved_usd,settled_usd FROM attempts").fetchone()
        assert row[0] > 0 and row[1] is None


def preflight_failure(settings, fixture, tmp_path):
    video, truth, acceptance = fixture
    directory = tmp_path / "probe"
    requests = []
    base = storage_handler(settings, requests)

    def fail_count(request):
        if request.url.path.endswith(":countTokens"):
            requests.append(request)
            return httpx.Response(400, json={"error": "test-secret-token"})
        return base(request)

    report = probe.run(
        video,
        truth,
        directory,
        httpx.MockTransport(fail_count),
        config_path=tmp_path / "storage.json",
        acceptance_root=acceptance,
    )
    assert report["generation_calls"] == 0 and report["synthetic_video_uploaded"] is True
    return directory, report


def continuation_handler(
    settings, original, video, requests, *, fail_generation=False, count_status=200, object_changed=False
):
    base = storage_handler(settings, requests, fail_generation=fail_generation)

    def respond(request):
        if (
            request.method == "GET"
            and request.url.host == "storage.googleapis.com"
            and "/o/" in request.url.path
        ):
            requests.append(request)
            content = video.read_bytes()
            return httpx.Response(
                200,
                json={
                    "bucket": settings["bucket_name"],
                    "name": original["file_uri"].removeprefix(f"gs://{settings['bucket_name']}/"),
                    "generation": "123",
                    "size": str(len(content)),
                    "md5Hash": "changed"
                    if object_changed
                    else base64.b64encode(hashlib.md5(content, usedforsecurity=False).digest()).decode(),
                },
            )
        if request.url.path.endswith(":countTokens") and count_status != 200:
            requests.append(request)
            return httpx.Response(count_status, json={})
        return base(request)

    return respond


def test_manual_continuation_reuses_object_preserves_failure_and_generates_once(
    settings, fixture, tmp_path, authorized
):
    video, truth, acceptance = fixture
    directory, original = preflight_failure(settings, fixture, tmp_path)
    original_path = directory / f"{probe.STAGE}.json"
    original_bytes = original_path.read_bytes()
    requests = []
    transport = httpx.MockTransport(continuation_handler(settings, original, video, requests))
    report = probe.resume_preflight(
        video, truth, directory, transport, config_path=tmp_path / "storage.json", acceptance_root=acceptance
    )
    assert report["passed"] is True and report["generation_calls"] == 1
    assert report["upload_reused"] is True and report["upload_requests"] == 0
    assert report["file_uri"] == original["file_uri"]
    assert report["prior_report_sha256"] == hashlib.sha256(original_bytes).hexdigest()
    assert original_path.read_bytes() == original_bytes
    final = directory / f"{probe.STAGE}_continuation.json"
    assert json.loads(final.read_text()) == report and "test-secret-token" not in final.read_text()
    assert not any(
        request.method == "POST" and request.url.host == "storage.googleapis.com" for request in requests
    )
    with probe.connect(directory) as db:
        assert db.execute("SELECT COUNT(*) FROM attempts").fetchone()[0] == 1
        stored = db.execute(
            "SELECT original_report_sha256,original_report FROM preflight_continuation"
        ).fetchone()
        assert stored[0] == report["prior_report_sha256"] and stored[1].encode() == original_bytes
    with pytest.raises(ValueError, match="already"):
        probe.resume_preflight(
            video,
            truth,
            directory,
            transport,
            config_path=tmp_path / "storage.json",
            acceptance_root=acceptance,
        )
    assert sum(request.url.path.endswith(":generateContent") for request in requests) == 1


@pytest.mark.parametrize("failure", ["generation_timeout", "count_400", "object_changed"])
def test_continuation_unknown_or_preflight_failure_cannot_continue_again(
    settings, fixture, tmp_path, authorized, failure
):
    video, truth, acceptance = fixture
    directory, original = preflight_failure(settings, fixture, tmp_path)
    original_bytes = (directory / f"{probe.STAGE}.json").read_bytes()
    requests = []
    transport = httpx.MockTransport(
        continuation_handler(
            settings,
            original,
            video,
            requests,
            fail_generation=failure == "generation_timeout",
            count_status=400 if failure == "count_400" else 200,
            object_changed=failure == "object_changed",
        )
    )
    report = probe.resume_preflight(
        video, truth, directory, transport, config_path=tmp_path / "storage.json", acceptance_root=acceptance
    )
    assert report["passed"] is False
    assert report["generation_calls"] == (1 if failure == "generation_timeout" else 0)
    assert (directory / f"{probe.STAGE}.json").read_bytes() == original_bytes
    with probe.connect(directory) as db:
        rows = db.execute("SELECT reserved_usd,settled_usd FROM attempts").fetchall()
        assert len(rows) == (1 if failure == "generation_timeout" else 0)
        if rows:
            assert rows[0][0] > 0 and rows[0][1] is None
    with pytest.raises(ValueError):
        probe.resume_preflight(
            video,
            truth,
            directory,
            transport,
            config_path=tmp_path / "storage.json",
            acceptance_root=acceptance,
        )
    assert not any(
        request.method == "POST" and request.url.host == "storage.googleapis.com" for request in requests
    )


@pytest.mark.parametrize(
    "changed",
    [
        {"generation_calls": 1},
        {"generation_calls": False},
        {"synthetic_video_uploaded": False},
        {"http_status": 429},
        {"failed_phase": "upload"},
        {"state": "outcome_unknown_no_retry"},
    ],
)
def test_continuation_rejects_all_other_origin_states(settings, fixture, tmp_path, authorized, changed):
    video, truth, acceptance = fixture
    directory, original = preflight_failure(settings, fixture, tmp_path)
    original.update(changed)
    serialized = probe.safe_json(original)
    (directory / f"{probe.STAGE}.json").write_text(serialized)
    with probe.connect(directory) as db:
        db.execute("UPDATE pipeline_guard SET state=?,report=?", (original["state"], serialized))
    requests = []
    with pytest.raises(ValueError, match="exact"):
        probe.resume_preflight(
            video,
            truth,
            directory,
            httpx.MockTransport(storage_handler(settings, requests)),
            config_path=tmp_path / "storage.json",
            acceptance_root=acceptance,
        )
    assert requests == []


def test_continuation_rejects_any_existing_budget_reservation(settings, fixture, tmp_path, authorized):
    video, truth, acceptance = fixture
    directory, _ = preflight_failure(settings, fixture, tmp_path)
    probe.reserve(directory, probe.STAGE, 100, 100)
    with pytest.raises(ValueError, match="attempt state differs"):
        probe.resume_preflight(
            video, truth, directory, config_path=tmp_path / "storage.json", acceptance_root=acceptance
        )


def test_manual_continuation_claim_race_has_one_winner(settings, fixture, tmp_path, authorized):
    video, _, _ = fixture
    directory, original = preflight_failure(settings, fixture, tmp_path)

    def attempt(_):
        try:
            probe.claim_continuation(directory, settings, original["source_sha256"], video.stat().st_size)
            return True
        except ValueError:
            return False

    with ThreadPoolExecutor(max_workers=2) as executor:
        assert sorted(executor.map(attempt, range(2))) == [False, True]
    with probe.connect(directory) as db:
        assert db.execute("SELECT COUNT(*) FROM preflight_continuation").fetchone()[0] == 1

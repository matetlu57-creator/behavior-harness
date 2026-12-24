"""Unit tests for the Gemini Helium Engineering Maintainer and workspace tools."""

import datetime
import json
import os
import socket
import urllib.request

import httpx
import pytest

from mouse_harness.engineering_tickets import (
    add_to_baseline,
    compute_fingerprint,
    create_ticket,
    get_baseline_fingerprints,
    list_open_tickets,
    load_ticket,
)
from mouse_harness.engineering_tools import (
    list_files,
    read_file,
    run_local_check,
    write_file,
)
from scripts.gemini_maintainer import (
    CONNECT_TIMEOUT_SECONDS,
    DEFAULT_AFC_MAX_REMOTE_CALLS,
    MAINTENANCE_MODEL,
    READ_TIMEOUT_SECONDS,
    MaintenanceSessionTracker,
    attach_tracker_to_client,
    build_ticket_prompt,
    check_active_analysis_runs,
    compute_workspace_source_fingerprint,
    detach_tracker_from_client,
    get_vertex_client_and_model,
    is_cloud_unknown_error,
    load_isolated_adc_credentials,
    process_single_ticket,
    run_gemini_maintenance,
    sync_unhandled_framework_failures_from_db,
)


@pytest.fixture(autouse=True)
def _isolate_tickets_dir(tmp_path, monkeypatch):
    isolated_tickets = tmp_path / "_isolated_maintenance_tickets"
    isolated_tickets.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr("mouse_harness.engineering_tickets.tickets_dir", lambda: isolated_tickets)
    monkeypatch.setattr("scripts.gemini_maintainer.tickets_dir", lambda: isolated_tickets)


def test_engineering_tools_workspace_boundaries():
    # 1. Permitted reading of engineering source
    src_content = read_file("src/mouse_harness/config.py")
    assert "data_root" in src_content

    # 2. Reading allowed root files
    readme = read_file("README.md")
    assert len(readme) > 0

    # 3. Forbidden directories: data, private credentials, reference
    with pytest.raises(PermissionError):
        read_file("data/private/cloudsdk/application_default_credentials.json")

    with pytest.raises(PermissionError):
        read_file("data/analysis_evidence/some_video.mp4")

    # 4. Forbidden write to data or reference
    with pytest.raises(PermissionError):
        write_file("data/test.json", "{}")

    # 5. Review bypass safeguard
    with pytest.raises(PermissionError):
        write_file("src/mouse_harness/output_review.py", "requires_review = False")


def test_engineering_tools_list_and_check(tmp_path, monkeypatch):
    monkeypatch.setenv("MOUSE_HARNESS_DATA", str(tmp_path))
    files = list_files("config.py")
    assert any(f.endswith("config.py") for f in files)
    assert not any(f.startswith("data") for f in files)

    # Valid local check
    check_res = run_local_check("lint")
    assert "returncode" in check_res

    # Unsupported check rejected
    with pytest.raises(ValueError):
        run_local_check("arbitrary_bash_command")


def test_maintainer_model_lock():
    assert MAINTENANCE_MODEL == "gemini-helium"


def test_adc_loading_logic(tmp_path, monkeypatch):
    from google.oauth2.credentials import Credentials

    # Create a synthetic authorized_user ADC file
    mock_adc = tmp_path / "application_default_credentials.json"
    mock_adc.write_text(
        json.dumps(
            {
                "client_id": "mock_client.apps.googleusercontent.com",
                "client_secret": "mock_secret",
                "refresh_token": "mock_refresh_token_12345",
                "type": "authorized_user",
            }
        ),
        encoding="utf-8",
    )

    creds = Credentials.from_authorized_user_file(
        str(mock_adc),
        scopes=["https://www.googleapis.com/auth/cloud-platform"],
    )
    assert isinstance(creds, Credentials)
    assert creds.refresh_token == "mock_refresh_token_12345"
    assert creds.client_id == "mock_client.apps.googleusercontent.com"


def test_sdk_offline_refresh_product_path(tmp_path, monkeypatch):
    """Product path regression: get_vertex_client_and_model with mocked isolated ADC

    performs an initial request, advances clock to expire the credential, then performs a subsequent
    request proving dynamic token refresh over MockTransport.
    """
    # 1. Setup mock isolated ADC file
    mock_auth_dir = tmp_path / "cloudsdk"
    mock_auth_dir.mkdir(parents=True)
    adc_file = mock_auth_dir / "application_default_credentials.json"
    adc_file.write_text(
        json.dumps(
            {
                "client_id": "test_id.apps.googleusercontent.com",
                "client_secret": "test_secret",
                "refresh_token": "mock_refresh_token_abc",
                "type": "authorized_user",
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr("scripts.vertex_cloud.AUTH_DIR", mock_auth_dir)
    monkeypatch.setattr("scripts.vertex_cloud.secure_auth_directory", lambda: None)
    monkeypatch.setattr(
        "scripts.vertex_cloud.load_settings",
        lambda: {"project_id": "test-project", "model": MAINTENANCE_MODEL, "location": "global"},
    )

    # 2. Create controllable credentials with initial token and expiry
    from google.oauth2.credentials import Credentials

    creds = Credentials(
        token="initial_access_token_111",
        refresh_token="mock_refresh_token_abc",
        token_uri="https://oauth2.googleapis.com/token",
        client_id="test_id.apps.googleusercontent.com",
        client_secret="test_secret",
    )
    creds.expiry = datetime.datetime.utcnow() + datetime.timedelta(hours=1)

    # Mock creds.refresh to simulate dynamic refresh without network
    refresh_called = []

    def mock_refresh(request):
        refresh_called.append(True)
        creds.token = "refreshed_access_token_222"
        creds.expiry = datetime.datetime.utcnow() + datetime.timedelta(hours=1)

    creds.refresh = mock_refresh

    import google.auth

    monkeypatch.setattr(google.auth, "load_credentials_from_file", lambda *a, **k: (creds, "test-project"))

    captured_requests = []

    def handler(request):
        captured_requests.append(request)
        return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": "ack"}]}}]})

    mock_transport = httpx.MockTransport(handler)

    # Call official application product path
    client, settings = get_vertex_client_and_model(transport=mock_transport)

    # Request 1: Initial request with valid token
    chat = client.chats.create(model=MAINTENANCE_MODEL)
    chat.send_message("Initial message before expiry")

    assert len(captured_requests) == 1
    assert captured_requests[0].headers.get("authorization") == "Bearer initial_access_token_111"
    assert len(refresh_called) == 0

    # Advance clock: Expire credentials
    creds.expiry = datetime.datetime.utcnow() - datetime.timedelta(hours=2)
    assert creds.expired is True

    # Request 2: Subsequent request after expiry, proving dynamic refresh on the wire
    chat.send_message("Subsequent message after expiry")

    assert len(captured_requests) == 2
    assert len(refresh_called) == 1
    assert captured_requests[1].headers.get("authorization") == "Bearer refreshed_access_token_222"


def test_sdk_timeout_inspection():
    from google import genai
    from google.genai import types
    from google.oauth2.credentials import Credentials

    captured_requests = []

    def handler(request):
        captured_requests.append(request)
        return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": "hello"}]}}]})

    timeout_cfg = httpx.Timeout(read=600.0, connect=30.0, write=120.0, pool=10.0)
    mock_httpx = httpx.Client(
        transport=httpx.MockTransport(handler),
        timeout=timeout_cfg,
        event_hooks={"request": [lambda req: req.extensions.__setitem__("timeout", timeout_cfg.as_dict())]},
    )
    client = genai.Client(
        enterprise=True,
        project="test-proj",
        location="global",
        credentials=Credentials(token="test-token"),
        http_options=types.HttpOptions(
            httpx_client=mock_httpx,
            retry_options=types.HttpRetryOptions(attempts=1),
        ),
    )

    chat = client.chats.create(model="gemini-helium")
    chat.send_message("test")

    assert len(captured_requests) == 1
    req = captured_requests[0]
    assert req.extensions.get("timeout") == timeout_cfg.as_dict()
    assert req.extensions["timeout"]["read"] == 600.0
    assert req.extensions["timeout"]["connect"] == 30.0


def test_afc_more_than_10_turns_advances_to_completion():
    from google import genai
    from google.genai import types
    from google.oauth2.credentials import Credentials

    # Tool definition
    def inspect_module(step: int) -> str:
        return f"module_{step}_inspected"

    call_count = {"calls": 0}

    def handler(request):
        call_count["calls"] += 1
        turn = call_count["calls"]
        # Up to turn 12, return function call to advance. At turn 13, return final text.
        if turn < 13:
            return httpx.Response(
                200,
                json={
                    "modelVersion": "gemini-helium",
                    "candidates": [
                        {
                            "content": {
                                "parts": [
                                    {
                                        "functionCall": {
                                            "name": "inspect_module",
                                            "args": {"step": turn},
                                        }
                                    }
                                ]
                            }
                        }
                    ],
                },
            )
        else:
            return httpx.Response(
                200,
                json={
                    "modelVersion": "gemini-helium",
                    "candidates": [
                        {
                            "content": {
                                "parts": [{"text": f"Successfully completed all {turn} inspection turns."}]
                            }
                        }
                    ],
                },
            )

    mock_httpx = httpx.Client(transport=httpx.MockTransport(handler))
    client = genai.Client(
        enterprise=True,
        project="test-proj",
        location="global",
        credentials=Credentials(token="test-token"),
        http_options=types.HttpOptions(
            httpx_client=mock_httpx,
            retry_options=types.HttpRetryOptions(attempts=1),
        ),
    )

    config = types.GenerateContentConfig(
        tools=[inspect_module],
        automatic_function_calling=types.AutomaticFunctionCallingConfig(
            disable=False,
            maximum_remote_calls=30,
        ),
    )

    chat = client.chats.create(model="gemini-helium", config=config)
    response = chat.send_message("Start inspection workflow")

    # In default SDK (limit 10), this would stop at 10 turns.
    # With maximum_remote_calls=1000, it advances all 13 turns and returns final text.
    assert DEFAULT_AFC_MAX_REMOTE_CALLS == 1000
    assert call_count["calls"] == 13
    assert response.text == "Successfully completed all 13 inspection turns."


def test_build_ticket_prompt_and_dry_run():
    ticket = {
        "ticket_id": "ticket-test-123",
        "fingerprint": "abc123hash",
        "error_type": "ValueError",
        "error_message": "Invalid configuration field",
        "source_context": {"component": "analysis_worker", "stage": "worker_execution"},
        "sanitized_traceback": 'File "src/mouse_harness/worker.py", line 10\nValueError: test',
    }
    prompt = build_ticket_prompt(ticket)
    assert "ticket-test-123" in prompt
    assert "ValueError" in prompt
    assert "run_local_check" in prompt

    dry_run_res = run_gemini_maintenance(prompt, dry_run=True)
    assert dry_run_res["status"] == "dry_run_success"
    assert dry_run_res["model"] == "gemini-helium"


def test_dry_run_does_not_resolve_real_ticket(tmp_path, monkeypatch):
    tickets_dir = tmp_path / "maintenance_tickets"
    tickets_dir.mkdir(parents=True)
    monkeypatch.setattr("mouse_harness.engineering_tickets.tickets_dir", lambda: tickets_dir)
    monkeypatch.setattr("scripts.gemini_maintainer.tickets_dir", lambda: tickets_dir)

    ticket = create_ticket(
        error_type="TypeError",
        error_message="unsupported operand type",
        raw_traceback='File "src/mouse_harness/worker.py", line 25\nTypeError: bad operand',
        source_context={"component": "worker"},
        max_attempts=2,
    )
    tid = ticket["ticket_id"]

    processed = process_single_ticket(tid, dry_run=True)
    assert processed["status"] == "open"
    assert processed["attempts_count"] == 0

    reloaded = load_ticket(tid)
    assert reloaded["status"] == "open"
    assert reloaded["attempts_count"] == 0


def test_unknown_maintenance_outcome_not_auto_requeued(tmp_path, monkeypatch):
    tickets_dir = tmp_path / "maintenance_tickets"
    tickets_dir.mkdir(parents=True)
    monkeypatch.setattr("mouse_harness.engineering_tickets.tickets_dir", lambda: tickets_dir)
    monkeypatch.setattr("scripts.gemini_maintainer.tickets_dir", lambda: tickets_dir)

    ticket = create_ticket(
        error_type="KeyError",
        error_message="missing frame index",
        raw_traceback='File "src/mouse_harness/worker.py", line 80\nKeyError: frame',
        source_context={"component": "worker"},
        max_attempts=2,
    )
    tid = ticket["ticket_id"]

    def fake_run_failing(*args, **kwargs):
        raise TimeoutError("Cloud SDK connection timed out without response receipt")

    monkeypatch.setattr("scripts.gemini_maintainer.run_gemini_maintenance", fake_run_failing)

    processed = process_single_ticket(tid, dry_run=False)
    assert processed["status"] == "outcome_unknown"
    assert "unknown outcome" in processed["resolution_summary"]

    open_list = list_open_tickets()
    assert not any(t["ticket_id"] == tid for t in open_list)


def test_verification_chronological_ordering():
    tracker = MaintenanceSessionTracker("test-order")
    tools = tracker.wrap_tools()
    tracked_read, tracked_write, tracked_list, tracked_check = tools

    # 1. check_before_latest_write_cannot_verify_later_source
    # Simulate: check runs first, then file is modified later
    tracker.events.append({"type": "check", "check": "pytest", "passed": True, "time": 10.0})
    tracker.files_modified.append("src/foo.py")
    tracker.events.append({"type": "write", "path": "src/foo.py", "time": 20.0})

    verified, msg = tracker.is_verified_fix()
    assert not verified
    assert "modified after checks" in msg

    # 2. failed_check_then_passing_same_check_can_verify_current_source
    # Now simulate running the same check after the write: first it fails, then it passes
    tracker.events.append({"type": "check", "check": "pytest", "passed": False, "time": 30.0})
    tracker.events.append({"type": "check", "check": "pytest", "passed": True, "time": 40.0})

    verified, msg = tracker.is_verified_fix()
    assert verified
    assert "verified with passing offline checks" in msg


def test_verification_does_not_overwrite_failed_target_with_other_passing_check():
    # Failing targeted crop pytest followed by passing log pytest MUST NOT verify
    tracker = MaintenanceSessionTracker("test-target-overwrite")
    tracker.files_modified.append("src/mouse_harness/crop.py")
    tracker.events.append({"type": "write", "path": "src/mouse_harness/crop.py", "time": 1.0})
    tracker.events.append(
        {
            "type": "check",
            "check": "pytest",
            "targets": "tests/unit/test_crop.py",
            "passed": False,
            "time": 2.0,
        }
    )
    tracker.events.append(
        {
            "type": "check",
            "check": "pytest",
            "targets": "tests/unit/test_logs.py",
            "passed": True,
            "time": 3.0,
        }
    )
    verified, msg = tracker.is_verified_fix()
    assert not verified
    assert "tests/unit/test_crop.py" in msg

    # Passing ruff/lint check after failing crop pytest MUST NOT verify
    tracker_lint = MaintenanceSessionTracker("test-lint-overwrite")
    tracker_lint.files_modified.append("src/mouse_harness/crop.py")
    tracker_lint.events.append({"type": "write", "path": "src/mouse_harness/crop.py", "time": 1.0})
    tracker_lint.events.append(
        {
            "type": "check",
            "check": "pytest",
            "targets": "tests/unit/test_crop.py",
            "passed": False,
            "time": 2.0,
        }
    )
    tracker_lint.events.append({"type": "check", "check": "lint", "targets": "", "passed": True, "time": 3.0})
    verified_lint, msg_lint = tracker_lint.is_verified_fix()
    assert not verified_lint
    assert "tests/unit/test_crop.py" in msg_lint

    # Different command or label on the same target MUST NOT overwrite earlier failure
    tracker_cmd = MaintenanceSessionTracker("test-cmd-overwrite")
    tracker_cmd.files_modified.append("src/mouse_harness/crop.py")
    tracker_cmd.events.append({"type": "write", "path": "src/mouse_harness/crop.py", "time": 1.0})
    tracker_cmd.events.append(
        {
            "type": "check",
            "check": "pytest",
            "targets": "tests/unit/test_crop.py",
            "command": "pytest -q tests/unit/test_crop.py",
            "passed": False,
            "time": 2.0,
        }
    )
    tracker_cmd.events.append(
        {
            "type": "check",
            "check": "pytest",
            "targets": "tests/unit/test_crop.py",
            "command": "pytest -q -k smoke tests/unit/test_crop.py",
            "passed": True,
            "time": 3.0,
        }
    )
    verified_cmd, msg_cmd = tracker_cmd.is_verified_fix()
    assert not verified_cmd
    assert "pytest" in msg_cmd

    # Re-running the exact same failing target/command and passing DOES verify
    tracker.events.append(
        {
            "type": "check",
            "check": "pytest",
            "targets": "tests/unit/test_crop.py",
            "passed": True,
            "time": 4.0,
        }
    )
    verified_after, msg_after = tracker.is_verified_fix()
    assert verified_after
    assert "verified with passing offline checks" in msg_after


def test_verification_does_not_overwrite_failed_label_with_other_label():
    tracker = MaintenanceSessionTracker("test-label-overwrite")
    tracker.files_modified.append("src/mouse_harness/crop.py")
    tracker.events.append({"type": "write", "path": "src/mouse_harness/crop.py", "time": 1.0})
    tracker.record_check("pytest", targets="tests/unit/test_crop.py", label="full", passed=False, revision="")
    tracker.record_check(
        "pytest", targets="tests/unit/test_crop.py", label="subset", passed=True, revision=""
    )
    verified, msg = tracker.is_verified_fix()
    assert not verified
    assert "full" in msg
    assert "tests/unit/test_crop.py" in msg


def test_verification_required_checks_block_missing_and_partial_passes():
    tracker = MaintenanceSessionTracker("test-required", required_checks=("pytest", "lint"))
    tracker.files_modified.append("src/mouse_harness/crop.py")
    tracker.events.append({"type": "write", "path": "src/mouse_harness/crop.py", "time": 1.0})
    tracker.events.append(
        {"type": "check", "check": "pytest", "targets": "tests/unit/test_crop.py", "passed": True}
    )
    verified, msg = tracker.is_verified_fix()
    assert not verified
    assert "lint" in msg

    tracker.events.append({"type": "check", "check": "lint", "targets": "", "passed": True})
    verified_ok, msg_ok = tracker.is_verified_fix()
    assert verified_ok
    assert "verified with passing offline checks" in msg_ok

    # Explicit target/command required spec cannot be satisfied by a different target
    tracker_target = MaintenanceSessionTracker(
        "test-required-target",
        required_checks=[
            {"check": "pytest", "targets": "tests/unit/test_crop.py"},
            ("lint", ""),
        ],
    )
    tracker_target.files_modified.append("src/mouse_harness/crop.py")
    tracker_target.events.append({"type": "write", "path": "src/mouse_harness/crop.py", "time": 1.0})
    tracker_target.events.append(
        {"type": "check", "check": "pytest", "targets": "tests/unit/test_logs.py", "passed": True}
    )
    tracker_target.events.append({"type": "check", "check": "lint", "targets": "", "passed": True})
    verified_t, msg_t = tracker_target.is_verified_fix()
    assert not verified_t
    assert "tests/unit/test_crop.py" in msg_t

    tracker_target.events.append(
        {"type": "check", "check": "pytest", "targets": "tests/unit/test_crop.py", "passed": True}
    )
    assert tracker_target.is_verified_fix()[0] is True

    # Tuple with command requirement and extra failing check still blocks
    tracker_cmd = MaintenanceSessionTracker(
        "test-required-cmd",
        required_checks=[("pytest", "tests/unit/test_crop.py", "pytest -q tests/unit/test_crop.py")],
    )
    tracker_cmd.files_modified.append("src/mouse_harness/crop.py")
    tracker_cmd.events.append({"type": "write", "path": "src/mouse_harness/crop.py", "time": 1.0})
    tracker_cmd.events.append(
        {
            "type": "check",
            "check": "pytest",
            "targets": "tests/unit/test_crop.py",
            "command": "pytest -q tests/unit/test_crop.py",
            "passed": True,
        }
    )
    assert tracker_cmd.is_verified_fix()[0] is True
    tracker_cmd.events.append(
        {
            "type": "check",
            "check": "pytest",
            "targets": "tests/unit/test_logs.py",
            "passed": False,
        }
    )
    verified_extra_fail, msg_extra_fail = tracker_cmd.is_verified_fix()
    assert not verified_extra_fail
    assert "tests/unit/test_logs.py" in msg_extra_fail


def test_verification_revision_and_fingerprint_invalidation(tmp_path, monkeypatch):
    # Mismatched and missing revision checks after write cannot verify rev-2
    tracker = MaintenanceSessionTracker("test-rev")
    tracker.files_modified.append("src/mouse_harness/crop.py")
    tracker.events.append(
        {"type": "write", "path": "src/mouse_harness/crop.py", "revision": "rev-2", "time": 1.0}
    )
    tracker.events.append(
        {
            "type": "check",
            "check": "pytest",
            "targets": "tests/unit/test_crop.py",
            "revision": "rev-1",
            "passed": True,
        }
    )
    verified_old, msg_old = tracker.is_verified_fix()
    assert not verified_old
    assert "rev-2" in msg_old
    assert "rev-1" in msg_old

    tracker.events.append(
        {
            "type": "check",
            "check": "pytest",
            "targets": "tests/unit/test_crop.py",
            "passed": True,
        }
    )
    verified_missing, msg_missing = tracker.is_verified_fix()
    assert not verified_missing
    assert "<missing>" in msg_missing

    tracker.events.append(
        {
            "type": "check",
            "check": "pytest",
            "targets": "tests/unit/test_crop.py",
            "revision": "rev-2",
            "passed": True,
        }
    )
    assert tracker.is_verified_fix()[0] is True

    # Fingerprint helper changes on content edit and skips forbidden dirs / outside paths
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    src_file = src_dir / "crop.py"
    src_file.write_text("x = 1\n", encoding="utf-8")
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (data_dir / "secret.json").write_text('{"k": "v1"}\n', encoding="utf-8")

    fp1 = compute_workspace_source_fingerprint(["src/crop.py"], root=tmp_path)
    fp1_repeat = compute_workspace_source_fingerprint(["src/crop.py"], root=tmp_path)
    assert fp1 == fp1_repeat

    fp_with_data_1 = compute_workspace_source_fingerprint(["src/crop.py", "data/secret.json"], root=tmp_path)
    (data_dir / "secret.json").write_text('{"k": "v2"}\n', encoding="utf-8")
    fp_with_data_2 = compute_workspace_source_fingerprint(["src/crop.py", "data/secret.json"], root=tmp_path)
    assert fp_with_data_1 == fp_with_data_2

    src_file.write_text("x = 2\n", encoding="utf-8")
    fp2 = compute_workspace_source_fingerprint(["src/crop.py"], root=tmp_path)
    assert fp2 != fp1

    # wrap_tools captures workspace fingerprint on write and invalidates checks on external edit
    monkeypatch.setattr("scripts.gemini_maintainer.ROOT", tmp_path)

    def fake_write(path: str, content: str) -> str:
        target = tmp_path / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        return "ok"

    check_outcomes = {}

    def fake_check(check: str, targets: str = "") -> dict:
        return {"check": check, "passed": check_outcomes[(check, targets)], "returncode": 0}

    monkeypatch.setattr("scripts.gemini_maintainer.tool_write_file", fake_write)
    monkeypatch.setattr("scripts.gemini_maintainer.tool_run_local_check", fake_check)

    wt = MaintenanceSessionTracker("test-wrap-fp")
    _r, w_tool, _l, c_tool = wt.wrap_tools()
    w_tool("src/crop.py", "def crop():\n    return 1\n")

    check_outcomes[("pytest", "tests/unit/test_crop.py")] = False
    check_outcomes[("pytest", "tests/unit/test_logs.py")] = True
    c_tool("pytest", "tests/unit/test_crop.py")
    c_tool("pytest", "tests/unit/test_logs.py")
    assert wt.is_verified_fix()[0] is False

    # External edit before re-running check cannot overwrite earlier rev-1 failure
    src_file.write_text("def crop():\n    return 999\n", encoding="utf-8")
    check_outcomes[("pytest", "tests/unit/test_crop.py")] = True
    c_tool("pytest", "tests/unit/test_crop.py")
    verified_stale, msg_stale = wt.is_verified_fix()
    assert not verified_stale
    assert "tests/unit/test_crop.py" in msg_stale

    # Fresh tracker: external edit between write and only passing check reports revision/fingerprint mismatch
    wt_ext = MaintenanceSessionTracker("test-wrap-fp-ext")
    _r2, w_tool2, _l2, c_tool2 = wt_ext.wrap_tools()
    w_tool2("src/crop.py", "def crop():\n    return 1\n")
    src_file.write_text("def crop():\n    return 999\n", encoding="utf-8")
    check_outcomes[("pytest", "tests/unit/test_crop.py")] = True
    c_tool2("pytest", "tests/unit/test_crop.py")
    verified_ext, msg_ext = wt_ext.is_verified_fix()
    assert not verified_ext
    assert "revision/fingerprint" in msg_ext

    # Restore exact written revision and pass all checks
    w_tool("src/crop.py", "def crop():\n    return 2\n")
    check_outcomes[("pytest", "tests/unit/test_crop.py")] = True
    check_outcomes[("lint", "")] = True
    c_tool("pytest", "tests/unit/test_crop.py")
    c_tool("lint", "")
    assert wt.is_verified_fix(required_checks=[("pytest", "tests/unit/test_crop.py"), "lint"])[0] is True


def test_process_single_ticket_cannot_resolve_when_target_check_failed(tmp_path, monkeypatch):
    t_dir = tmp_path / "maintenance_tickets"
    t_dir.mkdir(parents=True)
    monkeypatch.setattr("mouse_harness.engineering_tickets.tickets_dir", lambda: t_dir)
    monkeypatch.setattr("scripts.gemini_maintainer.tickets_dir", lambda: t_dir)

    ticket = create_ticket(
        error_type="ValueError",
        error_message="crop boundary mismatch",
        raw_traceback='File "src/mouse_harness/crop.py", line 10\nValueError: mismatch',
        source_context={"component": "crop"},
        max_attempts=2,
    )
    tid = ticket["ticket_id"]

    def fake_run(prompt, tracker=None, client=None, dry_run=False):
        assert tracker is not None
        tracker.files_modified.append("src/mouse_harness/crop.py")
        tracker.events.append({"type": "write", "path": "src/mouse_harness/crop.py", "revision": "r1"})
        tracker.record_check("pytest", targets="tests/unit/test_crop.py", passed=False, revision="r1")
        tracker.record_check("pytest", targets="tests/unit/test_logs.py", passed=True, revision="r1")
        verified, verif_msg = tracker.is_verified_fix()
        return {
            "model": MAINTENANCE_MODEL,
            "status": "completed" if verified else "failed",
            "verified": verified,
            "verification_message": verif_msg,
            "response_text": "Attempted crop fix.",
            "usage": {"total_token_count": 100},
        }

    review_called = []
    monkeypatch.setattr("scripts.gemini_maintainer.run_gemini_maintenance", fake_run)
    monkeypatch.setattr(
        "scripts.gemini_maintainer.run_independent_review",
        lambda *a, **k: review_called.append(True) or {"decision": "approved", "feedback": "bad"},
    )

    updated = process_single_ticket(tid, dry_run=False)
    assert updated["status"] != "resolved"
    assert "tests/unit/test_crop.py" in updated["resolution_summary"]
    assert review_called == []


def test_sdk_multi_turn_http_accounting():
    tracker = MaintenanceSessionTracker("test-acc")

    # Simulate 3 HTTP requests dispatched during automatic function calling
    urls = [
        "https://aiplatform.googleapis.com/.../generateContent",
        "https://aiplatform.googleapis.com/.../generateContent",
        "https://aiplatform.googleapis.com/.../generateContent",
    ]

    for i, u in enumerate(urls, start=1):
        req = httpx.Request("POST", u)
        tracker.record_http_request(req)

        resp_data = {
            "modelVersion": f"gemini-helium@{i}",
            "usageMetadata": {
                "promptTokenCount": 100,
                "candidatesTokenCount": 1,
                "totalTokenCount": 101,
            },
        }
        resp = httpx.Response(200, json=resp_data, request=req)
        tracker.record_http_response(resp)

    assert len(tracker.dispatched_calls) == 3
    assert tracker.total_usage["prompt_token_count"] == 300
    assert tracker.total_usage["candidates_token_count"] == 3
    assert tracker.total_usage["total_token_count"] == 303
    assert tracker.dispatched_calls[0]["modelVersion"] == "gemini-helium@1"


def test_sync_unhandled_framework_failures_from_db(tmp_path, monkeypatch):
    tickets_dir = tmp_path / "maintenance_tickets"
    tickets_dir.mkdir(parents=True)
    monkeypatch.setattr("mouse_harness.engineering_tickets.tickets_dir", lambda: tickets_dir)
    monkeypatch.setattr("scripts.gemini_maintainer.tickets_dir", lambda: tickets_dir)

    # Calling sync without real failures should return clean empty list
    synced = sync_unhandled_framework_failures_from_db()
    assert isinstance(synced, list)


def test_active_analysis_runs_detection():
    active = check_active_analysis_runs()
    assert isinstance(active, list)


def test_attach_tracker_to_client_multi_turn():
    tracker = MaintenanceSessionTracker("test-multi-turn")

    # Simulate an injected client with event_hooks
    mock_httpx = httpx.Client(
        transport=httpx.MockTransport(
            lambda req: httpx.Response(
                200,
                json={
                    "modelVersion": "gemini-helium@v1",
                    "usageMetadata": {
                        "promptTokenCount": 101,
                        "candidatesTokenCount": 2,
                        "totalTokenCount": 103,
                    },
                },
            )
        )
    )

    class MockGenAiClient:
        def __init__(self, c):
            self._api_client = type("ApiClient", (), {"_httpx_client": c})()

    mock_sdk_client = MockGenAiClient(mock_httpx)
    attach_tracker_to_client(mock_sdk_client, tracker)

    # 3 multi-turn HTTP dispatches
    for i in range(3):
        resp = mock_httpx.post(f"https://example.com/generateContent?turn={i}")
        assert resp.status_code == 200

    assert len(tracker.dispatched_calls) == 3
    assert tracker.total_usage["prompt_token_count"] == 303
    assert tracker.total_usage["candidates_token_count"] == 6
    assert tracker.total_usage["total_token_count"] == 309
    assert tracker.dispatched_calls[0]["modelVersion"] == "gemini-helium@v1"


def test_sdk_missing_reported_model_kept_none():
    tracker = MaintenanceSessionTracker("test-missing-model")
    mock_httpx = httpx.Client(
        transport=httpx.MockTransport(
            lambda req: httpx.Response(
                200,
                json={
                    # No modelVersion or model in body
                    "usageMetadata": {
                        "promptTokenCount": 50,
                        "candidatesTokenCount": 5,
                        "totalTokenCount": 55,
                    }
                },
            )
        )
    )
    mock_sdk_client = type("MockClient", (), {"_httpx_client": mock_httpx})()
    attach_tracker_to_client(mock_sdk_client, tracker)

    mock_httpx.post("https://example.com/generateContent")
    assert len(tracker.dispatched_calls) == 1
    # Missing reported model MUST remain None, NOT populated with configured model
    assert tracker.dispatched_calls[0]["modelVersion"] is None


def test_independent_peer_review_approved(tmp_path, monkeypatch):
    tickets_dir = tmp_path / "maintenance_tickets"
    tickets_dir.mkdir(parents=True)
    monkeypatch.setattr("mouse_harness.engineering_tickets.tickets_dir", lambda: tickets_dir)
    monkeypatch.setattr("scripts.gemini_maintainer.tickets_dir", lambda: tickets_dir)

    ticket = create_ticket(
        error_type="IndexError",
        error_message="list index out of range",
        raw_traceback='File "src/mouse_harness/worker.py", line 12\\nIndexError: list index out of range',
        source_context={"component": "worker"},
        max_attempts=2,
    )
    tid = ticket["ticket_id"]

    def fake_maintenance(prompt, tracker=None, client=None, dry_run=False):
        if tracker:
            tracker.files_modified.append("src/mouse_harness/worker.py")
            tracker.events.append({"type": "write", "path": "src/mouse_harness/worker.py", "time": 1.0})
            tracker.events.append({"type": "check", "check": "pytest", "passed": True, "time": 2.0})
        return {
            "model": MAINTENANCE_MODEL,
            "status": "completed",
            "verified": True,
            "verification_message": "Code modified and verified with passing offline checks.",
            "response_text": "Added index bounds check.",
            "usage": {"total_token_count": 200},
        }

    def fake_review(ticket, summary, files_modified, client=None, tracker=None):
        return {
            "decision": "approved",
            "feedback": "Fix correctly checks list length before access.",
            "findings": ["sound bounds check"],
        }

    monkeypatch.setattr("scripts.gemini_maintainer.run_gemini_maintenance", fake_maintenance)
    monkeypatch.setattr("scripts.gemini_maintainer.run_independent_review", fake_review)

    res = process_single_ticket(tid, dry_run=False)
    assert res["status"] == "resolved"
    assert "APPROVED" in res["resolution_summary"]


def test_independent_peer_review_rejected_then_corrected(tmp_path, monkeypatch):
    tickets_dir = tmp_path / "maintenance_tickets"
    tickets_dir.mkdir(parents=True)
    monkeypatch.setattr("mouse_harness.engineering_tickets.tickets_dir", lambda: tickets_dir)
    monkeypatch.setattr("scripts.gemini_maintainer.tickets_dir", lambda: tickets_dir)

    ticket = create_ticket(
        error_type="ValueError",
        error_message="invalid literal for int()",
        raw_traceback='File "src/mouse_harness/worker.py", line 30\\nValueError: invalid literal',
        source_context={"component": "worker"},
        max_attempts=3,
    )
    tid = ticket["ticket_id"]

    call_count = {"maintenance": 0, "review": 0}

    def fake_maintenance(prompt, tracker=None, client=None, dry_run=False):
        call_count["maintenance"] += 1
        if tracker:
            tracker.files_modified.append("src/mouse_harness/worker.py")
            tracker.events.append({"type": "write", "path": "src/mouse_harness/worker.py", "time": 1.0})
            tracker.events.append({"type": "check", "check": "pytest", "passed": True, "time": 2.0})
        return {
            "model": MAINTENANCE_MODEL,
            "status": "completed",
            "verified": True,
            "verification_message": "Code modified and verified with passing offline checks.",
            "response_text": f"Fix attempt {call_count['maintenance']}",
            "usage": {"total_token_count": 150},
        }

    def fake_review(ticket, summary, files_modified, client=None, tracker=None):
        call_count["review"] += 1
        if call_count["review"] == 1:
            return {
                "decision": "rejected",
                "feedback": "Catch ValueError instead of generic Exception.",
                "findings": ["exception too broad"],
            }
        return {
            "decision": "approved",
            "feedback": "Correctly catches ValueError now.",
            "findings": ["precise exception handling"],
        }

    monkeypatch.setattr("scripts.gemini_maintainer.run_gemini_maintenance", fake_maintenance)
    monkeypatch.setattr("scripts.gemini_maintainer.run_independent_review", fake_review)

    res = process_single_ticket(tid, dry_run=False)
    assert res["status"] == "resolved"
    assert "APPROVED after correction" in res["resolution_summary"]
    assert call_count["maintenance"] == 2
    assert call_count["review"] == 2


def test_independent_peer_review_unknown_error_stops_and_records(tmp_path, monkeypatch):
    tickets_dir = tmp_path / "maintenance_tickets"
    tickets_dir.mkdir(parents=True)
    monkeypatch.setattr("mouse_harness.engineering_tickets.tickets_dir", lambda: tickets_dir)
    monkeypatch.setattr("scripts.gemini_maintainer.tickets_dir", lambda: tickets_dir)

    ticket = create_ticket(
        error_type="RuntimeError",
        error_message="unexpected worker stop",
        raw_traceback='File "src/mouse_harness/worker.py", line 45\\nRuntimeError: stop',
        source_context={"component": "worker"},
        max_attempts=2,
    )
    tid = ticket["ticket_id"]

    def fake_maintenance(prompt, tracker=None, client=None, dry_run=False):
        if tracker:
            tracker.files_modified.append("src/mouse_harness/worker.py")
            tracker.events.append({"type": "write", "path": "src/mouse_harness/worker.py", "time": 1.0})
            tracker.events.append({"type": "check", "check": "pytest", "passed": True, "time": 2.0})
        return {
            "model": MAINTENANCE_MODEL,
            "status": "completed",
            "verified": True,
            "verification_message": "Code modified and verified.",
            "response_text": "Patched.",
            "usage": {"total_token_count": 100},
        }

    def fake_review_failing(*args, **kwargs):
        raise ConnectionResetError("Cloud reviewer connection reset without receipt")

    monkeypatch.setattr("scripts.gemini_maintainer.run_gemini_maintenance", fake_maintenance)
    monkeypatch.setattr("scripts.gemini_maintainer.run_independent_review", fake_review_failing)

    res = process_single_ticket(tid, dry_run=False)
    assert res["status"] == "outcome_unknown"
    assert "unknown outcome" in res["resolution_summary"]
    # Not auto-requeued into list_open_tickets
    assert not any(t["ticket_id"] == tid for t in list_open_tickets())


def test_framework_failure_ticket_wiring_in_process_one(tmp_path, monkeypatch):
    monkeypatch.setenv("MOUSE_HARNESS_DATA", str(tmp_path))
    from mouse_harness.store import initialize

    initialize()

    tickets_dir = tmp_path / "maintenance_tickets"
    tickets_dir.mkdir(parents=True)
    monkeypatch.setattr("mouse_harness.engineering_tickets.tickets_dir", lambda: tickets_dir)
    monkeypatch.setattr("scripts.gemini_maintainer.tickets_dir", lambda: tickets_dir)

    from mouse_harness.analysis_worker import _handle_persisted_framework_failure
    from mouse_harness.store import connect, encode

    # Setup a mock run that failed with an eligible local framework error
    run_id = "testrunframework01"
    with connect() as db:
        db.execute("PRAGMA foreign_keys = OFF")
        db.execute(
            "INSERT OR REPLACE INTO analysis_runs (id, conversation_id, plan_id, request_id, state, record, snapshot, reserved_usd, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, 'failed', ?, '{}', 0, '2026-01-01', '2026-01-01')",
            (
                run_id,
                "testconv",
                f"plan_{run_id}",
                f"req_{run_id}",
                encode(
                    {
                        "error_type": "ZeroDivisionError",
                        "error_message": "division by zero in frame calculation",
                        "traceback": 'File "src/mouse_harness/worker.py", line 55\nZeroDivisionError: division by zero',
                    }
                ),
            ),
        )

    _handle_persisted_framework_failure(run_id, stage="autonomous_agent_execution")
    open_tickets = list_open_tickets()
    assert any(t["error_type"] == "ZeroDivisionError" for t in open_tickets)

    # Now verify that excluded error codes (e.g. human review, cancel, budget) NEVER generate tickets
    for excluded_type, excluded_msg in [
        ("RUN_CANCELLED", "任务已由用户取消"),
        ("REQUIRES_REVIEW", "需要人工确认"),
        ("target_clip_count_not_met", "数量目标未达标（实际 5 / 目标 50）"),
        ("RUN_BUDGET_PAUSED", "本轮预算不足"),
    ]:
        excluded_run_id = f"testrunexcluded{len(excluded_type)}"
        with connect() as db:
            db.execute("PRAGMA foreign_keys = OFF")
            db.execute(
                "INSERT OR REPLACE INTO analysis_runs (id, conversation_id, plan_id, request_id, state, record, snapshot, reserved_usd, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, 'failed', ?, '{}', 0, '2026-01-01', '2026-01-01')",
                (
                    excluded_run_id,
                    "testconv",
                    f"plan_{excluded_run_id}",
                    f"req_{excluded_run_id}",
                    encode(
                        {
                            "error_type": excluded_type,
                            "error_message": excluded_msg,
                        }
                    ),
                ),
            )
        _handle_persisted_framework_failure(excluded_run_id, stage="behavior_test_execution")
        # Ensure no ticket created for excluded items
        tickets_after = list_open_tickets()
        assert not any(t["error_type"] == excluded_type for t in tickets_after)


def test_baseline_prevents_duplicate_historical_dispatch(tmp_path, monkeypatch):
    tickets_dir = tmp_path / "maintenance_tickets"
    tickets_dir.mkdir(parents=True)
    monkeypatch.setattr("mouse_harness.engineering_tickets.tickets_dir", lambda: tickets_dir)

    fp = compute_fingerprint("HistoricalBug", 'File "src/foo.py", line 1\nHistoricalBug: old')
    add_to_baseline(fp)
    assert fp in get_baseline_fingerprints()

    # Attempting to create ticket with same fingerprint should return None
    t = create_ticket(
        error_type="HistoricalBug",
        error_message="old",
        raw_traceback='File "src/foo.py", line 1\nHistoricalBug: old',
    )
    assert t is None


def test_unread_streaming_httpx_response_parsed_and_accumulated(tmp_path, monkeypatch):
    """Regression test: real HTTPX responses in event hooks are unread streams.

    Old code called response.json() directly, raising ResponseNotRead and marking
    status='unparsed', losing modelVersion and usage. New code reads stream and parses.
    """
    tickets_dir = tmp_path / "maintenance_tickets"
    tickets_dir.mkdir(parents=True)
    monkeypatch.setattr("mouse_harness.engineering_tickets.tickets_dir", lambda: tickets_dir)
    monkeypatch.setattr("scripts.gemini_maintainer.tickets_dir", lambda: tickets_dir)

    tracker = MaintenanceSessionTracker("test-streaming")

    # Turn 1: tool call response as an UNREAD stream (stream=ByteStream)
    req1 = httpx.Request(
        "POST",
        "https://aiplatform.googleapis.com/v1beta1/projects/p/locations/l/publishers/google/models/gemini-helium:generateContent?key=AIzaSySecret123",
        headers={
            "Authorization": "Bearer secret_adc_token_123",
            "x-goog-api-key": "secret_key_123",
            "content-type": "application/json",
        },
        json={"contents": [{"role": "user", "parts": [{"text": "read source"}]}]},
    )
    tracker.record_http_request(req1)

    turn1_body = json.dumps(
        {
            "modelVersion": "gemini-helium-001",
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {
                                "functionCall": {
                                    "name": "read_file",
                                    "args": {"path": "src/a.py"},
                                }
                            }
                        ]
                    }
                }
            ],
            "usageMetadata": {
                "promptTokenCount": 120,
                "candidatesTokenCount": 25,
                "totalTokenCount": 145,
            },
        }
    ).encode("utf-8")

    # Creating with stream=ByteStream leaves _content unread, reproducing real HTTPX streaming behavior
    resp1 = httpx.Response(
        200,
        stream=httpx.ByteStream(turn1_body),
        headers={"content-type": "application/json", "x-goog-model-version": "gemini-helium-001"},
        request=req1,
    )
    assert not hasattr(resp1, "_content")  # verify it is genuinely an unread stream

    tracker.record_http_response(resp1)

    # Verification of Turn 1
    assert tracker.dispatched_calls[0]["status"] == "completed"
    assert tracker.dispatched_calls[0]["modelVersion"] == "gemini-helium-001"
    assert tracker.dispatched_calls[0]["usage"]["total_token_count"] == 145
    assert tracker.dispatched_calls[0]["request_body"]["contents"][0]["parts"][0]["text"] == "read source"
    assert tracker.dispatched_calls[0]["response_body"]["usageMetadata"]["totalTokenCount"] == 145
    assert (
        tracker.dispatched_calls[0]["request_headers"].get("authorization") == "[REDACTED]"
        or tracker.dispatched_calls[0]["request_headers"].get("Authorization") == "[REDACTED]"
    )
    assert (
        tracker.dispatched_calls[0]["request_headers"].get("x-goog-api-key") == "[REDACTED]"
        or tracker.dispatched_calls[0]["request_headers"].get("X-Goog-Api-Key") == "[REDACTED]"
    )
    assert "AIzaSySecret123" not in tracker.dispatched_calls[0]["url"]
    assert "[REDACTED]" in tracker.dispatched_calls[0]["url"]

    # Turn 2: final answer response as an UNREAD stream
    req2 = httpx.Request(
        "POST",
        "https://aiplatform.googleapis.com/v1beta1/projects/p/locations/l/publishers/google/models/gemini-helium:generateContent",
        headers={"Authorization": "Bearer secret_adc_token_456"},
        json={"contents": [{"role": "user", "parts": [{"text": "tool response"}]}]},
    )
    tracker.record_http_request(req2)

    turn2_body = json.dumps(
        {
            "modelVersion": "gemini-helium-001",
            "candidates": [{"content": {"parts": [{"text": "2"}]}}],
            "usageMetadata": {
                "promptTokenCount": 210,
                "candidatesTokenCount": 5,
                "totalTokenCount": 215,
            },
        }
    ).encode("utf-8")

    resp2 = httpx.Response(
        200,
        stream=httpx.ByteStream(turn2_body),
        headers={"content-type": "application/json"},
        request=req2,
    )
    assert not hasattr(resp2, "_content")

    tracker.record_http_response(resp2)

    # Verification of Turn 2 and cumulative accounting across turns
    assert tracker.dispatched_calls[1]["status"] == "completed"
    assert tracker.dispatched_calls[1]["modelVersion"] == "gemini-helium-001"
    assert tracker.dispatched_calls[1]["usage"]["total_token_count"] == 215

    # Total usage MUST be cumulative (145 + 215 = 360), not just the last response (215)
    assert tracker.total_usage["prompt_token_count"] == 120 + 210
    assert tracker.total_usage["candidates_token_count"] == 25 + 5
    assert tracker.total_usage["total_token_count"] == 145 + 215


def test_dispatch_persisted_before_response_and_unique_immutable_receipts(tmp_path, monkeypatch):
    """Verify in-flight requests are immediately persisted and sessions are immutable."""
    tickets_dir = tmp_path / "maintenance_tickets"
    tickets_dir.mkdir(parents=True)
    sessions_dir = tickets_dir / "sessions"
    sessions_dir.mkdir(parents=True)
    monkeypatch.setattr("mouse_harness.engineering_tickets.tickets_dir", lambda: tickets_dir)
    monkeypatch.setattr("scripts.gemini_maintainer.tickets_dir", lambda: tickets_dir)

    # Place an old standalone receipt to verify it is NEVER overwritten
    old_receipt_file = sessions_dir / "standalone_task_session.json"
    old_receipt_content = json.dumps({"receipt": "old_failed_evidence", "status": "unparsed"})
    old_receipt_file.write_text(old_receipt_content, encoding="utf-8")

    tracker1 = MaintenanceSessionTracker("standalone_task")
    tracker2 = MaintenanceSessionTracker("standalone_task")
    assert tracker1.session_id != tracker2.session_id
    assert tracker1.session_id != "standalone_task"

    # Immediately on request dispatch, session receipt MUST be persisted to disk with in_flight status
    req = httpx.Request("POST", "https://example.com/generateContent", json={"prompt": "hello"})
    tracker1.record_http_request(req)

    # Check that tracker1 created its unique receipt
    t1_files = list(sessions_dir.glob(f"{tracker1.session_id}*.json"))
    assert len(t1_files) == 1
    t1_data = json.loads(t1_files[0].read_text(encoding="utf-8"))
    assert t1_data["status"] == "in_flight"
    assert len(t1_data["dispatched_calls"]) == 1
    assert t1_data["dispatched_calls"][0]["status"] == "in_flight"
    assert t1_data["dispatched_calls"][0]["request_body"] == {"prompt": "hello"}

    # Ensure the old receipt was NOT modified
    assert old_receipt_file.read_text(encoding="utf-8") == old_receipt_content

    # Now complete the response
    resp = httpx.Response(
        200,
        stream=httpx.ByteStream(
            json.dumps(
                {
                    "modelVersion": "gemini-helium@probe",
                    "usageMetadata": {"totalTokenCount": 42},
                }
            ).encode("utf-8")
        ),
        request=req,
    )
    tracker1.record_http_response(resp)

    # Persisted receipt on disk must now reflect completed call
    t1_data_updated = json.loads(t1_files[0].read_text(encoding="utf-8"))
    assert t1_data_updated["dispatched_calls"][0]["status"] == "completed"
    assert t1_data_updated["dispatched_calls"][0]["modelVersion"] == "gemini-helium@probe"
    assert t1_data_updated["usage"]["total_token_count"] == 42

    # Old receipt still remains completely unchanged
    assert old_receipt_file.read_text(encoding="utf-8") == old_receipt_content


def test_shared_client_multi_session_tracker_lifecycle_regression(tmp_path, monkeypatch):
    """Regression test: verify shared client across multiple sessions does not leak calls to completed trackers."""
    tickets_dir = tmp_path / "maintenance_tickets"
    tickets_dir.mkdir(parents=True)
    sessions_dir = tickets_dir / "sessions"
    sessions_dir.mkdir(parents=True)
    monkeypatch.setattr("mouse_harness.engineering_tickets.tickets_dir", lambda: tickets_dir)
    monkeypatch.setattr("scripts.gemini_maintainer.tickets_dir", lambda: tickets_dir)

    call_index = {"count": 0}

    def handler(req):
        call_index["count"] += 1
        return httpx.Response(
            200,
            json={
                "modelVersion": "gemini-helium@v1",
                "usageMetadata": {
                    "promptTokenCount": 50,
                    "candidatesTokenCount": 10,
                    "totalTokenCount": 60,
                },
            },
            request=req,
        )

    mock_httpx = httpx.Client(transport=httpx.MockTransport(handler))
    mock_sdk_client = type("MockClient", (), {"_httpx_client": mock_httpx})()

    # Session 1: Maintenance execution
    tracker1 = MaintenanceSessionTracker("ticket-101")
    attach_tracker_to_client(mock_sdk_client, tracker1)

    # Dispatch call for session 1
    mock_httpx.post("https://example.com/generateContent?session=1")
    tracker1.save_session_receipt("Fixed bug", "resolved")
    tracker1.close()
    detach_tracker_from_client(mock_sdk_client, tracker1)

    t1_files = list(sessions_dir.glob(f"{tracker1.session_id}*.json"))
    assert len(t1_files) == 1
    t1_content_frozen = t1_files[0].read_text(encoding="utf-8")
    t1_data = json.loads(t1_content_frozen)
    assert t1_data["status"] == "resolved"
    assert len(t1_data["dispatched_calls"]) == 1
    assert t1_data["usage"]["total_token_count"] == 60

    # Session 2: Independent review on the SAME shared client
    tracker2 = MaintenanceSessionTracker("ticket-101_review")
    attach_tracker_to_client(mock_sdk_client, tracker2)

    # Dispatch call for session 2
    mock_httpx.post("https://example.com/generateContent?session=2")
    tracker2.save_session_receipt("Approved", "completed")
    tracker2.close()
    detach_tracker_from_client(mock_sdk_client, tracker2)

    # CRITICAL INVARIANT: tracker1 MUST NOT have been invoked during session 2!
    assert len(tracker1.dispatched_calls) == 1
    assert tracker1.total_usage["total_token_count"] == 60
    assert not tracker1.is_active

    # File on disk for tracker1 MUST be 100% byte-identical (no in_flight regression, no call append)
    assert t1_files[0].read_text(encoding="utf-8") == t1_content_frozen

    # Tracker 2 must have exactly 1 call recorded
    t2_files = list(sessions_dir.glob(f"{tracker2.session_id}*.json"))
    assert len(t2_files) == 1
    t2_data = json.loads(t2_files[0].read_text(encoding="utf-8"))
    assert t2_data["status"] == "completed"
    assert len(t2_data["dispatched_calls"]) == 1
    assert t2_data["usage"]["total_token_count"] == 60


def test_isolated_adc_loading_and_secure_auth_called(tmp_path, monkeypatch):
    """Test loading credentials from isolated ADC path, calling secure_auth_directory, without reading real ADC."""
    mock_auth_dir = tmp_path / "mock_cloudsdk"
    mock_auth_dir.mkdir(parents=True)
    adc_file = mock_auth_dir / "application_default_credentials.json"
    adc_file.write_text(
        json.dumps(
            {
                "client_id": "test_client_id.apps.googleusercontent.com",
                "client_secret": "test_secret",
                "refresh_token": "test_refresh_token_xyz",
                "type": "authorized_user",
            }
        ),
        encoding="utf-8",
    )

    secure_called = []
    monkeypatch.setattr("scripts.vertex_cloud.AUTH_DIR", mock_auth_dir)
    monkeypatch.setattr("scripts.vertex_cloud.secure_auth_directory", lambda: secure_called.append(True))
    from google.oauth2.credentials import Credentials

    monkeypatch.setattr(Credentials, "refresh", lambda self, req: setattr(self, "token", "mock_token"))

    creds = load_isolated_adc_credentials({"project_id": "test-project"})
    assert len(secure_called) == 1
    assert creds.refresh_token == "test_refresh_token_xyz"
    assert creds.client_id == "test_client_id.apps.googleusercontent.com"


def test_missing_or_invalid_adc_raises_explicit_preflight_failure(tmp_path, monkeypatch):
    """Verify missing or corrupt ADC raises an explicit preflight failure, never silently falling back to static token."""
    mock_auth_dir = tmp_path / "empty_cloudsdk"
    mock_auth_dir.mkdir(parents=True)
    monkeypatch.setattr("scripts.vertex_cloud.AUTH_DIR", mock_auth_dir)
    monkeypatch.setattr("scripts.vertex_cloud.secure_auth_directory", lambda: None)

    # 1. Missing ADC file raises FileNotFoundError
    with pytest.raises(FileNotFoundError) as exc_info:
        load_isolated_adc_credentials({"project_id": "test-project"})
    assert "Isolated ADC credentials file not found" in str(exc_info.value)

    # 2. Corrupt ADC file raises ValueError
    corrupt_file = mock_auth_dir / "application_default_credentials.json"
    corrupt_file.write_text("invalid json content", encoding="utf-8")
    with pytest.raises(ValueError) as exc_info:
        load_isolated_adc_credentials({"project_id": "test-project"})
    assert "Failed to load isolated ADC credentials" in str(exc_info.value)


def test_offline_egress_guard_blocks_external_network():
    """Verify offline test environment prevents external network connections while honoring loopback."""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    with pytest.raises(RuntimeError) as exc_info:
        s.connect(("8.8.8.8", 53))
    assert "External network egress blocked" in str(exc_info.value)


def test_unresolved_tool_call_incomplete_handling_no_type_error(tmp_path, monkeypatch):
    """Regression: When model stops with function_call pending and response.text is None,

    ensure status='incomplete', response_text is '', no TypeError is thrown, and ticket is pending_human_review, not outcome_unknown.
    """
    tickets_dir = tmp_path / "maintenance_tickets"
    tickets_dir.mkdir(parents=True)
    monkeypatch.setattr("mouse_harness.engineering_tickets.tickets_dir", lambda: tickets_dir)
    monkeypatch.setattr("scripts.gemini_maintainer.tickets_dir", lambda: tickets_dir)

    ticket = create_ticket(
        error_type="UnresolvedToolError",
        error_message="model reached tool call limit",
        raw_traceback='File "src/mouse_harness/config.py", line 10\nUnresolvedToolError: limit',
        source_context={"component": "worker"},
        max_attempts=2,
    )
    tid = ticket["ticket_id"]

    # Limit remote calls to 2 in this test to immediately simulate reaching AFC limit
    monkeypatch.setattr("scripts.gemini_maintainer.DEFAULT_AFC_MAX_REMOTE_CALLS", 2)

    # Candidate with unresolved function_call and text=None on every turn to exhaust limit
    def handler(request):
        return httpx.Response(
            200,
            json={
                "modelVersion": "gemini-helium",
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {
                                    "functionCall": {
                                        "name": "read_file",
                                        "args": {"path": "src/mouse_harness/config.py"},
                                    }
                                }
                            ]
                        }
                    }
                ],
                "usageMetadata": {
                    "promptTokenCount": 50,
                    "candidatesTokenCount": 5,
                    "totalTokenCount": 55,
                },
            },
        )

    mock_httpx = httpx.Client(transport=httpx.MockTransport(handler))
    from google import genai
    from google.genai import types
    from google.oauth2.credentials import Credentials

    mock_client = genai.Client(
        enterprise=True,
        project="test-proj",
        location="global",
        credentials=Credentials(token="mock-token"),
        http_options=types.HttpOptions(
            httpx_client=mock_httpx,
            retry_options=types.HttpRetryOptions(attempts=1),
        ),
    )

    # Process ticket with mock client
    processed = process_single_ticket(tid, client=mock_client, dry_run=False)

    # In old code: raised TypeError: can only concatenate str (not "NoneType") to str -> marked outcome_unknown
    # In new code: successfully handled as incomplete fix, not outcome_unknown!
    assert processed["status"] != "outcome_unknown"
    assert processed["status"] == "pending_human_review"
    assert (
        "Automatic function calling stopped with pending unresolved function calls"
        in processed["resolution_summary"]
    )


def test_local_typeerror_not_misclassified_as_outcome_unknown(tmp_path, monkeypatch):
    """Regression: An unexpected local Python TypeError/ValueError in maintenance logic

    must NOT be misclassified as a cloud outcome_unknown. Genuine transport errors MUST still be outcome_unknown.
    """
    tickets_dir = tmp_path / "maintenance_tickets"
    tickets_dir.mkdir(parents=True)
    monkeypatch.setattr("mouse_harness.engineering_tickets.tickets_dir", lambda: tickets_dir)
    monkeypatch.setattr("scripts.gemini_maintainer.tickets_dir", lambda: tickets_dir)

    ticket = create_ticket(
        error_type="LocalBugTest",
        error_message="testing local bug classification",
        raw_traceback='File "src/foo.py", line 1\nLocalBugTest: err',
        source_context={"component": "test"},
        max_attempts=2,
    )
    tid = ticket["ticket_id"]

    def fake_maintenance_raising_typeerror(*args, **kwargs):
        raise TypeError("can only concatenate str (not 'NoneType') to str")

    monkeypatch.setattr(
        "scripts.gemini_maintainer.run_gemini_maintenance", fake_maintenance_raising_typeerror
    )

    # Local TypeError must be classified as local failure, NOT outcome_unknown
    assert is_cloud_unknown_error(TypeError("error")) is False
    assert is_cloud_unknown_error(httpx.ReadTimeout("wire timeout")) is True
    res = process_single_ticket(tid, dry_run=False)
    assert res["status"] != "outcome_unknown"
    assert res["status"] == "pending_human_review"
    assert "Local framework execution error: TypeError" in res["resolution_summary"]

    # Conversely, a genuine transport error MUST be classified as outcome_unknown
    def fake_maintenance_raising_transport_error(*args, **kwargs):
        raise httpx.ReadTimeout("Read timed out on wire")

    monkeypatch.setattr(
        "scripts.gemini_maintainer.run_gemini_maintenance", fake_maintenance_raising_transport_error
    )
    ticket2 = create_ticket(
        error_type="NetworkBugTest",
        error_message="testing network timeout",
        raw_traceback='File "src/foo.py", line 2\nNetworkBugTest: timeout',
        max_attempts=2,
    )
    res2 = process_single_ticket(ticket2["ticket_id"], dry_run=False)
    assert res2["status"] == "outcome_unknown"
    assert "Cloud transport unknown outcome: ReadTimeout" in res2["resolution_summary"]


def test_effective_timeout_and_single_attempt_mock_transport(monkeypatch):
    """Regression: verify effective timeout connect=30 and read=600 are preserved on intercepted requests

    and retry_options is attempts=1.
    """
    from google.oauth2.credentials import Credentials

    monkeypatch.setattr(
        "scripts.gemini_maintainer.load_isolated_adc_credentials",
        lambda settings: Credentials(token="test-token"),
    )
    monkeypatch.setattr(
        "scripts.vertex_cloud.load_settings",
        lambda: {"project_id": "test-project", "model": MAINTENANCE_MODEL, "location": "global"},
    )

    captured_requests = []

    def handler(request):
        captured_requests.append(request)
        return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": "ack"}]}}]})

    mock_transport = httpx.MockTransport(handler)
    client, settings = get_vertex_client_and_model(transport=mock_transport)
    assert READ_TIMEOUT_SECONDS == 600.0
    assert CONNECT_TIMEOUT_SECONDS == 30.0

    chat = client.chats.create(model=MAINTENANCE_MODEL)
    chat.send_message("Ping")

    assert len(captured_requests) == 1
    req = captured_requests[0]
    assert req.extensions.get("timeout") is not None
    assert req.extensions["timeout"]["read"] == 600.0
    assert req.extensions["timeout"]["connect"] == 30.0


def test_run_local_check_isolates_data_root_and_timeout(monkeypatch):
    """Verify run_local_check strictly overrides MOUSE_HARNESS_DATA, enforces check timeouts, and sets NO_PROXY bypass."""
    monkeypatch.setenv("MOUSE_HARNESS_DATA", "/live/production/data/path")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:7897")

    captured_calls = []

    def mock_subprocess_run(
        cmd, cwd=None, capture_output=False, text=False, encoding=None, errors=None, timeout=None, env=None
    ):
        captured_calls.append({"cmd": cmd, "timeout": timeout, "env": env})
        return type("CompletedProcess", (), {"returncode": 0, "stdout": "ok", "stderr": ""})()

    monkeypatch.setattr("subprocess.run", mock_subprocess_run)

    # 1. Lint check: timeout 300, MOUSE_HARNESS_DATA isolated, proxy env removed, NO_PROXY bypass set
    res_lint = run_local_check("lint")
    assert res_lint["passed"] is True
    assert len(captured_calls) == 1
    assert captured_calls[0]["timeout"] == 300
    assert captured_calls[0]["env"]["MOUSE_HARNESS_DATA"] != "/live/production/data/path"
    assert captured_calls[0]["env"]["MOUSE_HARNESS_DATA"].endswith(".isolated_checks")
    assert "HTTPS_PROXY" not in captured_calls[0]["env"]
    assert captured_calls[0]["env"]["NO_PROXY"] == "*"
    assert captured_calls[0]["env"]["no_proxy"] == "*"

    # 2. Quality check: timeout >= 1800 (2400), MOUSE_HARNESS_DATA isolated, NO_PROXY bypass set
    res_qual = run_local_check("quality")
    assert res_qual["passed"] is True
    assert len(captured_calls) == 2
    assert captured_calls[1]["timeout"] >= 1800
    assert captured_calls[1]["env"]["MOUSE_HARNESS_DATA"].endswith(".isolated_checks")
    assert "HTTPS_PROXY" not in captured_calls[1]["env"]
    assert captured_calls[1]["env"]["NO_PROXY"] == "*"
    assert captured_calls[1]["env"]["no_proxy"] == "*"

    # 3. Direct full pytest check: must support full suite duration (>1274s, 2400s), refuting old 300s limit
    res_pytest = run_local_check("pytest")
    assert res_pytest["passed"] is True
    assert len(captured_calls) == 3
    assert captured_calls[2]["timeout"] >= 1800
    assert captured_calls[2]["timeout"] > 1275
    assert captured_calls[2]["env"]["MOUSE_HARNESS_DATA"].endswith(".isolated_checks")
    assert "HTTPS_PROXY" not in captured_calls[2]["env"]
    assert captured_calls[2]["env"]["NO_PROXY"] == "*"
    assert captured_calls[2]["env"]["no_proxy"] == "*"

    # 4. Explicit pytest targets root and integration scopes
    res_pytest_tests = run_local_check("pytest", "tests")
    assert res_pytest_tests["passed"] is True
    assert len(captured_calls) == 4
    assert captured_calls[3]["timeout"] >= 1800
    assert captured_calls[3]["timeout"] > 1275

    res_pytest_integ = run_local_check("pytest", "tests/integration")
    assert res_pytest_integ["passed"] is True
    assert len(captured_calls) == 5
    assert captured_calls[4]["timeout"] >= 1800
    assert captured_calls[4]["timeout"] > 1275


def test_run_local_check_pytest_target_validation(monkeypatch):
    """Verify run_local_check enforces strict tests/ boundaries and accepts valid nodeIDs."""
    captured_cmds = []

    def mock_subprocess_run(
        cmd, cwd=None, capture_output=False, text=False, encoding=None, errors=None, timeout=None, env=None
    ):
        captured_cmds.append(cmd)
        return type("CompletedProcess", (), {"returncode": 0, "stdout": "ok", "stderr": ""})()

    monkeypatch.setattr("subprocess.run", mock_subprocess_run)

    # Valid targets
    valid_targets = [
        "",
        "tests",
        "tests/unit/test_gemini_maintainer.py",
        "tests/unit/test_gemini_maintainer.py::test_maintainer_model_lock",
        "tests/unit/test_gemini_maintainer.py::TestClass::test_method",
        "tests/unit tests/regression",
    ]
    for vt in valid_targets:
        run_local_check("pytest", vt)

    assert len(captured_cmds) == len(valid_targets)

    # Invalid targets: lookalikes, traversal, non-tests paths, injection
    invalid_targets = [
        "tests_evil.py",
        "tests/../../outside.py",
        "tests/../outside.py",
        "src/mouse_harness/worker.py",
        "-k evil",
        "tests::",
        "tests/unit/test_gemini_maintainer.py::-k evil",
    ]
    for it in invalid_targets:
        with pytest.raises(ValueError) as exc_info:
            run_local_check("pytest", it)
        assert "pytest targets must be inside 'tests/', got:" in str(exc_info.value)


def test_offline_egress_guard_refutes_proxy_bypass():
    """Verify offline egress guard isolates proxy env vars, enforces NO_PROXY bypass, blocks egress, and honors localhost."""
    # 1. Standard proxy environment variables must all be stripped
    for var in (
        "HTTP_PROXY",
        "http_proxy",
        "HTTPS_PROXY",
        "https_proxy",
        "ALL_PROXY",
        "all_proxy",
    ):
        assert var not in os.environ

    # NO_PROXY bypass must be active to defeat Windows registry proxy fallback
    assert os.environ.get("NO_PROXY") == "*"
    assert os.environ.get("no_proxy") == "*"

    # urllib.request.proxy_bypass must evaluate to True for external hosts without network transmission
    assert urllib.request.proxy_bypass("example.com") is True
    assert urllib.request.proxy_bypass("8.8.8.8") is True

    # HTTPX client route verification without sending packets: NO_PROXY bypass leaves direct mounts
    client = httpx.Client()
    assert not any(
        k != "all://" and "proxy" in str(type(transport)).lower() for k, transport in client._mounts.items()
    )

    # 2. External direct socket connection must be blocked
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    with pytest.raises(RuntimeError) as exc_info:
        s.connect(("8.8.8.8", 80))
    assert "External network egress blocked" in str(exc_info.value)

    # 3. Localhost loopback test servers must be preserved
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    port = server.getsockname()[1]
    try:
        client_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        client_sock.connect(("127.0.0.1", port))
        client_sock.close()
    finally:
        server.close()


def test_db_sync_and_list_open_baseline_normalization_and_deduplication(tmp_path, monkeypatch):
    """Regression test for Acceptance 1, 2, 3:

    Real DB failures with missing error_type, explicit null, empty string, legacy baseline
    run, and post-baseline new failure across two sync rounds with deduplication.
    """
    monkeypatch.setenv("MOUSE_HARNESS_DATA", str(tmp_path))
    from mouse_harness.store import connect, encode, initialize

    initialize()

    tickets_dir = tmp_path / "maintenance_tickets"
    tickets_dir.mkdir(parents=True)
    monkeypatch.setattr("mouse_harness.engineering_tickets.tickets_dir", lambda: tickets_dir)
    monkeypatch.setattr("scripts.gemini_maintainer.tickets_dir", lambda: tickets_dir)

    # 1. Register historical legacy run in baseline
    legacy_run_id = "560b9c9aea3e4b00991ba0a9ff7737e9"
    legacy_fp = compute_fingerprint("HistoricalFailure", f"run:{legacy_run_id}:historical trace")
    add_to_baseline(legacy_fp)
    assert legacy_fp in get_baseline_fingerprints()

    # 2. Insert runs into DB with unique plan_id and request_id
    with connect() as db:
        db.execute("PRAGMA foreign_keys = OFF")
        # Legacy run: missing error_type key
        db.execute(
            "INSERT OR REPLACE INTO analysis_runs (id, conversation_id, plan_id, request_id, state, record, snapshot, reserved_usd, created_at, updated_at) "
            "VALUES (?, 'c', ?, ?, 'failed', ?, '{}', 0, '2026-01-01', '2026-01-01')",
            (
                legacy_run_id,
                f"plan_{legacy_run_id}",
                f"req_{legacy_run_id}",
                encode({"error_message": "historical trace"}),
            ),
        )
        # Post-baseline Run 1: explicit null error_type
        db.execute(
            "INSERT OR REPLACE INTO analysis_runs (id, conversation_id, plan_id, request_id, state, record, snapshot, reserved_usd, created_at, updated_at) "
            "VALUES ('new_run_null', 'c', 'p_null', 'r_null', 'failed', ?, '{}', 0, '2026-01-01', '2026-01-01')",
            (encode({"error_type": None, "error_message": "null error type failure"}),),
        )
        # Post-baseline Run 2: empty string error_type
        db.execute(
            "INSERT OR REPLACE INTO analysis_runs (id, conversation_id, plan_id, request_id, state, record, snapshot, reserved_usd, created_at, updated_at) "
            "VALUES ('new_run_empty', 'c', 'p_empty', 'r_empty', 'failed', ?, '{}', 0, '2026-01-01', '2026-01-01')",
            (encode({"error_type": "   ", "error_message": "empty error type failure"}),),
        )
        # Post-baseline Run 3: key absent
        db.execute(
            "INSERT OR REPLACE INTO analysis_runs (id, conversation_id, plan_id, request_id, state, record, snapshot, reserved_usd, created_at, updated_at) "
            "VALUES ('new_run_missing', 'c', 'p_missing', 'r_missing', 'failed', ?, '{}', 0, '2026-01-01', '2026-01-01')",
            (encode({"error_message": "missing key failure"}),),
        )

    # Round 1 Sync:
    synced_round_1 = sync_unhandled_framework_failures_from_db()
    # Exactly 3 post-baseline tickets created; legacy run skipped
    assert len(synced_round_1) == 3

    open_round_1 = list_open_tickets()
    assert len(open_round_1) == 3
    run_ids_open = {t["source_context"].get("run_id") for t in open_round_1}
    assert run_ids_open == {"new_run_null", "new_run_empty", "new_run_missing"}
    assert legacy_run_id not in run_ids_open

    for t in open_round_1:
        assert t["error_type"] == "UnhandledFrameworkError"

    # Round 2 Sync:
    synced_round_2 = sync_unhandled_framework_failures_from_db()
    # Deduplication: exactly 0 new tickets created on second round
    assert len(synced_round_2) == 0

    open_round_2 = list_open_tickets()
    assert len(open_round_2) == 3


def test_synthetic_fallback_fingerprint_collision_prevention_and_legacy_protection(tmp_path, monkeypatch):
    """Regression test for Acceptance 4 and 8:

    Simulate pre-existing false ticket with old synthetic fallback fingerprint.
    Verify registered old run is not dispatched, and post-baseline new run with same
    missing error_type and same message is NOT swallowed by the old ticket.
    """
    monkeypatch.setenv("MOUSE_HARNESS_DATA", str(tmp_path))
    from mouse_harness.store import connect, encode, initialize

    initialize()

    tickets_dir = tmp_path / "maintenance_tickets"
    tickets_dir.mkdir(parents=True)
    monkeypatch.setattr("mouse_harness.engineering_tickets.tickets_dir", lambda: tickets_dir)
    monkeypatch.setattr("scripts.gemini_maintainer.tickets_dir", lambda: tickets_dir)

    legacy_run_id = "560b9c9aea3e4b00991ba0a9ff7737e9"
    same_msg = "synthetic fallback timeout error"

    # Baseline registered for legacy run
    legacy_fp = compute_fingerprint("HistoricalFailure", f"run:{legacy_run_id}:{same_msg[:100]}")
    add_to_baseline(legacy_fp)

    # Pre-existing false ticket on disk with old collided fingerprint
    collided_fp = "old_collided_fingerprint_hash_123"
    old_ticket_file = tickets_dir / "ticket-5a8d19228f37.json"
    old_ticket_file.write_text(
        json.dumps(
            {
                "ticket_id": "ticket-5a8d19228f37",
                "fingerprint": collided_fp,
                "error_type": "UnhandledFrameworkError",
                "error_message": same_msg,
                "sanitized_traceback": f'File "analysis_runs", line 1, in {legacy_run_id}\nUnhandledFrameworkError: {same_msg}',
                "source_context": {"component": "database_sync", "run_id": legacy_run_id},
                "status": "outcome_unknown",
                "attempts_count": 1,
                "max_attempts": 2,
            }
        ),
        encoding="utf-8",
    )

    # Populate DB with both legacy run and new run with identical message and missing error_type
    new_run_id = "new_run_post_baseline_789"
    with connect() as db:
        db.execute("PRAGMA foreign_keys = OFF")
        db.execute(
            "INSERT OR REPLACE INTO analysis_runs (id, conversation_id, plan_id, request_id, state, record, snapshot, reserved_usd, created_at, updated_at) "
            "VALUES (?, 'c', 'p_leg', 'r_leg', 'failed', ?, '{}', 0, '2026-01-01', '2026-01-01')",
            (legacy_run_id, encode({"error_message": same_msg})),
        )
        db.execute(
            "INSERT OR REPLACE INTO analysis_runs (id, conversation_id, plan_id, request_id, state, record, snapshot, reserved_usd, created_at, updated_at) "
            "VALUES (?, 'c', 'p_new', 'r_new', 'failed', ?, '{}', 0, '2026-01-01', '2026-01-01')",
            (new_run_id, encode({"error_message": same_msg})),
        )

    # Sync
    created_ids = sync_unhandled_framework_failures_from_db()
    assert len(created_ids) == 1
    new_tid = created_ids[0]
    assert new_tid != "ticket-5a8d19228f37"

    new_ticket = load_ticket(new_tid)
    assert new_ticket["source_context"]["run_id"] == new_run_id
    assert new_ticket["fingerprint"] != collided_fp

    # Ensure legacy ticket is untouched and not reopened
    legacy_ticket_after = load_ticket("ticket-5a8d19228f37")
    assert legacy_ticket_after["source_context"]["run_id"] == legacy_run_id
    assert legacy_ticket_after["attempts_count"] == 1

    # list_open_tickets must only contain the new run
    open_tickets = list_open_tickets()
    assert len(open_tickets) == 1
    assert open_tickets[0]["ticket_id"] == new_tid

    # Sync second round: deduplicates new run
    created_round_2 = sync_unhandled_framework_failures_from_db()
    assert len(created_round_2) == 0


def test_sdk_mock_transport_connect_timeout_receipt_settlement(tmp_path, monkeypatch):
    """Regression test for Acceptance 10 & 11:

    ConnectTimeout during Google Gen AI SDK dispatch must update ticket and session receipt
    to outcome_unknown, settle in_flight call, keep response/usage None without filling zero,
    and redact headers.
    """
    tickets_dir = tmp_path / "maintenance_tickets"
    tickets_dir.mkdir(parents=True)
    sessions_dir = tickets_dir / "sessions"
    sessions_dir.mkdir(parents=True)
    monkeypatch.setattr("mouse_harness.engineering_tickets.tickets_dir", lambda: tickets_dir)
    monkeypatch.setattr("scripts.gemini_maintainer.tickets_dir", lambda: tickets_dir)

    ticket = create_ticket(
        error_type="ConnectTimeoutFault",
        error_message="TLS connection timeout",
        raw_traceback='File "src/foo.py", line 10\nConnectTimeoutFault: handshake timeout',
        source_context={"component": "worker"},
        max_attempts=2,
    )
    tid = ticket["ticket_id"]

    def timeout_handler(request):
        raise httpx.ConnectTimeout("_ssl.c:985: The handshake operation timed out", request=request)

    mock_httpx = httpx.Client(transport=httpx.MockTransport(timeout_handler))
    from google import genai
    from google.genai import types
    from google.oauth2.credentials import Credentials

    mock_client = genai.Client(
        enterprise=True,
        project="test-proj",
        location="global",
        credentials=Credentials(token="mock-secret-adc-token"),
        http_options=types.HttpOptions(
            httpx_client=mock_httpx,
            retry_options=types.HttpRetryOptions(attempts=1),
        ),
    )

    res = process_single_ticket(tid, client=mock_client, dry_run=False)
    assert res["status"] == "outcome_unknown"
    assert "ConnectTimeout" in res["resolution_summary"]

    # Verify session receipt on disk
    session_files = list(sessions_dir.glob(f"{tid}_*.json"))
    assert len(session_files) == 1
    session_data = json.loads(session_files[0].read_text(encoding="utf-8"))

    assert session_data["status"] == "outcome_unknown"
    assert "ConnectTimeout" in session_data["summary"]
    assert session_data["usage"] is None  # Not zeroed out
    assert len(session_data["dispatched_calls"]) == 1

    call = session_data["dispatched_calls"][0]
    assert call["status"] == "outcome_unknown"  # Settled, not in_flight
    assert call["finished_at"] is not None
    assert call["response_body"] is None
    assert call["response_headers"] is None
    assert call["usage"] is None  # Not filled with zero
    assert call["modelVersion"] is None

    # Headers sanitized
    assert (
        call["request_headers"].get("authorization") == "[REDACTED]"
        or call["request_headers"].get("Authorization") == "[REDACTED]"
    )

    # Ticket is not auto-requeued in open tickets
    assert not any(t["ticket_id"] == tid for t in list_open_tickets())


def test_sdk_mock_transport_read_timeout_receipt_settlement(tmp_path, monkeypatch):
    """Regression test for Acceptance 10:

    ReadTimeout settles in_flight call and marks session and ticket as outcome_unknown.
    """
    tickets_dir = tmp_path / "maintenance_tickets"
    tickets_dir.mkdir(parents=True)
    sessions_dir = tickets_dir / "sessions"
    sessions_dir.mkdir(parents=True)
    monkeypatch.setattr("mouse_harness.engineering_tickets.tickets_dir", lambda: tickets_dir)
    monkeypatch.setattr("scripts.gemini_maintainer.tickets_dir", lambda: tickets_dir)

    ticket = create_ticket(
        error_type="ReadTimeoutFault",
        error_message="Read timed out",
        raw_traceback='File "src/foo.py", line 12\nReadTimeoutFault: read timed out',
        source_context={"component": "worker"},
        max_attempts=2,
    )
    tid = ticket["ticket_id"]

    def read_timeout_handler(request):
        raise httpx.ReadTimeout("Read timed out on wire", request=request)

    mock_httpx = httpx.Client(transport=httpx.MockTransport(read_timeout_handler))
    from google import genai
    from google.genai import types
    from google.oauth2.credentials import Credentials

    mock_client = genai.Client(
        enterprise=True,
        project="test-proj",
        location="global",
        credentials=Credentials(token="mock-token"),
        http_options=types.HttpOptions(
            httpx_client=mock_httpx,
            retry_options=types.HttpRetryOptions(attempts=1),
        ),
    )

    res = process_single_ticket(tid, client=mock_client, dry_run=False)
    assert res["status"] == "outcome_unknown"
    assert "ReadTimeout" in res["resolution_summary"]

    session_files = list(sessions_dir.glob(f"{tid}_*.json"))
    assert len(session_files) == 1
    session_data = json.loads(session_files[0].read_text(encoding="utf-8"))
    assert session_data["status"] == "outcome_unknown"
    assert session_data["dispatched_calls"][0]["status"] == "outcome_unknown"


def test_sdk_mock_transport_local_type_error_after_response_marked_failed(tmp_path, monkeypatch):
    """Regression test for Acceptance 10 & 11:

    A local Python TypeError occurring AFTER a completed HTTP response must be classified
    as failed (not cloud outcome_unknown), keeping the completed call receipt and modelVersion/usage intact.
    """
    tickets_dir = tmp_path / "maintenance_tickets"
    tickets_dir.mkdir(parents=True)
    sessions_dir = tickets_dir / "sessions"
    sessions_dir.mkdir(parents=True)
    monkeypatch.setattr("mouse_harness.engineering_tickets.tickets_dir", lambda: tickets_dir)
    monkeypatch.setattr("scripts.gemini_maintainer.tickets_dir", lambda: tickets_dir)

    ticket = create_ticket(
        error_type="LocalBugAfterResponse",
        error_message="Testing local error post-response",
        raw_traceback='File "src/foo.py", line 20\nLocalBugAfterResponse: err',
        source_context={"component": "worker"},
        max_attempts=2,
    )
    tid = ticket["ticket_id"]

    def ok_handler(request):
        return httpx.Response(
            200,
            json={
                "modelVersion": "gemini-helium-001",
                "candidates": [{"content": {"parts": [{"text": "patch response"}]}}],
                "usageMetadata": {
                    "promptTokenCount": 80,
                    "candidatesTokenCount": 15,
                    "totalTokenCount": 95,
                },
            },
            request=request,
        )

    mock_httpx = httpx.Client(transport=httpx.MockTransport(ok_handler))
    from google import genai
    from google.genai import types
    from google.oauth2.credentials import Credentials

    mock_client = genai.Client(
        enterprise=True,
        project="test-proj",
        location="global",
        credentials=Credentials(token="mock-token"),
        http_options=types.HttpOptions(
            httpx_client=mock_httpx,
            retry_options=types.HttpRetryOptions(attempts=1),
        ),
    )

    # Monkeypatch is_verified_fix to raise local TypeError after response has been processed
    def failing_is_verified_fix(self):
        raise TypeError("can only concatenate str (not 'NoneType') to str")

    monkeypatch.setattr(MaintenanceSessionTracker, "is_verified_fix", failing_is_verified_fix)

    res = process_single_ticket(tid, client=mock_client, dry_run=False)
    # Must NOT be outcome_unknown
    assert res["status"] != "outcome_unknown"
    assert res["status"] in {"failed", "pending_human_review"}
    assert "Local framework execution error: TypeError" in res["resolution_summary"]

    session_files = list(sessions_dir.glob(f"{tid}_*.json"))
    assert len(session_files) == 1
    session_data = json.loads(session_files[0].read_text(encoding="utf-8"))

    # Session status must be failed, NOT outcome_unknown, NOT in_flight
    assert session_data["status"] == "failed"
    assert "TypeError" in session_data["summary"]

    # The completed HTTP call status must remain completed with real modelVersion and usage!
    call = session_data["dispatched_calls"][0]
    assert call["status"] == "completed"
    assert call["modelVersion"] == "gemini-helium-001"
    assert call["usage"]["total_token_count"] == 95

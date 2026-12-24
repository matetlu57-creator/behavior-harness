"""Unit tests for engineering fault tickets and sanitization."""

from pathlib import Path

from mouse_harness.engineering_tickets import (
    add_to_baseline,
    compute_fingerprint,
    create_ticket,
    get_baseline_fingerprints,
    initialize_history_baseline,
    is_baselined_historical_fault,
    is_eligible_framework_fault,
    list_open_tickets,
    load_ticket,
    normalize_error_type,
    sanitize_traceback,
    update_ticket,
)


def test_sanitize_traceback_removes_tokens_and_absolute_paths():
    root = Path(__file__).resolve().parents[2].as_posix()
    sample_tb = (
        "Traceback (most recent call last):\n"
        f'  File "{root}/src/mouse_harness/worker.py", line 42, in step\n'
        '    client.send(headers={"Authorization": "Bearer ya29.secret_token_12345"})\n'
        f'  File "{root}/src/mouse_harness/gcs.py", line 10, in read\n'
        '    uri = "gs://private-bucket/video-file.mp4"\n'
        "ValueError: token=super_secret_api_key_xyz"
    )
    cleaned = sanitize_traceback(sample_tb)
    assert root not in cleaned
    assert "ya29.secret_token_12345" not in cleaned
    assert "[REDACTED]" in cleaned
    assert "gs://private-bucket" not in cleaned
    assert "[GCS_OBJECT_URI]" in cleaned
    assert 'File "src/mouse_harness/worker.py", line 42' in cleaned


def test_compute_fingerprint_is_stable_for_same_stack():
    tb1 = 'File "src/mouse_harness/foo.py", line 10\nFile "src/mouse_harness/bar.py", line 20'
    tb2 = 'File "src/mouse_harness/foo.py", line 10\nFile "src/mouse_harness/bar.py", line 20'
    fp1 = compute_fingerprint("TypeError", tb1)
    fp2 = compute_fingerprint("TypeError", tb2)
    assert fp1 == fp2
    assert len(fp1) == 64


def test_filter_excludes_cancelled_and_unknown_cloud_outcomes():
    assert not is_eligible_framework_fault("DomainError", "已停止后续模型派发。", "RUN_CANCELLED")
    assert not is_eligible_framework_fault(
        "DomainError", "仍有已派发请求的费用或结果未知", "RUN_UNKNOWN_SCOPE"
    )
    assert not is_eligible_framework_fault("DomainError", "缺少完整 usage", "USAGE_UNKNOWN")
    assert not is_eligible_framework_fault("DomainError", "预算不足", "RUN_BUDGET_PAUSED")
    assert is_eligible_framework_fault("KeyError", "'missing_key'", None)
    assert is_eligible_framework_fault("AttributeError", "'NoneType' object has no attribute 'get'", None)


def test_ticket_lifecycle_and_baseline_filtering(tmp_path, monkeypatch):
    tickets_dir = tmp_path / "maintenance_tickets"
    tickets_dir.mkdir(parents=True)
    monkeypatch.setattr("mouse_harness.engineering_tickets.tickets_dir", lambda: tickets_dir)

    # 1. Create framework ticket
    tb = 'File "src/mouse_harness/parser.py", line 15, in parse\nKeyError: "event"'
    ticket = create_ticket(
        error_type="KeyError",
        error_message="KeyError: 'event'",
        raw_traceback=tb,
        source_context={"component": "analysis_worker", "run_id": "test-run-1"},
        max_attempts=2,
    )
    assert ticket is not None
    ticket_id = ticket["ticket_id"]
    assert ticket["status"] == "open"
    assert ticket["attempts_count"] == 0

    # 2. Loading ticket
    loaded = load_ticket(ticket_id)
    assert loaded["ticket_id"] == ticket_id
    assert loaded["error_type"] == "KeyError"

    # 3. Duplicate ticket returns same instance without infinite creation
    dup = create_ticket(
        error_type="KeyError",
        error_message="KeyError: 'event'",
        raw_traceback=tb,
    )
    assert dup["ticket_id"] == ticket_id

    # 4. Listing open tickets
    open_list = list_open_tickets()
    assert any(t["ticket_id"] == ticket_id for t in open_list)

    # 5. Exhausting attempts marks as pending_human_review
    update_ticket(ticket_id, attempts_count=2)
    open_after_exhaust = list_open_tickets()
    assert not any(t["ticket_id"] == ticket_id for t in open_after_exhaust)
    assert load_ticket(ticket_id)["status"] == "pending_human_review"

    # 6. Baseline prevents creation of historical issues
    fp = compute_fingerprint("KeyError", tb)
    add_to_baseline(fp)
    assert fp in get_baseline_fingerprints()
    fresh = create_ticket(
        error_type="KeyError",
        error_message="KeyError: 'event'",
        raw_traceback=tb,
    )
    assert fresh is None

    # 7. Initialize baseline batch
    added = initialize_history_baseline(["fp-historical-1", "fp-historical-2"])
    assert added == 2
    assert "fp-historical-1" in get_baseline_fingerprints()


def test_normalize_error_type():
    assert normalize_error_type(None) == "UnhandledFrameworkError"
    assert normalize_error_type("") == "UnhandledFrameworkError"
    assert normalize_error_type("   ") == "UnhandledFrameworkError"
    assert normalize_error_type("HistoricalFailure") == "HistoricalFailure"
    assert normalize_error_type("ZeroDivisionError") == "ZeroDivisionError"


def test_compute_fingerprint_filters_synthetic_analysis_runs_frame():
    # Real code frame: same fingerprint for same stack frame
    tb_real_1 = 'File "src/mouse_harness/worker.py", line 42\nValueError: err1'
    tb_real_2 = 'File "src/mouse_harness/worker.py", line 42\nValueError: err2'
    assert compute_fingerprint("ValueError", tb_real_1) == compute_fingerprint("ValueError", tb_real_2)

    # Synthetic DB fallback frame: 'analysis_runs' line 1 must NOT collide across distinct run_ids!
    tb_synth_run1 = 'File "analysis_runs", line 1, in run_alpha_111\nUnhandledFrameworkError: same message'
    tb_synth_run2 = 'File "analysis_runs", line 1, in run_beta_222\nUnhandledFrameworkError: same message'
    fp_run1 = compute_fingerprint("UnhandledFrameworkError", tb_synth_run1)
    fp_run2 = compute_fingerprint("UnhandledFrameworkError", tb_synth_run2)
    assert fp_run1 != fp_run2

    # But for the SAME run_id, fingerprint is stable and deterministic
    fp_run1_repeat = compute_fingerprint("UnhandledFrameworkError", tb_synth_run1)
    assert fp_run1 == fp_run1_repeat


def test_is_baselined_historical_fault_checks_both_normalized_and_legacy_fingerprints(tmp_path, monkeypatch):
    tickets_dir = tmp_path / "maintenance_tickets"
    tickets_dir.mkdir(parents=True)
    monkeypatch.setattr("mouse_harness.engineering_tickets.tickets_dir", lambda: tickets_dir)

    run_id = "560b9c9aea3e4b00991ba0a9ff7737e9"
    err_msg = "test historical run"

    # Register only legacy HistoricalFailure fingerprint in baseline
    legacy_fp = compute_fingerprint("HistoricalFailure", f"run:{run_id}:{err_msg[:100]}")
    add_to_baseline(legacy_fp)

    # A check with normalized UnhandledFrameworkError must match via legacy fallback
    assert is_baselined_historical_fault(
        "UnhandledFrameworkError",
        run_id=run_id,
        error_message=err_msg,
    )

    # An unregistered new run must return False
    assert not is_baselined_historical_fault(
        "UnhandledFrameworkError",
        run_id="brand_new_run_999",
        error_message=err_msg,
    )

"""Unit tests for SQLite FTS5 repair experience memory and engineering repair safeguards."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from mouse_harness.engineering_repair import (
    FAULT_BEHAVIOR_DISAGREEMENT,
    FAULT_RATE_LIMIT_OR_NETWORK,
    FAULT_REPRODUCIBLE_CODE_DEFECT,
    FAULT_SCHEMA_INVALID,
    REQUIRED_ACCEPTANCE_ITEMS,
    AcceptanceEvidence,
    check_edit_scope,
    classify_fault,
    create_isolated_worktree,
    is_protected_path,
    remove_worktree,
    should_circuit_break,
)
from mouse_harness.engineering_tickets import (
    record_repair_experience,
    repair_memory_db_path,
    sanitize_fts5_query,
    search_repair_experience,
)


def _patch_tickets_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    tdir = tmp_path / "maintenance_tickets"
    tdir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr("mouse_harness.engineering_tickets.tickets_dir", lambda: tdir)
    return tdir


def _complete_acceptance_dict() -> dict:
    return {
        "original_reproduction": {
            "passed": True,
            "evidence": "pytest tests/unit/test_crop.py failed on old revision abc123",
        },
        "change_scope": {
            "passed": True,
            "evidence": "git diff touches only src/mouse_harness/video_only.py and targeted test",
        },
        "static_checks": {
            "passed": True,
            "evidence": "ruff check exited 0",
        },
        "defect_regression": {
            "passed": True,
            "evidence": "pytest tests/unit/test_crop.py passed after patch",
        },
        "integration_tests": {
            "passed": True,
            "evidence": "pytest tests/unit/test_engineering_tickets.py passed",
        },
        "independent_review": {
            "passed": True,
            "evidence": "Independent verifier approved diff and checks",
        },
        "runtime_verification": {
            "passed": True,
            "evidence": "Verified loaded revision and 2x repeat across restart with 0 repair tokens",
            "loaded_revision": "abc123def456",
            "restarted": True,
            "repeat_count": 2,
            "new_repair_tokens": 0,
        },
    }


def test_repair_experience_fts5_record_search_and_clue_only(tmp_path, monkeypatch):
    tdir = _patch_tickets_dir(tmp_path, monkeypatch)
    assert repair_memory_db_path() == tdir / "repair_memory.sqlite3"

    # Search before DB exists returns empty list without creating DB
    assert search_repair_experience("KeyError") == []
    assert not (tdir / "repair_memory.sqlite3").exists()

    rec1 = record_repair_experience(
        ticket_id="ticket-001",
        fingerprint="fp-aaa111",
        error_type="KeyError",
        module="src/mouse_harness/parser.py",
        root_cause="Missing optional field when parsing Bearer ya29.secret_tok response",
        patch_summary="Use .get() fallback while keeping schema validation strict",
        tests_run=["tests/unit/test_parser.py", "ruff check src/mouse_harness/parser.py"],
        revision="rev100",
        status="resolved",
    )
    assert rec1["verified_clue_only"] is True
    assert rec1["clue_only"] is True
    assert rec1["proof_of_current_fix"] is False
    assert "ya29.secret_tok" not in rec1["root_cause"]
    assert "[REDACTED]" in rec1["root_cause"]

    record_repair_experience(
        ticket_id="ticket-002",
        fingerprint="fp-bbb222",
        error_type="ValueError",
        module="src/mouse_harness/video_only.py",
        root_cause="Off-by-one half-open frame boundary in crop validator",
        patch_summary="Clamp check changed to strict right <= frame_count",
        tests_run="tests/video_only_regressions/test_video.py",
        revision="rev200",
        status="resolved",
    )

    hits = search_repair_experience("boundary crop")
    assert len(hits) == 1
    assert hits[0]["ticket_id"] == "ticket-002"
    assert hits[0]["clue_only"] is True
    assert hits[0]["verified_clue_only"] is True
    assert hits[0]["proof_of_current_fix"] is False

    # Exact filters combined with query and filter-only query
    filtered = search_repair_experience(
        "fallback",
        error_type="KeyError",
        module="src/mouse_harness/parser.py",
        fingerprint="fp-aaa111",
    )
    assert len(filtered) == 1
    assert filtered[0]["ticket_id"] == "ticket-001"
    assert search_repair_experience("", fingerprint="fp-bbb222")[0]["ticket_id"] == "ticket-002"
    assert search_repair_experience("fallback", error_type="ValueError") == []


def test_repair_experience_fts5_sanitizes_injection_and_special_tokens(tmp_path, monkeypatch):
    _patch_tickets_dir(tmp_path, monkeypatch)
    record_repair_experience(
        ticket_id="ticket-003",
        fingerprint="fp-ccc333",
        error_type="TypeError",
        module="src/mouse_harness/worker.py",
        root_cause="None passed to parser",
        patch_summary="Guard None input explicitly",
        tests_run=["tests/unit/test_worker.py"],
        revision="rev300",
    )

    malicious_queries = [
        '") OR * -- DROP TABLE repair_experiences; --',
        'NOT AND OR NEAR/3 (parser:"""',
        "***:::((()))",
    ]
    for q in malicious_queries:
        res = search_repair_experience(q)
        assert isinstance(res, list)
    assert sanitize_fts5_query('foo "bar" OR *') == '"foo" "bar" "OR"'

    # Confirm table intact and safe query still matches
    assert len(search_repair_experience("parser None")) == 1


def test_repair_experience_rejects_video_answer_payloads_and_non_clue_flag(tmp_path, monkeypatch):
    _patch_tickets_dir(tmp_path, monkeypatch)

    with pytest.raises(ValueError, match="video-answer"):
        record_repair_experience(
            ticket_id="ticket-bad-1",
            fingerprint="fp-bad-1",
            error_type="ValueError",
            module="src/mouse_harness/video_only.py",
            root_cause="test",
            patch_summary="test",
            tests_run="pytest",
            revision="rev1",
            behavior_labels=["Attack"],
        )

    with pytest.raises(ValueError, match="video-answer"):
        record_repair_experience(
            ticket_id="ticket-bad-2",
            fingerprint="fp-bad-2",
            error_type="ValueError",
            module="src/mouse_harness/video_only.py",
            root_cause="test",
            patch_summary="test",
            tests_run="pytest",
            revision="rev1",
            metadata={"nested": {"tracks": [{"mouse_id": 1}]}},
        )

    with pytest.raises(ValueError, match="verified_clue_only"):
        record_repair_experience(
            ticket_id="ticket-bad-3",
            fingerprint="fp-bad-3",
            error_type="ValueError",
            module="src/mouse_harness/video_only.py",
            root_cause="test",
            patch_summary="test",
            tests_run="pytest",
            revision="rev1",
            verified_clue_only=False,
        )


def test_classify_fault_all_four_classes_and_outcome_unknown():
    # 1. rate_limit_or_network (known transient)
    transient = classify_fault("ServiceUnavailable", "503 transient timeout", http_status=503)
    assert transient["fault_class"] == FAULT_RATE_LIMIT_OR_NETWORK
    assert transient["auto_retry_allowed"] is True
    assert transient["outcome_unknown"] is False

    # 1b. rate_limit_or_network with outcome_unknown MUST pause without auto-retry
    unknown = classify_fault(
        "TimeoutError",
        "paid request timed out; outcome unknown",
        error_code="USAGE_UNKNOWN",
        outcome_unknown=True,
    )
    assert unknown["fault_class"] == FAULT_RATE_LIMIT_OR_NETWORK
    assert unknown["auto_retry_allowed"] is False
    assert unknown["outcome_unknown"] is True
    assert unknown["requires_human_review"] is True

    # 2. schema_invalid (single vs recurring)
    schema_once = classify_fault("ValidationError", "invalid structured output JSON", recurrence_count=1)
    assert schema_once["fault_class"] == FAULT_SCHEMA_INVALID
    assert schema_once["allowed_action"] == "return_validation_errors_to_model"
    assert schema_once["auto_retry_allowed"] is True

    schema_repeat = classify_fault("JSONDecodeError", "invalid json", recurrence_count=2)
    assert schema_repeat["fault_class"] == FAULT_SCHEMA_INVALID
    assert schema_repeat["allowed_action"] == "return_validation_errors_and_inspect_contract"

    # 3. reproducible_code_defect (including numeric/identifier false-positive regressions)
    code_bug = classify_fault("KeyError", "'frame_count'")
    assert code_bug["fault_class"] == FAULT_REPRODUCIBLE_CODE_DEFECT
    assert code_bug["allowed_action"] == "isolate_worktree_reproduce_and_patch"

    frames_bug = classify_fault("AssertionError", "expected 4290 frames at line 503")
    assert frames_bug["fault_class"] == FAULT_REPRODUCIBLE_CODE_DEFECT

    key_bug = classify_fault("KeyError", "network_id missing")
    assert key_bug["fault_class"] == FAULT_REPRODUCIBLE_CODE_DEFECT

    timeout_key_bug = classify_fault("KeyError", "timeout_ms missing")
    assert timeout_key_bug["fault_class"] == FAULT_REPRODUCIBLE_CODE_DEFECT

    http_429 = classify_fault("HTTPError", "HTTP 429 Too Many Requests")
    assert http_429["fault_class"] == FAULT_RATE_LIMIT_OR_NETWORK

    net_err = classify_fault("ConnectionError", "network unreachable")
    assert net_err["fault_class"] == FAULT_RATE_LIMIT_OR_NETWORK

    # 4. behavior_disagreement MUST NOT auto-retry or rewrite scientific conclusions
    disagree = classify_fault("ReviewMismatch", "行为分歧: Attack vs Chasing")
    assert disagree["fault_class"] == FAULT_BEHAVIOR_DISAGREEMENT
    assert disagree["auto_retry_allowed"] is False
    assert disagree["requires_human_review"] is True


def test_protected_paths_and_edit_scope():
    protected_samples = [
        "src/mouse_harness/auth.py",
        "src/mouse_harness/billing_service.py",
        "src/mouse_harness/budget_guard.py",
        "src/mouse_harness/harness_calls_ledger.py",
        "src/mouse_harness/acceptance_gate.py",
        "src/mouse_harness/rollback_manager.py",
        "scripts/run_quality.py",
        "scripts/gemini_maintainer.py",
        "scripts/validate_repository.py",
        "scripts/vertex_cloud.py",
        "src/mouse_harness/engineering_repair.py",
        "src/mouse_harness/analysis_worker.py",
        "src/mouse_harness/harness_session.py",
        "src/mouse_harness/behavior_test.py",
        "src/mouse_harness/conversation_store.py",
        "src/mouse_harness/autonomous_agent.py",
        r"F:\behavior harness\src\mouse_harness\engineering_repair.py",
        "data/harness.sqlite3",
        "data/raw/sample.mp4",
        "secrets/service_account.json",
        ".env.production",
        "reference/tracks.json",
    ]
    for path in protected_samples:
        assert is_protected_path(path), f"Expected protected: {path}"

    normal_samples = [
        "src/mouse_harness/video_only.py",
        "src/mouse_harness/engineering_tickets.py",
        "src/mouse_harness/metadata_parser.py",
        "src/mouse_harness/author_notes.py",
        "tests/unit/test_engineering_repair_fts.py",
    ]
    for path in normal_samples:
        assert not is_protected_path(path), f"Expected unprotected: {path}"

    blocked = check_edit_scope(["src/mouse_harness/video_only.py", "src/mouse_harness/budget_guard.py"])
    assert blocked["allowed"] is False
    assert blocked["requires_separate_authorization"] is True
    assert len(blocked["protected_paths"]) == 1

    authorized = check_edit_scope(
        ["src/mouse_harness/budget_guard.py"],
        allow_protected=True,
    )
    assert authorized["allowed"] is True
    assert authorized["requires_separate_authorization"] is True

    clean = check_edit_scope(normal_samples)
    assert clean["allowed"] is True
    assert clean["requires_separate_authorization"] is False


def test_circuit_breaker_two_consecutive_failures_without_new_evidence():
    assert should_circuit_break([]) is False
    assert should_circuit_break([{"passed": False, "evidence_fingerprint": "e1"}]) is False

    # Same evidence twice -> trip
    assert (
        should_circuit_break(
            [
                {"passed": False, "evidence_fingerprint": "e1"},
                {"passed": False, "evidence_fingerprint": "e1"},
            ]
        )
        is True
    )

    # New evidence on second failure -> do not trip yet
    assert (
        should_circuit_break(
            [
                {"passed": False, "evidence_fingerprint": "e1"},
                {"passed": False, "evidence_fingerprint": "e2"},
            ]
        )
        is False
    )

    # Missing evidence on second failure -> trip
    assert (
        should_circuit_break(
            [
                {"passed": False, "evidence_fingerprint": "e1"},
                {"passed": False},
            ]
        )
        is True
    )

    # Recovery pass resets streak
    assert (
        should_circuit_break(
            [
                {"passed": False, "evidence_fingerprint": "e1"},
                {"passed": True, "evidence_fingerprint": "ok"},
                {"passed": False, "evidence_fingerprint": "e1"},
            ]
        )
        is False
    )

    # Repeating previously seen evidence without a pass -> trip
    assert (
        should_circuit_break(
            [
                {"status": "failed", "evidence": "e1"},
                {"status": "failed", "evidence": "e2"},
                {"status": "failed", "evidence": "e1"},
            ]
        )
        is True
    )


def test_isolated_worktree_create_and_cleanup_in_tmp_repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    wt = tmp_path / "isolated_wt"

    def _git(*args: str) -> str:
        proc = subprocess.run(
            ["git", "-C", str(repo), *args],
            capture_output=True,
            text=True,
            check=True,
        )
        return proc.stdout.strip()

    _git("init")
    _git("config", "user.email", "test@example.com")
    _git("config", "user.name", "Test User")
    (repo / "sample.py").write_text("VALUE = 1\n", encoding="utf-8")
    _git("add", "sample.py")
    _git("commit", "-m", "initial")
    first_rev = _git("rev-parse", "HEAD")

    (repo / "sample.py").write_text("VALUE = 2\n", encoding="utf-8")
    _git("add", "sample.py")
    _git("commit", "-m", "second")

    with pytest.raises(ValueError, match="Invalid git revision"):
        create_isolated_worktree(repo, "--bad-flag", wt)

    created = create_isolated_worktree(repo, first_rev, wt)
    assert created == wt.resolve()
    assert (created / "sample.py").read_text(encoding="utf-8") == "VALUE = 1\n"
    assert (repo / "sample.py").read_text(encoding="utf-8") == "VALUE = 2\n"

    remove_worktree(repo, created)
    assert not created.exists()


def test_acceptance_evidence_requires_all_seven_items_and_runtime_checks():
    complete = AcceptanceEvidence.from_dict(_complete_acceptance_dict())
    passed, errors = complete.validate()
    assert passed is True
    assert errors == []
    assert complete.can_close_ticket() is True
    complete.require_valid()

    # Missing each of the 7 items blocks closure
    for key in REQUIRED_ACCEPTANCE_ITEMS:
        data = _complete_acceptance_dict()
        del data[key]
        ev = AcceptanceEvidence.from_dict(data)
        ok, errs = ev.validate()
        assert ok is False
        assert f"missing:{key}" in errs

    # Failed item blocks closure
    failed_data = _complete_acceptance_dict()
    failed_data["independent_review"]["passed"] = False
    ev_failed = AcceptanceEvidence.from_dict(failed_data)
    assert ev_failed.can_close_ticket() is False
    with pytest.raises(ValueError, match="failed:independent_review"):
        ev_failed.require_valid()

    # Runtime verification missing restart / <2 repeats / nonzero repair tokens blocks closure
    bad_rt = _complete_acceptance_dict()
    bad_rt["runtime_verification"].update(
        {
            "loaded_revision": "",
            "restarted": False,
            "repeat_count": 1,
            "new_repair_tokens": 500,
        }
    )
    ok_rt, errs_rt = AcceptanceEvidence.from_dict(bad_rt).validate()
    assert ok_rt is False
    assert "missing_field:runtime_verification.loaded_revision" in errs_rt
    assert "not_restarted:runtime_verification.restarted" in errs_rt
    assert "insufficient_repeats:runtime_verification.repeat_count" in errs_rt
    assert "unexpected_repair_tokens:runtime_verification.new_repair_tokens" in errs_rt

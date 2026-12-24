"""Scoped file failures and model stop receipts, with only temporary local files."""

import copy
import errno
import json
import zipfile
from types import SimpleNamespace

import pytest

from mouse_harness import delivery
from mouse_harness.domain import DomainError
from mouse_harness.harness_tools import declarations, function_response, invoke
from mouse_harness.store import connect, encode


@pytest.fixture
def tool_case(tmp_path, monkeypatch):
    monkeypatch.setenv("MOUSE_HARNESS_DATA", str(tmp_path / "data"))
    with connect() as db:
        db.executescript("""
        CREATE TABLE harness_tools(
          id TEXT PRIMARY KEY,run_id TEXT NOT NULL,attempt_id TEXT,name TEXT NOT NULL,
          arguments TEXT NOT NULL,state TEXT NOT NULL,result TEXT NOT NULL,
          created_at TEXT NOT NULL,updated_at TEXT NOT NULL);
        """)
    snapshot = {
        "run_id": "a" * 32,
        "plan": {
            "agent_runtime": "google_sdk_interactions_v1",
            "agent_repair_policy": "gemini_tools_v1",
            "delivery_policy": "gemini_tools_archive_v1",
        },
    }

    def call(name, args, *, export_action=None, source_snapshot=None):
        return invoke(
            name,
            args,
            snapshot=snapshot if source_snapshot is None else source_snapshot,
            chunk={"index": 0},
            tracks=[],
            attempt_id="synthetic-model-call",
            evidence_round=0,
            stage="export_files" if name == "stage_behavior_exports" else "deliver_archive",
            export_action=export_action,
        )

    def rows():
        with connect() as db:
            return [dict(row) for row in db.execute("SELECT * FROM harness_tools ORDER BY rowid")]

    return SimpleNamespace(snapshot=snapshot, call=call, rows=rows, root=tmp_path)


@pytest.mark.parametrize("operation", ["stage_behavior_exports", "audit_run_exports", "finalize_run_archive"])
@pytest.mark.parametrize("failure", ["missing_file", "bad_zip"])
def test_file_failures_return_structured_function_results_without_sensitive_exception_text(
    tool_case, monkeypatch, operation, failure
):
    secret_path = tool_case.root / "synthetic-private-secret.zip"
    if failure == "bad_zip":
        secret_path.write_bytes(b"synthetic corrupt zip")

    def fail(*args, **kwargs):
        if failure == "bad_zip":
            with zipfile.ZipFile(secret_path):
                pytest.fail("corrupt ZIP was accepted")
        secret_path.read_bytes()

    if operation == "audit_run_exports":
        monkeypatch.setattr(delivery, "run_archive_manifest", fail)
    elif operation == "finalize_run_archive":
        monkeypatch.setattr(delivery, "finalize_run_archive", fail)
    args = {} if operation == "stage_behavior_exports" else {"version": "draft"}
    if operation == "finalize_run_archive":
        args["expected_manifest_sha256"] = "f" * 64
    result, pending = tool_case.call(operation, args, export_action=fail)
    assert pending is None
    assert result["error"] == "TOOL_FILE_OPERATION_FAILED"
    assert result["operation"] == operation
    assert result["exception_type"] == ("BadZipFile" if failure == "bad_zip" else "FileNotFoundError")
    assert result["errno"] == (None if failure == "bad_zip" else errno.ENOENT)
    assert "synthetic-private-secret" not in encode(result)
    assert str(tool_case.root) not in encode(result)
    assert tool_case.rows()[0]["state"] == "blocked"
    assert json.loads(tool_case.rows()[0]["result"]) == result
    wrapped = function_response({"name": operation, "id": "original-model-tool-id"}, result)
    assert wrapped["functionResponse"] == {
        "name": operation,
        "id": "original-model-tool-id",
        "response": result,
    }


def test_disk_full_details_are_redacted_and_completed_export_can_be_retried_by_model(tool_case):
    calls = 0

    def export():
        nonlocal calls
        calls += 1
        if calls == 1:
            raise OSError(errno.ENOSPC, "synthetic-secret-token", str(tool_case.root / "private.mp4"))
        return {"status": "staged", "candidate_count": 2, "files_per_clip": 4, "requires_review": True}

    first, _ = tool_case.call("stage_behavior_exports", {}, export_action=export)
    original_row = tool_case.rows()[0]
    assert first["error"] == "TOOL_FILE_OPERATION_FAILED" and first["errno"] == errno.ENOSPC
    assert "synthetic-secret-token" not in encode(first)
    second, _ = tool_case.call("stage_behavior_exports", {}, export_action=export)
    assert second["status"] == "staged" and calls == 2
    rows = tool_case.rows()
    assert rows[0] == original_row
    assert rows[1]["id"] != original_row["id"]
    assert [row["state"] for row in rows] == ["blocked", "completed"]
    assert all(row["name"] == "stage_behavior_exports" for row in rows)
    assert json.loads(rows[1]["result"]) == second


@pytest.mark.parametrize(
    "exception", [OSError(errno.ENOSPC, "legacy failure"), zipfile.BadZipFile("legacy failure")]
)
def test_legacy_routes_keep_original_file_exceptions(tool_case, exception):
    legacy = copy.deepcopy(tool_case.snapshot)
    legacy["plan"].pop("agent_runtime")

    def fail():
        raise exception

    with pytest.raises(type(exception)) as caught:
        tool_case.call("stage_behavior_exports", {}, source_snapshot=legacy, export_action=fail)
    assert caught.value is exception
    assert tool_case.rows()[0]["state"] == "started"


def test_ffmpeg_domain_error_still_returns_existing_error_code(tool_case):
    def fail():
        raise DomainError("Synthetic encoder failed", "EXPORT_MEDIA_DECODE_ERROR")

    result, _ = tool_case.call("stage_behavior_exports", {}, export_action=fail)
    assert result == {"error": "EXPORT_MEDIA_DECODE_ERROR", "message": "Synthetic encoder failed"}
    assert tool_case.rows()[0]["state"] == "blocked"


def test_report_failure_is_only_declared_when_agent_repair_is_enabled():
    def names(tools):
        return {tool["name"] for group in tools for tool in group["functionDeclarations"]}

    assert "report_run_failure" not in names(declarations(delivery=True))
    tools = declarations(delivery=True, agent_repair=True)
    assert names(tools) - names(declarations(delivery=True)) == {"report_run_failure"}
    declaration = next(
        tool for tool in tools[0]["functionDeclarations"] if tool["name"] == "report_run_failure"
    )
    assert declaration["parameters"]["required"] == ["message"]
    assert set(declaration["parameters"]["properties"]) == {"message"}


def test_report_failure_journals_model_diagnosis_without_export_or_fact_mutation(tool_case):
    before = copy.deepcopy(tool_case.snapshot)
    diagnosis = "服务器导出工具持续报告磁盘空间不足；已有数据未完成审核，需要用户处理存储后继续。"
    result, pending = tool_case.call(
        "report_run_failure",
        {"message": diagnosis},
        export_action=lambda: pytest.fail("a stop report must not export or modify files"),
    )
    assert pending is None
    assert result == {"status": "model_stopped", "diagnosis": diagnosis, "requires_user_action": True}
    assert tool_case.snapshot == before
    rows = tool_case.rows()
    assert len(rows) == 1 and rows[0]["state"] == "completed"
    assert json.loads(rows[0]["arguments"]) == {"message": diagnosis}
    assert json.loads(rows[0]["result"]) == result


@pytest.mark.parametrize(
    "plan_change", [{"agent_runtime": None}, {"agent_repair_policy": None}, {"agent_repair_policy": "other"}]
)
def test_report_failure_requires_both_new_sdk_runtime_and_frozen_repair_policy(tool_case, plan_change):
    snapshot = copy.deepcopy(tool_case.snapshot)
    snapshot["plan"].update(plan_change)
    result, pending = tool_case.call(
        "report_run_failure", {"message": "Synthetic failure"}, source_snapshot=snapshot
    )
    assert result["error"] == "TOOL_NOT_ALLOWED" and pending is None
    assert tool_case.rows()[0]["state"] == "blocked"


@pytest.mark.parametrize(
    "arguments",
    [{}, {"message": 7}, {"message": ""}, {"message": "  "}, {"message": "failed", "path": "arbitrary"}],
)
def test_report_failure_rejects_invalid_or_extra_parameters(tool_case, arguments):
    result, pending = tool_case.call("report_run_failure", arguments)
    assert result["error"] == "TOOL_ARGUMENT_INVALID" and pending is None
    assert tool_case.rows()[0]["state"] == "blocked"


def test_repair_policy_does_not_whitelist_shell_or_source_edit_tools(tool_case):
    result, pending = tool_case.call("execute_shell", {"command": "synthetic"})
    assert result["error"] == "TOOL_NOT_ALLOWED" and pending is None

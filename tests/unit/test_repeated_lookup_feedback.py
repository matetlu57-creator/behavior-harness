"""Scoped readonly lookup reuse using synthetic data and isolated SQLite receipts."""

import copy
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from mouse_harness.harness_tools import invoke
from mouse_harness.store import connect, encode


@pytest.fixture
def lookup(tmp_path, monkeypatch):
    monkeypatch.setenv("MOUSE_HARNESS_DATA", str(tmp_path / "data"))
    with connect() as db:
        db.executescript("""
        CREATE TABLE harness_tools(
          id TEXT PRIMARY KEY,run_id TEXT NOT NULL,attempt_id TEXT,name TEXT NOT NULL,
          arguments TEXT NOT NULL,state TEXT NOT NULL,result TEXT NOT NULL,
          created_at TEXT NOT NULL,updated_at TEXT NOT NULL);
        CREATE TABLE graph_calls(id TEXT PRIMARY KEY,run_id TEXT NOT NULL,record TEXT NOT NULL);
        CREATE TABLE harness_calls(id TEXT PRIMARY KEY,run_id TEXT NOT NULL,record TEXT NOT NULL);
        """)
    metadata = tmp_path / "metadata.json"
    metadata.write_text(encode({"clip": {"fps": 10, "width": 64, "height": 48}}), encoding="utf-8")
    run_id = "a" * 32
    binding = {"scope_id": "synthetic-plan:0", "input_revision": "i" * 64, "evidence_revision": "e" * 64}
    snapshot = {
        "run_id": run_id,
        "plan": {"fps": 10, "analysis_basis": "video_pixels_only", "json_access": "gemini_tools_v1"},
        "input_report": {
            "files": [
                {
                    "name": "metadata.json",
                    "path": str(metadata),
                    "sha256": hashlib.sha256(metadata.read_bytes()).hexdigest(),
                }
            ]
        },
    }
    chunk = {"index": 0, "start_frame": 0, "end_frame": 5}
    tracks = [
        {
            "frame": i,
            "time": i / 10,
            "detections": [{"track_id": 1, "box": [1, 2, 30, 40], "keypoints": [[2, 3, 0.9]] * 7}],
        }
        for i in range(5)
    ]

    def attempt(identifier, *, bound=None, run=run_id, table="graph_calls"):
        key = "context" if table == "graph_calls" else "context_binding"
        with connect() as db:
            db.execute(
                f"INSERT INTO {table} VALUES(?,?,?)",
                (identifier, run, encode({key: copy.deepcopy(binding if bound is None else bound)})),
            )

    def call(
        name,
        args,
        identifier,
        *,
        source_snapshot=None,
        source_tracks=None,
        stage="event_refine",
        export_action=None,
    ):
        return invoke(
            name,
            args,
            snapshot=source_snapshot or snapshot,
            chunk=chunk,
            tracks=tracks if source_tracks is None else source_tracks,
            attempt_id=identifier,
            evidence_round=0,
            stage=stage,
            export_action=export_action,
        )

    def rows():
        with connect() as db:
            return [dict(r) for r in db.execute("SELECT * FROM harness_tools ORDER BY rowid")]

    return SimpleNamespace(
        run_id=run_id,
        binding=binding,
        snapshot=snapshot,
        chunk=chunk,
        tracks=tracks,
        metadata=metadata,
        attempt=attempt,
        call=call,
        rows=rows,
    )


@pytest.mark.parametrize("name", ["read_tracks_at_times", "read_source_metadata"])
def test_identical_lookup_reuses_full_result_and_adds_feedback_without_editing_original(
    lookup, monkeypatch, name
):
    case = lookup
    case.attempt("graph-first")
    case.attempt("graph-repeat")
    args = (
        {"times_seconds": [0.1, 0.3], "include_keypoints": False}
        if name == "read_tracks_at_times"
        else {"filename": "metadata.json"}
    )
    original, change = case.call(name, args, "graph-first")
    assert not change and "error" not in original
    saved = case.rows()[0]
    reordered = dict(reversed(list(args.items())))

    class NoTrackRead:
        def __len__(self):
            pytest.fail("a completed identical immutable lookup must not read tracks again")

    read_text = Path.read_text

    def no_metadata_read(path, *a, **kw):
        assert path != case.metadata, "a completed immutable metadata lookup must not read again"
        return read_text(path, *a, **kw)

    monkeypatch.setattr(Path, "read_text", no_metadata_read)
    repeated, pending = case.call(name, reordered, "graph-repeat", source_tracks=NoTrackRead())
    assert pending is None
    feedback = repeated["repeated_lookup_feedback"]
    assert feedback["kind"] == "repeated_immutable_query"
    assert feedback["source_tool_id"] == saved["id"]
    assert feedback["result_reused"] and feedback["data_unchanged"]
    assert feedback["new_visual_evidence"] is False
    assert all(word in feedback["next_step"] for word in ("kept", "rejected", "unresolved"))
    assert {k: v for k, v in repeated.items() if k != "repeated_lookup_feedback"} == original
    rows = case.rows()
    assert rows[0] == saved
    assert rows[1]["id"] != saved["id"] and rows[1]["state"] == "completed"
    assert json.loads(rows[1]["result"]) == repeated


@pytest.mark.parametrize("table", ["graph_calls", "harness_calls"])
def test_lookup_binding_is_resolved_from_graph_context_or_paid_context_binding(lookup, table):
    case = lookup
    case.attempt("first", table=table)
    case.attempt("second", table=table)
    args = {"filename": "metadata.json"}
    case.call("read_source_metadata", args, "first")
    repeated, _ = case.call("read_source_metadata", args, "second")
    assert repeated["repeated_lookup_feedback"]["source_tool_id"] == case.rows()[0]["id"]


@pytest.mark.parametrize(
    "field",
    ["scope_id", "input_revision", "evidence_revision", "run_id", "missing_binding", "missing_attempt"],
)
def test_lookup_never_reuses_results_across_or_without_complete_bindings(lookup, field):
    case = lookup
    case.attempt("first")
    args = {"filename": "metadata.json"}
    case.call("read_source_metadata", args, "first")
    snapshot = copy.deepcopy(case.snapshot)
    changed = {**case.binding, field: "different"}
    if field == "run_id":
        snapshot["run_id"] = "b" * 32
        case.attempt("second", run=snapshot["run_id"])
    elif field == "missing_binding":
        case.attempt("second", bound={})
    elif field != "missing_attempt":
        case.attempt("second", bound=changed)
    current, _ = case.call("read_source_metadata", args, "second", source_snapshot=snapshot)
    assert "error" not in current and "repeated_lookup_feedback" not in current


def test_arrays_keep_order_and_json_boolean_is_not_numeric_zero(lookup):
    case = lookup
    for identifier in ("first", "array-reversed", "invalid-type"):
        case.attempt(identifier)
    args = {"times_seconds": [0.1, 0.3], "include_keypoints": False}
    case.call("read_tracks_at_times", args, "first")
    reordered, _ = case.call("read_tracks_at_times", {**args, "times_seconds": [0.3, 0.1]}, "array-reversed")
    assert "repeated_lookup_feedback" not in reordered
    assert [f["requested_time"] for f in reordered["frames"]] == [0.3, 0.1]
    invalid, _ = case.call("read_tracks_at_times", {**args, "include_keypoints": 0}, "invalid-type")
    assert invalid["error"] == "TOOL_ARGUMENT_INVALID" and "repeated_lookup_feedback" not in invalid


@pytest.mark.parametrize("prior_state", ["started", "blocked", "failed", "completed_error"])
def test_only_completed_successful_lookup_results_can_be_reused(lookup, prior_state):
    case = lookup
    case.attempt("first")
    case.attempt("second")
    args = {"filename": "metadata.json"}
    case.call("read_source_metadata", args, "first")
    identifier = case.rows()[0]["id"]
    with connect() as db:
        if prior_state == "completed_error":
            db.execute(
                "UPDATE harness_tools SET result=? WHERE id=?", (encode({"error": "SYNTHETIC"}), identifier)
            )
        else:
            db.execute("UPDATE harness_tools SET state=? WHERE id=?", (prior_state, identifier))
    current, _ = case.call("read_source_metadata", args, "second")
    assert "error" not in current and "repeated_lookup_feedback" not in current


def test_blocked_arguments_and_changed_permissions_are_not_bypassed_by_lookup_reuse(lookup):
    case = lookup
    case.attempt("first")
    case.attempt("second")
    args = {"filename": "metadata.json"}
    case.call("read_source_metadata", args, "first")
    snapshot = copy.deepcopy(case.snapshot)
    snapshot["plan"]["json_access"] = None
    result, _ = case.call("read_source_metadata", args, "second", source_snapshot=snapshot)
    assert result["error"] == "TOOL_NOT_ALLOWED"
    assert "repeated_lookup_feedback" not in result


def test_export_tool_with_same_arguments_is_never_cached(lookup):
    case = lookup
    case.attempt("first")
    case.attempt("second")
    case.snapshot["plan"]["delivery_policy"] = "gemini_tools_archive_v1"
    executions = []

    def export():
        executions.append("executed")
        return {"status": "staged", "execution": len(executions)}

    first, _ = case.call("stage_behavior_exports", {}, "first", stage="export_files", export_action=export)
    second, _ = case.call("stage_behavior_exports", {}, "second", stage="export_files", export_action=export)
    assert first["execution"] == 1 and second["execution"] == 2
    assert len(executions) == 2 and "repeated_lookup_feedback" not in second


def test_repeat_chain_keeps_original_completion_reference_and_complete_payload(lookup):
    case = lookup
    args = {"times_seconds": [0.1, 0.3], "include_keypoints": False}
    results = []
    for identifier in ("first", "second", "third"):
        case.attempt(identifier)
        result, _ = case.call("read_tracks_at_times", args, identifier)
        results.append(result)
    original_id = case.rows()[0]["id"]
    assert all(r["repeated_lookup_feedback"]["source_tool_id"] == original_id for r in results[1:])
    assert all(r["frames"] == results[0]["frames"] for r in results[1:])

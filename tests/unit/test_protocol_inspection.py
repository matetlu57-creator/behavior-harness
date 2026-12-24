"""Diagnostic inspection must agree with the server's chronological tool history."""

import json

from mouse_harness import agent_repair


def test_historical_answers_are_not_missing_and_real_missing_call_remains(tmp_path, monkeypatch):
    monkeypatch.setattr(agent_repair, "data_root", lambda: tmp_path)
    folder = tmp_path / "harness_context" / "run" / "failed"
    folder.mkdir(parents=True)
    request = {
        "previous_interaction_id": "prior",
        "input": [
            {
                "type": "function_result",
                "call_id": "new",
                "name": "read_task_memory",
                "result": [{"type": "text", "text": "{}"}],
            }
        ],
    }
    (folder / "sdk-request.json").write_text(json.dumps(request), encoding="utf-8")
    prior = folder.parent / "previous"
    prior.mkdir()
    raw = {
        "id": "prior",
        "steps": [
            {"type": "function_call", "id": "old", "name": "read_source_metadata"},
            {"type": "function_result", "call_id": "old"},
            {"type": "function_call", "id": "new", "name": "read_task_memory"},
            {"type": "function_call", "id": "actually-missing", "name": "read_tracks"},
        ],
    }
    (prior / "sdk-poll-response.json").write_text(json.dumps(raw), encoding="utf-8")
    unrelated = folder.parent / "unrelated"
    unrelated.mkdir()
    (unrelated / "sdk-poll-response.json").write_text(
        json.dumps({"id": "other", "steps": [{"type": "function_result", "call_id": "actually-missing"}]}),
        encoding="utf-8",
    )
    report = agent_repair.inspect_tool(
        "check_failed_protocol", {}, run_id="run", failure={"call_id": "failed"}, provider=None
    )
    assert report["missing_tool_results"] == ["actually-missing"]
    assert report["checks"] == [
        {"call_id": "new", "matched_prior_call": True, "matched_name": True, "json_text_valid": True}
    ]

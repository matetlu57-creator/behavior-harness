import json
from pathlib import Path

from test_langgraph_workflow import offline as offline, no_network as no_network
from test_real_behavior_graph import PaidFake, prepared
from mouse_harness.behavior_test import run_authorized
from mouse_harness.graph_runtime import trace


def test_whole_video_understanding_detection_and_refinement_share_one_uri(
    client, offline, tmp_path, monkeypatch
):
    run = prepared(client, offline, tmp_path, monkeypatch, whole=True)
    run_authorized(**run, provider_factory=PaidFake)
    current = trace(run["run_id"])
    assert current["state"] == "awaiting_confirmation", current
    assert current["video_understanding"]["status"] == "model_proposed_unreviewed"
    assert current["clip_overlap_audit"]["status"] == "verified"
    from mouse_harness.config import data_root

    paths = list((data_root() / "harness_context" / run["run_id"]).glob("*/request.json"))
    assert len(paths) == 2
    for path in paths:
        payload = json.loads(path.read_text(encoding="utf-8"))
        assert [f["name"] for f in payload["tools"][0]["functionDeclarations"]] == ["read_task_memory"]
        for item in payload["contents"]:
            for part in item["parts"]:
                if "fileData" in part:
                    assert part["mediaProcessing"] == "AGENTIC" and "videoMetadata" not in part
    uris = [
        p["fileData"]["fileUri"]
        for path in paths
        for c in json.loads(path.read_text(encoding="utf-8"))["contents"]
        for p in c["parts"]
        if "fileData" in p
    ]
    assert len(uris) == 2 and len(set(uris)) == 1
    assert current["cloud_calls"] == 2
    assert len(current["token_usage"]["calls"]) == 2
    assert Path(tmp_path / "authorization_scope.json").is_file()

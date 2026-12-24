import copy
import json

import pytest

from mouse_harness.config import SPEC
from mouse_harness.domain import (
    DEFAULT_GRAPH,
    DomainError,
    inspect_inputs,
    validate_prompt,
    validate_workflow,
)


def test_original_graph_keeps_bounded_identity_loops():
    result = validate_workflow(copy.deepcopy(DEFAULT_GRAPH))
    assert result["valid"]
    assert result["nodes"] == 18
    assert any(
        e["source"] == "request_evidence" and e["target"] == "identity_guard" for e in DEFAULT_GRAPH["edges"]
    )


@pytest.mark.parametrize(
    "mutation", ["skip_identity", "delete_guard", "unbounded", "duplicate", "code", "driver"]
)
def test_reject_unsafe_graph(mutation):
    graph = copy.deepcopy(DEFAULT_GRAPH)
    if mutation == "skip_identity":
        graph["edges"][0]["target"] = "behavior_detect"
    elif mutation == "delete_guard":
        graph["nodes"] = [n for n in graph["nodes"] if n["id"] != "export_gate"]
    elif mutation == "unbounded":
        graph["limits"]["max_model_calls_per_scope"] = 999
    elif mutation == "duplicate":
        graph["nodes"][1] = graph["nodes"][0]
    elif mutation == "code":
        graph["nodes"][0]["settings"]["python"] = "eval('1')"
    else:
        graph["driver"]["stop_new_paid_dispatch_on_budget_limit"] = False
    with pytest.raises(DomainError):
        validate_workflow(graph)


def test_layout_has_no_semantic_effect():
    graph = copy.deepcopy(DEFAULT_GRAPH)
    graph["nodes"][0]["position"] = {"x": 1234, "y": -40}
    assert validate_workflow(graph)["valid"]


def test_prompt_missing_and_unknown_variables_rejected():
    text = (SPEC / "prompts/30_behavior_detect.txt").read_text(encoding="utf-8")
    assert "confirmed_identity_json" in validate_prompt("30_behavior_detect", text)
    with pytest.raises(DomainError, match="缺少变量"):
        validate_prompt("30_behavior_detect", text.replace("{{confirmed_identity_json}}", ""))
    with pytest.raises(DomainError, match="未知变量"):
        validate_prompt("30_behavior_detect", text + "{{api_key}}")


def test_sample_has_real_counts_and_no_review_inheritance():
    report = inspect_inputs(
        [SPEC / "fixtures/legacy_samples" / n for n in ("tracks.json", "metadata.json", "annotation.json")]
    )
    assert report["valid"]
    assert report["frame_count"] == 40
    assert report["observations"] > 0
    assert not report["inherited_reviews"]
    assert not report["video_available"]
    assert not report["media_verified"]
    assert any("缺少对应原视频" in w for w in report["warnings"])


def test_input_rejects_missing_keypoints_and_leaves_source_untouched(tmp_path):
    path = tmp_path / "tracks.json"
    raw = json.dumps([{"frame": 0, "detections": [{"box": [0, 0, 10, 10], "keypoints": []}]}])
    path.write_text(raw)
    with pytest.raises(DomainError, match="七个"):
        inspect_inputs([path])
    assert path.read_text() == raw


def test_malformed_metadata_is_domain_error(tmp_path):
    path = tmp_path / "metadata.json"
    path.write_text("[1,2]")
    with pytest.raises(DomainError, match="必须为对象"):
        inspect_inputs([path])


def test_unhashable_workflow_fields_are_validation_errors():
    graph = copy.deepcopy(DEFAULT_GRAPH)
    graph["nodes"][0]["id"] = ["invalid"]
    with pytest.raises(DomainError, match="字段类型"):
        validate_workflow(graph)

import copy
import pytest
from pydantic import ValidationError

from mouse_harness.candidate_contract import CandidateResponse, WholeCandidateResponse
from mouse_harness.workflow_contract import stage_schema
from mouse_harness.conversation_intent import make_plan


def test_whole_candidate_cap_changes_only_opt_in_contract():
    candidate = {
        "behavior_id": "Grooming",
        "start_seconds": 0.0,
        "end_seconds": 1.0,
        "onset_uncertainty": [0.0, 0.0],
        "offset_uncertainty": [1.0, 1.0],
        "visual_track_ids": [1],
        "participants_complete": True,
        "confidence": "low",
        "evidence_id": "fixture",
        "visible_evidence_summary": "TEST_ONLY",
    }
    value = {
        "candidates": [copy.deepcopy(candidate) for _ in range(100)],
        "coverage": [{"behavior_id": "Grooming", "decision": "candidates", "notes": "TEST_ONLY"}],
    }
    assert len(WholeCandidateResponse.model_validate(value).candidates) == 100
    with pytest.raises(ValidationError):
        CandidateResponse.model_validate(value)
    value["candidates"].append(candidate)
    with pytest.raises(ValidationError):
        WholeCandidateResponse.model_validate(value)
    schema = stage_schema(
        "behavior_detect",
        identity_policy="preserve_visual_ids",
        export_profile="dataset_review_v2",
        evidence_mode="whole_video_v1",
    )
    assert "video_understanding" in schema["required"]


def test_whole_plan_rejects_partial_range_instead_of_widening_upload():
    report = {"valid": True, "input_complete": True, "declared_clip": {"fps": 30}, "frame_count": 10000}
    plan, reason = make_plan(
        {"behavior_ids": ["Grooming"], "range": [0, 20]},
        report,
        {},
        "TEST_ONLY",
        evidence_mode="whole_video_v1",
    )
    assert plan is None and "整视频" in reason


def test_category_counts_schema_and_paged_behavior_result():
    from mouse_harness.workflow_contract import CategoryCounts

    counts = {
        "Attack": 2,
        "Chasing": 1,
        "Grooming": 3,
        "GroupDispersal": 0,
        "GroupSynchronousMovement": 0,
        "Huddling": 1,
        "Rearing": 4,
        "SocialAggregation": 1,
    }
    validated = CategoryCounts.model_validate(counts)
    assert validated.Attack == 2
    assert validated.Rearing == 4

    # Extra or missing categories are forbidden
    with pytest.raises(ValidationError):
        CategoryCounts.model_validate({**counts, "Unknown": 1})
    bad_missing = dict(counts)
    del bad_missing["Attack"]
    with pytest.raises(ValidationError):
        CategoryCounts.model_validate(bad_missing)

    # Schema for behavior_detect includes total_detected_count_per_category
    schema = stage_schema(
        "behavior_detect",
        identity_policy="preserve_visual_ids",
        export_profile="dataset_review_v2",
        evidence_mode="whole_video_v1",
        execution_policy="completion_driven_v1",
    )
    assert "total_detected_count_per_category" in schema["properties"]
    prop = schema["properties"]["total_detected_count_per_category"]
    assert set(prop["properties"]) == {
        "Attack",
        "Chasing",
        "Grooming",
        "GroupDispersal",
        "GroupSynchronousMovement",
        "Huddling",
        "Rearing",
        "SocialAggregation",
    }


def test_count_before_list_schema_order_and_required():
    from mouse_harness.workflow_contract import stage_schema

    # 1. New count_before_list_v1 policy: required, NOT nullable, ordered before candidates
    schema_new = stage_schema(
        "behavior_detect",
        identity_policy="preserve_visual_ids",
        export_profile="dataset_review_v2",
        evidence_mode="whole_video_v1",
        execution_policy="completion_driven_v1",
        category_count_policy="count_before_list_v1",
    )
    assert "total_detected_count_per_category" in schema_new["required"]
    assert not schema_new["properties"]["total_detected_count_per_category"].get("nullable")
    prop_keys_new = list(schema_new["properties"].keys())
    assert prop_keys_new.index("total_detected_count_per_category") < prop_keys_new.index("candidates")

    # Also for shared_video_summary_v1
    schema_anchored = stage_schema(
        "behavior_detect",
        identity_policy="preserve_visual_ids",
        export_profile="dataset_review_v2",
        evidence_mode="whole_video_v1",
        execution_policy="completion_driven_v1",
        video_context_policy="shared_video_summary_v1",
        category_count_policy="count_before_list_v1",
    )
    assert "total_detected_count_per_category" in schema_anchored["required"]
    assert not schema_anchored["properties"]["total_detected_count_per_category"].get("nullable")
    anchored_keys = list(schema_anchored["properties"].keys())
    assert anchored_keys.index("total_detected_count_per_category") < anchored_keys.index("candidates")

    # 2. Legacy policy (None): NOT in required, nullable=True
    schema_legacy = stage_schema(
        "behavior_detect",
        identity_policy="preserve_visual_ids",
        export_profile="dataset_review_v2",
        evidence_mode="whole_video_v1",
        execution_policy="completion_driven_v1",
        category_count_policy=None,
    )
    assert "total_detected_count_per_category" not in schema_legacy.get("required", [])
    assert schema_legacy["properties"]["total_detected_count_per_category"].get("nullable") is True


def test_count_before_list_parse_stage_validation():
    import json
    from mouse_harness.domain import DomainError
    from mouse_harness.workflow_contract import parse_stage

    valid_payload = {
        "request_id": "req1",
        "evidence_revision": "rev1",
        "evidence_ids": ["ev1"],
        "decision": "resolved",
        "video_understanding": {
            "scene_summary": "test scene",
            "visible_subjects_summary": "test mice",
            "visibility_limitations": [],
            "temporal_observations": [],
        },
        "total_detected_count_per_category": {
            "Attack": 0,
            "Chasing": 0,
            "Grooming": 0,
            "GroupDispersal": 0,
            "GroupSynchronousMovement": 0,
            "Huddling": 0,
            "Rearing": 0,
            "SocialAggregation": 0,
        },
        "candidates": [],
        "coverage": [{"behavior_id": "Attack", "decision": "no_event_observed", "notes": "none"}],
        "analysis_progress": {
            "start_seconds": 0.0,
            "end_seconds": 10.0,
            "has_more": False,
            "notes": "done",
        },
    }

    def make_body(val):
        return {"candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": json.dumps(val)}]}}]}

    # Valid payload parses under count_before_list_v1
    res = parse_stage(
        make_body(valid_payload),
        "behavior_detect",
        identity_policy="preserve_visual_ids",
        evidence_mode="whole_video_v1",
        execution_policy="completion_driven_v1",
        category_count_policy="count_before_list_v1",
    )
    assert res["total_detected_count_per_category"]["Attack"] == 0

    # Missing total_detected_count_per_category is REJECTED under count_before_list_v1
    missing_counts = dict(valid_payload)
    del missing_counts["total_detected_count_per_category"]
    with pytest.raises(DomainError) as exc:
        parse_stage(
            make_body(missing_counts),
            "behavior_detect",
            identity_policy="preserve_visual_ids",
            evidence_mode="whole_video_v1",
            execution_policy="completion_driven_v1",
            category_count_policy="count_before_list_v1",
        )
    assert exc.value.code == "MODEL_RESULT_INVALID"

    # Null total_detected_count_per_category is REJECTED under count_before_list_v1
    null_counts = {**valid_payload, "total_detected_count_per_category": None}
    with pytest.raises(DomainError) as exc:
        parse_stage(
            make_body(null_counts),
            "behavior_detect",
            identity_policy="preserve_visual_ids",
            evidence_mode="whole_video_v1",
            execution_policy="completion_driven_v1",
            category_count_policy="count_before_list_v1",
        )
    assert exc.value.code == "MODEL_RESULT_INVALID"

    # Missing a category is REJECTED under count_before_list_v1
    partial_counts = {
        **valid_payload,
        "total_detected_count_per_category": {
            "Attack": 0,
            "Chasing": 0,
            # missing Grooming, etc.
        },
    }
    with pytest.raises(DomainError) as exc:
        parse_stage(
            make_body(partial_counts),
            "behavior_detect",
            identity_policy="preserve_visual_ids",
            evidence_mode="whole_video_v1",
            execution_policy="completion_driven_v1",
            category_count_policy="count_before_list_v1",
        )
    assert exc.value.code == "MODEL_RESULT_INVALID"

    # Negative count is REJECTED under count_before_list_v1
    neg_counts = {
        **valid_payload,
        "total_detected_count_per_category": {
            **valid_payload["total_detected_count_per_category"],
            "Attack": -1,
        },
    }
    with pytest.raises(DomainError) as exc:
        parse_stage(
            make_body(neg_counts),
            "behavior_detect",
            identity_policy="preserve_visual_ids",
            evidence_mode="whole_video_v1",
            execution_policy="completion_driven_v1",
            category_count_policy="count_before_list_v1",
        )
    assert exc.value.code == "MODEL_RESULT_INVALID"

    # Legacy: missing or null counts PASSES when category_count_policy is None
    res_legacy_missing = parse_stage(
        make_body(missing_counts),
        "behavior_detect",
        identity_policy="preserve_visual_ids",
        evidence_mode="whole_video_v1",
        execution_policy="completion_driven_v1",
        category_count_policy=None,
    )
    assert res_legacy_missing["total_detected_count_per_category"] is None

    res_legacy_null = parse_stage(
        make_body(null_counts),
        "behavior_detect",
        identity_policy="preserve_visual_ids",
        evidence_mode="whole_video_v1",
        execution_policy="completion_driven_v1",
        category_count_policy=None,
    )
    assert res_legacy_null["total_detected_count_per_category"] is None


def test_workflow_context_and_planning_freeze_category_count_policy():
    from mouse_harness.graph_definition import defaults
    from mouse_harness.graph_planning import apply_prompt_profile
    from mouse_harness.provider_profile import CURRENT_PROFILE
    from mouse_harness.workflow_context import build_stage_payload

    config = defaults()
    config["category_count_policy"] = "count_before_list_v1"
    config["evidence_mode"] = "whole_video_v1"
    config["execution_policy"] = "completion_driven_v1"

    plan = {
        "id": "p1",
        "fps": 30,
        "start_frame": 0,
        "end_frame": 300,
        "source_start_seconds": 0.0,
        "source_end_seconds": 10.0,
        "provider_profile": copy.deepcopy(CURRENT_PROFILE),
        "analysis_basis": "video_pixels_only",
        "behaviors": [],
        "input_hashes": [],
        "workflow": {"limits": {"context_bytes": 10000000, "tool_calls_per_stage": 10}},
    }
    apply_prompt_profile(plan, config, 1)
    assert plan["category_count_policy"] == "count_before_list_v1"

    payload, context = build_stage_payload(
        plan,
        chunk={"index": 0, "start_frame": 0, "end_frame": 300},
        evidences=[{"id": "ev1", "uri": "gs://b/v.mp4"}],
        units=[],
        stage="behavior_detect",
        request_id="req1",
        tracks=[],
        pose_metadata={},
        memory={"facts": {}},
        check_size=False,
    )
    schema = payload["generationConfig"]["responseSchema"]
    assert "total_detected_count_per_category" in schema["required"]
    assert not schema["properties"]["total_detected_count_per_category"].get("nullable")
    prop_keys = list(schema["properties"].keys())
    assert prop_keys.index("total_detected_count_per_category") < prop_keys.index("candidates")
    assert context.get("category_count_policy") == "count_before_list_v1"

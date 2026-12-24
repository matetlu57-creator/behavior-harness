import copy

import pytest

from mouse_harness.conversation_intent import definitions, make_plan, parse_intent


@pytest.fixture
def available():
    return definitions([])


@pytest.mark.parametrize("text", ["不要理毛，找跳跃", "不要理毛和站立", "找理毛和跳跃", "理毛和跳跃"])
def test_unknown_or_negated_target_never_silently_reuses_previous(text, available):
    intent = parse_intent(text, available, {"behavior_ids": ["Grooming", "Rearing"]})
    plan, reply = make_plan(intent, None, available, "test")
    assert plan is None
    assert intent["behavior_ids"] != ["Grooming", "Rearing"]
    assert "行为" in reply or "判据" in reply


def test_all_with_exclusions_and_time_only_followup(available):
    intent = parse_intent("找全部行为，不要理毛和站立", available)
    assert len(intent["behavior_ids"]) == 6
    assert "Grooming" not in intent["behavior_ids"] and "Rearing" not in intent["behavior_ids"]
    previous = {"behavior_ids": ["Chasing"], "range": [0, 60], "clip_duration_s": 3}
    changed = parse_intent("改为前20秒，每段5秒", available, previous)
    assert changed["behavior_ids"] == ["Chasing"]
    assert changed["range"] == [0, 20] and changed["clip_duration_s"] == 5


def test_custom_definition_and_count_are_conversation_plan_only(available):
    original = copy.deepcopy(available)
    intent = parse_intent(
        "跳跃定义为四肢同时离地后落地；参与数量1只；最短持续0.2秒；前2秒；每段1秒", available
    )
    report = {
        "id": "a" * 32,
        "input_complete": True,
        "valid": True,
        "declared_clip": {"fps": 10},
        "frame_count": 20,
        "files": [{"name": "v.mp4", "sha256": "b" * 64}],
    }
    plan, _ = make_plan(intent, report, available, "test")
    assert plan["behavior_names"] == ["跳跃"]
    content = plan["behaviors"][0]["content"]
    assert content["participant_count"] == {"min": 1, "max": 1}
    assert content["min_duration_s"] == 0.2 and content["clip_duration_s"] == 1
    assert set(content["behavior_prompts"]) == {"detect", "refine"}
    assert available == original
    followup = parse_intent("参与数量至少2只", available, intent)
    assert followup["behavior_ids"] == intent["behavior_ids"]
    assert followup["overrides"]["participant_count"] == {"min": 2, "max": None}


def test_whole_video_not_silently_first_window_and_limits_explicit(available):
    report = {
        "id": "a" * 32,
        "input_complete": True,
        "valid": True,
        "declared_clip": {"fps": 30},
        "frame_count": 17864,
        "files": [{"name": "v.mp4", "sha256": "b" * 64}],
    }
    plan, _ = make_plan(parse_intent("找追逐", available), report, available, "test")
    assert plan["end_frame"] == 17864 and plan["chunk_count"] > 1
    assert plan["max_generation_calls"] == len(plan["chunks"]) * 8
    assert plan["workflow"]["version"] == "identity_first_v1"
    assert sum(chunk["core_end"] - chunk["core_start"] for chunk in plan["chunks"]) == 17864

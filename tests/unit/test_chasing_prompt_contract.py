"""Scientific prompt regressions; these do not validate video recognition accuracy."""

import pytest

from mouse_harness.behavior_catalog import behavior_presets
from mouse_harness.behavior_prompts import prompt_defaults
from mouse_harness.visual_prompt_profiles import MODELS, STRATEGIES, presets


def test_catalog_requires_visually_fast_directional_following_and_matching_boundaries():
    chasing = next(item for item in behavior_presets() if item["id"] == "Chasing")
    content = chasing["content"]
    assert "视觉上快速" in content["definition"] and "必要条件" in content["definition"]
    assert "速度快不是充分条件" in content["definition"]
    exclusions = "\n".join(content["exclusions"])
    for alternative in ("慢速跟随", "普通靠近", "独立并行"):
        assert alternative in exclusions
    assert "首次同时满足" in content["onset_rule"]
    assert "快速" in content["onset_rule"] and "定向追随" in content["onset_rule"]
    assert "任一必要条件" in content["offset_rule"]
    assert "终止" in content["offset_rule"]
    assert content["min_duration_s"] is None


def test_legacy_checklists_require_speed_and_following_without_padding_the_event():
    guidance = prompt_defaults("Chasing")
    assert "视觉上快速" in guidance["detect"] and "必要条件" in guidance["detect"]
    assert "速度快不是充分条件" in guidance["detect"]
    assert "首次同时满足" in guidance["refine"]
    assert "任一必要条件" in guidance["refine"]
    for misleading_context in ("静止", "慢走", "padding", ">0.7"):
        assert misleading_context in guidance["refine"]
    assert "不自行设定未标定的数字速度阈值" in guidance["detect"]


@pytest.mark.parametrize("model", MODELS)
def test_visual_profiles_apply_the_same_fast_chasing_and_crop_conditions(model):
    content = presets()["profiles"][model]["behaviors"]["Chasing"]
    assert "视觉上快速" in content["definition"] and "必要条件" in content["definition"]
    assert "速度快不是充分条件" in content["definition"]
    for alternative in ("慢速跟随", "普通靠近", "独立并行"):
        assert alternative in content["definition"]
    assert "或必须高速" not in content["definition"]
    assert "未标定的数字速度阈值" in content["definition"]
    assert "快速" in content["behavior_prompts"]["detect"]
    refine = content["behavior_prompts"]["refine"]
    assert "首次同时满足" in refine and "任一必要条件" in refine
    for misleading_context in ("静止", "慢走", "padding", ">0.7"):
        assert misleading_context in refine
    assert content["min_duration_s"] is None


def test_visual_models_keep_counts_and_thresholds_but_have_independent_review_guidance():
    profiles = presets()["profiles"]
    flash, argon = (profiles[model] for model in MODELS)
    assert len(flash["behaviors"]) == 8
    assert flash["behaviors"].keys() == argon["behaviors"].keys()
    for key in flash["behaviors"]:
        for field in ("behavior_id", "participant_count", "min_duration_s", "merge_gap_s"):
            assert flash["behaviors"][key][field] == argon["behaviors"][key][field]
        assert flash["behaviors"][key]["behavior_prompts"] != argon["behaviors"][key]["behavior_prompts"]
    assert flash["system"] != argon["system"]
    for stage, strategy in (("behavior_detect", "detect"), ("event_refine", "refine")):
        assert flash["stages"][stage] != argon["stages"][stage]
        for model, profile in profiles.items():
            assert STRATEGIES[model][strategy] in profile["stages"][stage]


@pytest.mark.parametrize("model", MODELS)
def test_visual_search_covers_every_selected_class_and_keeps_statuses_distinct(model):
    profile = presets()["profiles"][model]
    system = profile["system"]
    detect = profile["stages"]["behavior_detect"]
    assert "全部授权范围" in system and "本次全部所选行为" in system
    assert "八类均被选择" in system
    assert "不能只搜索已经发现的类别" in detect
    assert "未观察到" in detect and "未决" in detect and "未处理" in detect
    assert "no_event_observed" in detect and "已检查" in detect
    assert "未处理范围不能视为阴性" in detect
    assert "不因预期八类就补齐八个阳性" in detect

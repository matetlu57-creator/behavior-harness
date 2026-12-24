from mouse_harness.behavior_progress import accept_discovery_page, accept_refinement_page, refinement_page
from mouse_harness.execution_policy import call_limit_reached


def test_progress_conflict_provides_exact_constraints_without_accepting_or_changing_page():
    import copy
    import pytest
    from mouse_harness.domain import DomainError

    data = {"events": [], "discovery_cursor_seconds": 0.0}
    value = {
        "analysis_progress": {
            "start_seconds": 0.0,
            "end_seconds": 595.46,
            "has_more": False,
            "notes": "synthetic progress",
        },
        "candidates": [],
    }
    original = copy.deepcopy((data, value))
    with pytest.raises(DomainError) as caught:
        accept_discovery_page(data, value, [], [], {"call_id": "original"}, duration=17864 / 30, fps=30)
    assert caught.value.code == "ANALYSIS_PROGRESS_INVALID"
    feedback = getattr(caught.value, "feedback", {})
    assert feedback["target_end_seconds"] == 17864 / 30
    assert feedback["expected_start_seconds"] == 0
    assert feedback["reported_progress"] == value["analysis_progress"]
    assert feedback["failed_checks"] == ["completion_matches_endpoint"]
    assert (data, value) == original


def test_progress_repair_cannot_leave_an_unprocessable_subframe_tail():
    import pytest
    from mouse_harness.domain import DomainError

    value = {
        "analysis_progress": {
            "start_seconds": 0.0,
            "end_seconds": 595.46,
            "has_more": True,
            "notes": "synthetic progress",
        },
        "candidates": [],
    }
    with pytest.raises(DomainError) as caught:
        accept_discovery_page({"events": []}, value, [], [], {}, duration=17864 / 30, fps=30)
    assert caught.value.feedback["failed_checks"] == ["remaining_frames_for_next_page"]
    assert caught.value.feedback["can_advance_more_frames"] is False


def test_single_response_limit_does_not_discard_more_than_one_hundred_events():
    data = {"events": []}
    coverage = [{"behavior_id": "Grooming", "decision": "candidates", "notes": "fixture"}]
    for start, end, count in [(0.0, 2.0, 100), (2.0, 4.0, 20)]:
        events = [{"candidate_id": f"{start}_{i}", "behavior_id": "Grooming"} for i in range(count)]
        value = {
            "analysis_progress": {
                "start_seconds": start,
                "end_seconds": end,
                "has_more": end < 4,
                "notes": "fixture",
            },
            "candidates": [{"start_seconds": start, "end_seconds": end}] * count,
        }
        more = accept_discovery_page(
            data, value, events, coverage, {"call_id": str(start)}, duration=4, fps=30
        )
        assert more == (end < 4)
    assert len(data["events"]) == 120
    data["local_candidates"] = [{"candidate_id": e["candidate_id"], "event": {}} for e in data["events"]]
    for expected_size in [100, 20]:
        page = refinement_page(data)
        assert len(page) == expected_size
        kept = [dict(e) for e in data["events"] if e["candidate_id"] in {c["candidate_id"] for c in page}]
        value = {"refinements": [{"candidate_id": c["candidate_id"], "decision": "kept"} for c in page]}
        accept_refinement_page(data, value, kept, {"call_id": "refine"})
    assert data["refine_offset"] == len(data["events"]) == 120
    assert all(e["discovery_source"] and e["refine_source"] for e in data["events"])


def test_old_snapshot_limit_stays_effective_and_new_policy_is_completion_driven():
    old = {"max_generation_calls": 4, "workflow": {"limits": {"calls_per_chunk": 4}}}
    assert not call_limit_reached(old, 3, 3)
    assert call_limit_reached(old, 4, 4)
    new = {**old, "max_generation_calls": None, "execution_policy": "completion_driven_v1"}
    assert not call_limit_reached(new, 10000, 10000)


def test_total_detected_count_per_category_verified_at_completion_boundary():
    import pytest
    from mouse_harness.domain import DomainError

    data = {"events": []}
    coverage = [
        {"behavior_id": "Attack", "decision": "candidates", "notes": "ok"},
        {"behavior_id": "Rearing", "decision": "candidates", "notes": "ok"},
    ]
    events = [
        {"candidate_id": "c1", "behavior_id": "Attack"},
        {"candidate_id": "c2", "behavior_id": "Attack"},
        {"candidate_id": "c3", "behavior_id": "Rearing"},
    ]
    all_categories = {
        "Attack": 2,
        "Chasing": 0,
        "Grooming": 0,
        "GroupDispersal": 0,
        "GroupSynchronousMovement": 0,
        "Huddling": 0,
        "Rearing": 1,
        "SocialAggregation": 0,
    }
    # Success case: counts match accumulated events
    val_ok = {
        "analysis_progress": {
            "start_seconds": 0.0,
            "end_seconds": 10.0,
            "has_more": False,
            "notes": "done",
        },
        "candidates": [
            {"start_seconds": 1.0, "end_seconds": 2.0},
            {"start_seconds": 3.0, "end_seconds": 4.0},
            {"start_seconds": 5.0, "end_seconds": 6.0},
        ],
        "total_detected_count_per_category": dict(all_categories),
    }
    more = accept_discovery_page(data, val_ok, events, coverage, {"call_id": "c1"}, duration=10.0, fps=30)
    assert more is False
    assert data["discovery_complete"] is True
    assert data["total_detected_count_per_category"] == all_categories
    assert len(data["events"]) == 3

    # Mismatch case: reported Attack count is 5, but only 2 observed
    data_bad = {"events": []}
    val_mismatch = {
        "analysis_progress": {
            "start_seconds": 0.0,
            "end_seconds": 10.0,
            "has_more": False,
            "notes": "done",
        },
        "candidates": [
            {"start_seconds": 1.0, "end_seconds": 2.0},
            {"start_seconds": 3.0, "end_seconds": 4.0},
            {"start_seconds": 5.0, "end_seconds": 6.0},
        ],
        "total_detected_count_per_category": {**all_categories, "Attack": 5},
    }
    with pytest.raises(DomainError) as exc:
        accept_discovery_page(
            data_bad, val_mismatch, events, coverage, {"call_id": "c1"}, duration=10.0, fps=30
        )
    assert exc.value.code == "ANALYSIS_PROGRESS_INVALID"
    feedback = exc.value.feedback
    assert "total_detected_counts_match_accumulated_events" in feedback["failed_checks"]
    assert feedback["repair_scope"] == "category_counts_and_events_alignment"
    assert "Attack" in feedback["mismatched_categories"]
    assert feedback["mismatched_categories"]["Attack"]["reported"] == 5
    assert feedback["mismatched_categories"]["Attack"]["observed"] == 2
    # Ensure data_bad was NOT mutated
    assert data_bad["events"] == []


def test_intermediate_page_cannot_report_fewer_counts_than_accumulated():
    import pytest
    from mouse_harness.domain import DomainError

    data = {"events": []}
    coverage = [{"behavior_id": "Attack", "decision": "candidates", "notes": "p1"}]
    events = [
        {"candidate_id": "c1", "behavior_id": "Attack"},
        {"candidate_id": "c2", "behavior_id": "Attack"},
    ]
    all_categories = {
        "Attack": 1,  # Reports 1, but page already has 2!
        "Chasing": 0,
        "Grooming": 0,
        "GroupDispersal": 0,
        "GroupSynchronousMovement": 0,
        "Huddling": 0,
        "Rearing": 0,
        "SocialAggregation": 0,
    }
    val = {
        "analysis_progress": {
            "start_seconds": 0.0,
            "end_seconds": 5.0,
            "has_more": True,
            "notes": "page 1",
        },
        "candidates": [
            {"start_seconds": 1.0, "end_seconds": 2.0},
            {"start_seconds": 3.0, "end_seconds": 4.0},
        ],
        "total_detected_count_per_category": all_categories,
    }
    with pytest.raises(DomainError) as exc:
        accept_discovery_page(data, val, events, coverage, {"call_id": "c1"}, duration=10.0, fps=30)
    assert exc.value.code == "ANALYSIS_PROGRESS_INVALID"
    assert "total_detected_counts_match_accumulated_events" in exc.value.feedback["failed_checks"]
    assert data["events"] == []


def test_count_before_list_policy_rejects_missing_null_and_incomplete_counts():
    import pytest
    from mouse_harness.domain import DomainError

    all_categories = {
        "Attack": 0,
        "Chasing": 0,
        "Grooming": 0,
        "GroupDispersal": 0,
        "GroupSynchronousMovement": 0,
        "Huddling": 0,
        "Rearing": 0,
        "SocialAggregation": 0,
    }
    base_val = {
        "analysis_progress": {
            "start_seconds": 0.0,
            "end_seconds": 10.0,
            "has_more": False,
            "notes": "done",
        },
        "candidates": [],
    }

    # 1. Missing count field with policy enabled -> rejected
    data = {"events": []}
    with pytest.raises(DomainError) as exc:
        accept_discovery_page(
            data,
            base_val,
            [],
            [],
            {"call_id": "c1"},
            duration=10.0,
            fps=30,
            category_count_policy="count_before_list_v1",
        )
    assert exc.value.code == "ANALYSIS_PROGRESS_INVALID"
    assert "total_detected_counts_match_accumulated_events" in exc.value.feedback["failed_checks"]
    assert exc.value.feedback["missing_or_invalid_category_counts"] is True

    # 2. None count field with policy enabled -> rejected
    val_null = {**base_val, "total_detected_count_per_category": None}
    with pytest.raises(DomainError) as exc:
        accept_discovery_page(
            {"events": []},
            val_null,
            [],
            [],
            {"call_id": "c1"},
            duration=10.0,
            fps=30,
            category_count_policy="count_before_list_v1",
        )
    assert exc.value.code == "ANALYSIS_PROGRESS_INVALID"
    assert "total_detected_counts_match_accumulated_events" in exc.value.feedback["failed_checks"]

    # 3. Empty dict with policy enabled -> rejected
    val_empty = {**base_val, "total_detected_count_per_category": {}}
    with pytest.raises(DomainError) as exc:
        accept_discovery_page(
            {"events": []},
            val_empty,
            [],
            [],
            {"call_id": "c1"},
            duration=10.0,
            fps=30,
            category_count_policy="count_before_list_v1",
        )
    assert exc.value.code == "ANALYSIS_PROGRESS_INVALID"
    assert "total_detected_counts_match_accumulated_events" in exc.value.feedback["failed_checks"]

    # 4. Incomplete categories (only Attack) -> rejected
    val_partial = {**base_val, "total_detected_count_per_category": {"Attack": 0}}
    with pytest.raises(DomainError) as exc:
        accept_discovery_page(
            {"events": []},
            val_partial,
            [],
            [],
            {"call_id": "c1"},
            duration=10.0,
            fps=30,
            category_count_policy="count_before_list_v1",
        )
    assert exc.value.code == "ANALYSIS_PROGRESS_INVALID"
    assert "total_detected_counts_match_accumulated_events" in exc.value.feedback["failed_checks"]

    # 5. Negative count -> rejected
    val_neg = {**base_val, "total_detected_count_per_category": {**all_categories, "Attack": -1}}
    with pytest.raises(DomainError) as exc:
        accept_discovery_page(
            {"events": []},
            val_neg,
            [],
            [],
            {"call_id": "c1"},
            duration=10.0,
            fps=30,
            category_count_policy="count_before_list_v1",
        )
    assert exc.value.code == "ANALYSIS_PROGRESS_INVALID"
    assert "total_detected_counts_match_accumulated_events" in exc.value.feedback["failed_checks"]

    # 6. Valid all-8 categories with matching counts -> passes
    data_valid = {"events": []}
    val_valid = {**base_val, "total_detected_count_per_category": dict(all_categories)}
    more = accept_discovery_page(
        data_valid,
        val_valid,
        [],
        [],
        {"call_id": "c1"},
        duration=10.0,
        fps=30,
        category_count_policy="count_before_list_v1",
    )
    assert more is False
    assert data_valid["discovery_complete"] is True
    assert data_valid["total_detected_count_per_category"] == all_categories

    # 7. Legacy without policy (None) -> missing counts still passes
    data_legacy = {"events": []}
    more_legacy = accept_discovery_page(
        data_legacy,
        base_val,
        [],
        [],
        {"call_id": "c1"},
        duration=10.0,
        fps=30,
        category_count_policy=None,
    )
    assert more_legacy is False
    assert data_legacy["discovery_complete"] is True

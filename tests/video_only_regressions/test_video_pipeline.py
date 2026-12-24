import json
import subprocess

import pytest

from mouse_harness import video_only as host
from mouse_harness.media_tools import inspect_video, resolve_media_tools
from mouse_harness.video_only_helium import (
    CompactionVerificationError,
    ContextBudgetController,
    ContextBudgetPolicy,
    HeliumFaultError,
    build_pure_video_prompt,
    build_pure_video_request,
    build_zero_candidate_recheck_prompt,
    make_helium_analyzer,
    parse_analyzer_response,
    parse_analyzer_response_with_diagnostics,
    verify_compaction,
)
from mouse_harness.video_only_state import (
    OutcomeUnknownError,
    VideoOnlyState,
    review_summary,
    sha256_file,
)


@pytest.fixture(scope="module")
def synthetic_video(tmp_path_factory):
    tools = resolve_media_tools(None, None)
    out = tmp_path_factory.mktemp("synth_vid") / "synthetic.mp4"
    cmd = [
        tools["ffmpeg"],
        "-nostdin",
        "-v",
        "error",
        "-f",
        "lavfi",
        "-i",
        "testsrc=duration=6:size=64x64:rate=10",
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-movflags",
        "+faststart",
        "-y",
        str(out),
    ]
    subprocess.run(cmd, check=True, timeout=60)
    return out, tools


@pytest.mark.parametrize("behavior", host.RULES)
def test_exact_core_boundaries_no_padding_rescue(behavior):
    media = {"frame_count": 100, "fps": 10, "fps_fraction": "10"}
    name, tenths, inclusive = host.RULES[behavior]
    minimum = tenths + int(not inclusive)
    assert host.validate((behavior, 5, 5 + minimum, 0, 100), media) == name
    with pytest.raises(ValueError, match="行为核心时长不足"):
        host.validate((behavior, 5, 5 + minimum - 1, 0, 100), media)


def test_ntsc_fraction_fps_boundary():
    media = {"frame_count": 300, "fps": 30000 / 1001, "fps_fraction": "30000/1001"}
    # Attack requires > 0.5s => 15 frames is 0.5005s > 0.5s!
    assert host.validate(("Attack", 0, 15, 0, 20), media) == "攻击"
    with pytest.raises(ValueError, match="行为核心时长不足"):
        host.validate(("Attack", 0, 14, 0, 20), media)


@pytest.mark.parametrize(
    "event",
    [
        ("Attack", 2, 10, 3, 12),
        ("Attack", 2, 10, 0, 9),
        ("Attack", 2, 10, -1, 10),
        ("Attack", 2, 10, 0, 21),
        ("Attack", 5, 5, 0, 20),
        ("Attack", 0.0, 10, 0, 20),
        ("Attack", True, 10, 0, 20),
        ("Unknown", 0, 10, 0, 20),
    ],
)
def test_invalid_events_and_crops(event):
    media = {"frame_count": 20, "fps": 10, "fps_fraction": "10"}
    with pytest.raises(ValueError):
        host.validate(event, media)


def test_preflight_recursion_guard(monkeypatch):
    monkeypatch.setenv(host.PREFLIGHT_ENV, "1")
    called = []
    monkeypatch.setattr(host.subprocess, "run", lambda *a, **k: called.append((a, k)))
    host.preflight()
    assert called == []

    monkeypatch.delenv(host.PREFLIGHT_ENV, raising=False)
    host.preflight()
    assert len(called) == 1
    args, kwargs = called[0]
    assert args[0][-3:] == ["-q", "tests/video_only_regressions"] or (
        "tests/video_only_regressions" in args[0]
    )
    assert kwargs["timeout"] == 120
    assert kwargs["env"][host.PREFLIGHT_ENV] == "1"


def test_end_to_end_export_and_shortfall_report(synthetic_video, tmp_path, monkeypatch):
    monkeypatch.setenv(host.PREFLIGHT_ENV, "1")
    video, tools = synthetic_video
    dest = tmp_path / "exported"
    state_db = tmp_path / "run" / "state.sqlite3"

    report = host.run_video_with_report(
        video,
        dest,
        lambda _v, _m, *, model: [("Grooming", 10, 18, 8, 22)],
        state_db=state_db,
    )
    assert report["model"] == "gemini-helium"
    assert report["event_count"] == 1
    assert report["exported_count"] == 1
    assert report["skipped_export_count"] == 0
    assert report["target_clips"] == 50
    assert report["target_50_met"] is False
    assert report["shortfall"] == 49
    assert report["resumed"] is False

    clip = dest / "理毛" / "理毛_0001.mp4"
    assert clip.is_file()
    actual = inspect_video(clip, tools["ffprobe"])
    assert actual["frame_count"] == 14
    assert actual["fps"] == pytest.approx(10.0)
    assert actual["width"] == 64
    assert actual["height"] == 64


def test_resume_skips_completed_analysis_and_export(synthetic_video, tmp_path, monkeypatch):
    monkeypatch.setenv(host.PREFLIGHT_ENV, "1")
    video, tools = synthetic_video
    dest = tmp_path / "exported"
    state_db = tmp_path / "run" / "state.sqlite3"

    analyze_calls = []
    encode_calls = []
    real_encode = host.encode_clip

    def analyzer(_v, _m, *, model):
        analyze_calls.append(model)
        return [
            ("Grooming", 0, 8, 0, 10),
            ("Attack", 20, 26, 18, 30),
        ]

    def flaky_encode(source, dst, left, right, media, ffmpeg):
        encode_calls.append((left, right))
        if len(encode_calls) == 2:
            raise RuntimeError("simulated crash during clip 2")
        return real_encode(source, dst, left, right, media, ffmpeg)

    monkeypatch.setattr(host, "encode_clip", flaky_encode)
    with pytest.raises(RuntimeError, match="simulated crash"):
        host.run_video_with_report(video, dest, analyzer, state_db=state_db)

    assert len(analyze_calls) == 1
    assert encode_calls == [(0, 10), (18, 30)]

    monkeypatch.setattr(host, "encode_clip", real_encode)
    re_encode_calls = []

    def tracking_encode(source, dst, left, right, media, ffmpeg):
        re_encode_calls.append((left, right))
        return real_encode(source, dst, left, right, media, ffmpeg)

    monkeypatch.setattr(host, "encode_clip", tracking_encode)
    report = host.run_video_with_report(
        video,
        dest,
        analyzer,
        state_db=state_db,
        resume=True,
    )
    assert report["resumed"] is True
    assert len(analyze_calls) == 1
    assert report["skipped_export_count"] == 1
    assert report["exported_count"] == 1
    assert re_encode_calls == [(18, 30)]
    assert (dest / "理毛" / "理毛_0001.mp4").is_file()
    clip2 = dest / "攻击" / "攻击_0002.mp4"
    assert clip2.is_file()
    assert inspect_video(clip2, tools["ffprobe"])["frame_count"] == 12


def test_resume_rejects_mismatched_source_and_config(synthetic_video, tmp_path, monkeypatch):
    monkeypatch.setenv(host.PREFLIGHT_ENV, "1")
    video, tools = synthetic_video
    state_db = tmp_path / "state.sqlite3"
    media = inspect_video(video, tools["ffprobe"])
    with VideoOnlyState(state_db) as store:
        store.initialize_or_verify(
            video_sha256="0" * 64,
            video_name=video.name,
            media=media,
            model_version="gemini-helium",
        )
    with pytest.raises(ValueError, match="video_sha256"):
        host.run_video_with_report(
            video,
            tmp_path / "out",
            lambda _v, _m, *, model: [],
            state_db=state_db,
            resume=True,
        )

    other_db = tmp_path / "state2.sqlite3"
    with VideoOnlyState(other_db) as store:
        store.initialize_or_verify(
            video_sha256=sha256_file(video),
            video_name=video.name,
            media=media,
            model_version="gemini-helium",
            target_clip_count=20,
        )
    with pytest.raises(ValueError, match="target_clip_count"):
        host.run_video_with_report(
            video,
            tmp_path / "out2",
            lambda _v, _m, *, model: [],
            state_db=other_db,
            resume=True,
        )


def test_outcome_unknown_pauses_without_auto_retry(synthetic_video, tmp_path, monkeypatch):
    monkeypatch.setenv(host.PREFLIGHT_ENV, "1")
    video, tools = synthetic_video
    media = inspect_video(video, tools["ffprobe"])
    state_db = tmp_path / "unknown.sqlite3"

    calls = 0

    def timeout_transport(_req):
        nonlocal calls
        calls += 1
        raise TimeoutError("network dropped after dispatch")

    with VideoOnlyState(state_db) as store:
        store.initialize_or_verify(
            video_sha256=sha256_file(video),
            video_name=video.name,
            media=media,
        )
        analyzer = make_helium_analyzer(transport=timeout_transport, state_store=store)
        with pytest.raises(HeliumFaultError) as exc_info:
            analyzer(video, media)
        assert exc_info.value.fault["outcome_unknown"] is True
        assert exc_info.value.fault["auto_retry_allowed"] is False
        assert calls == 1
        assert store.has_outcome_unknown() is True

        with pytest.raises(OutcomeUnknownError):
            analyzer(video, media)
        assert calls == 1

    with pytest.raises(OutcomeUnknownError):
        host.run_video_with_report(
            video,
            tmp_path / "out",
            lambda _v, _m, *, model: [],
            state_db=state_db,
            resume=True,
        )


def test_compaction_thresholds_fixed_budget_and_rollback(tmp_path):
    store = VideoOnlyState(tmp_path / "compact.sqlite3")
    try:
        policy = ContextBudgetPolicy(max_tokens=100, fixed_input_tokens=40)
        controller = ContextBudgetController(policy)
        assert controller.recommended_actions(9) == []
        assert controller.recommended_actions(10) == ["dedup"]
        assert controller.recommended_actions(25) == ["dedup", "offload"]
        assert controller.recommended_actions(40) == ["dedup", "offload", "summarize"]
        assert controller.recommended_actions(50) == [
            "dedup",
            "offload",
            "summarize",
            "checkpoint_and_rebuild",
        ]

        snapshot = {
            "events": [
                {
                    "event_id": "ev_0001",
                    "behavior": "Grooming",
                    "start": 0,
                    "end": 10,
                    "left": 0,
                    "right": 12,
                    "detail": {"notes": "verbose"},
                },
                {
                    "event_id": "ev_0001",
                    "behavior": "Grooming",
                    "start": 0,
                    "end": 10,
                    "left": 0,
                    "right": 12,
                    "detail": {"notes": "verbose"},
                },
            ],
            "covered_ranges": [[0, 20], [0, 20]],
            "pending_work": [{"range": [20, 40]}],
            "call_receipts": [
                {"call_id": "c1", "request_sha256": "abc", "status": "completed"},
            ],
            "detailed_records": [{"frame": i} for i in range(10)],
        }
        result = controller.compact(snapshot, state_store=store, working_tokens=55)
        assert result["offloaded"] is True
        assert result["rebuilt_session"] is True
        assert len(result["snapshot"]["events"]) == 1
        assert result["snapshot"]["covered_ranges"] == [[0, 20]]
        assert "detailed_records" not in result["snapshot"]
        assert "working_memory_summary" in result["snapshot"]
        assert store.latest_checkpoint()["compaction_stage"] == "checkpoint_and_rebuild"

        # Verify rollback when a compaction mutates/drops invariants.
        for bad_mutator in (
            lambda s: {**s, "events": []},
            lambda s: {**s, "covered_ranges": []},
            lambda s: {**s, "pending_work": []},
            lambda s: {**s, "call_receipts": []},
            lambda s: {
                **s,
                "events": [{**s["events"][0], "end": 9}],
            },
        ):
            with pytest.raises(CompactionVerificationError):
                controller.compact(
                    result["snapshot"],
                    state_store=store,
                    working_tokens=55,
                    transform_fn=bad_mutator,
                )
        assert controller.rollback_count == 5
        with pytest.raises(CompactionVerificationError):
            verify_compaction(
                result["snapshot"],
                {**result["snapshot"], "call_receipts": []},
            )
    finally:
        store.close()


def test_review_summary_pass_rate_and_zero_denominator():
    summary = review_summary(
        [
            {"behavior": "Grooming", "decision": "approved"},
            {"behavior": "Grooming", "decision": "通过"},
            {"behavior": "Grooming", "decision": "rejected"},
            {"behavior": "Grooming", "decision": "待定"},
            {"behavior": "Attack", "decision": "unresolved"},
        ]
    )
    assert summary["behaviors"]["Grooming"]["approved"] == 2
    assert summary["behaviors"]["Grooming"]["rejected"] == 1
    assert summary["behaviors"]["Grooming"]["unresolved"] == 1
    assert summary["behaviors"]["Grooming"]["pass_rate"] == pytest.approx(2 / 3)
    assert summary["behaviors"]["Attack"]["pass_rate"] == "无法计算"
    assert summary["behaviors"]["Huddling"]["pass_rate"] == "无法计算"
    assert summary["overall"]["pass_rate"] == pytest.approx(2 / 3)
    assert "无法计算" in summary["recall"]

    empty = review_summary([])
    assert empty["overall"]["pass_rate"] == "无法计算"


def test_pure_video_payload_and_schema_self_repair(synthetic_video):
    video, tools = synthetic_video
    media = inspect_video(video, tools["ffprobe"])
    req = build_pure_video_request({"uri": "gs://bucket/raw.mp4"})
    assert req["model"] == "gemini-helium"
    flat = json.dumps(req, ensure_ascii=False).lower()
    for banned in ("tracks", "tracks_json", "yolo", "track_id", "mouse_id", "bboxes", "keypoints"):
        assert f'"{banned}"' not in flat

    for bad_key in ("tracks", "metadata", "yolo_results", "track_id", "mouse_id"):
        with pytest.raises(ValueError, match="纯视频输入禁止包含字段"):
            build_pure_video_request({"uri": "gs://bucket/raw.mp4", bad_key: [1]})

    seen_prompts = []

    def repairing_transport(request):
        seen_prompts.append(request["prompt"])
        if len(seen_prompts) == 1:
            return {"events": [{"behavior": "Attack", "start": 0.5, "end": 8, "left": 0, "right": 10}]}
        return {
            "events": [{"behavior": "Attack", "start": 0, "end": 6, "left": 0, "right": 10}],
            "checked_ranges": [[0, 60]],
        }

    analyzer = make_helium_analyzer(transport=repairing_transport, max_repair_attempts=2)
    events = analyzer(video, media)
    assert events == [("Attack", 0, 6, 0, 10)]
    assert len(seen_prompts) == 2
    assert "必须是整数帧" in seen_prompts[1]
    assert analyzer.stats["repair_attempts"] == 1


@pytest.mark.parametrize("bad_model", ["gemini-4-neon", "gemini-4-argon", "gemini-3.8-flash"])
def test_non_helium_models_rejected(bad_model, tmp_path):
    with pytest.raises(ValueError, match="Unsupported video model"):
        build_pure_video_request({"uri": "gs://bucket/raw.mp4"}, model=bad_model)
    with pytest.raises(ValueError, match="Unsupported video model"):
        make_helium_analyzer(model=bad_model)
    with pytest.raises(ValueError, match="Unsupported video model"):
        host.run_video_with_report(
            "fixture.mp4",
            tmp_path / bad_model,
            lambda *_a, **_k: [],
            model=bad_model,
        )


def test_forbids_production_ledger_path():
    with pytest.raises(ValueError, match="data/harness.sqlite3"):
        VideoOnlyState("data/harness.sqlite3")


def test_partial_checked_ranges_leave_remainder_unchecked(synthetic_video, tmp_path, monkeypatch):
    monkeypatch.setenv(host.PREFLIGHT_ENV, "1")
    video, _tools = synthetic_video
    dest = tmp_path / "partial_export"
    state_db = tmp_path / "partial.sqlite3"

    def partial_transport(_req):
        return {
            "events": [{"behavior": "Grooming", "start": 5, "end": 13, "left": 2, "right": 16}],
            "checked_ranges": [[0, 30]],
        }

    with VideoOnlyState(state_db) as store:
        analyzer = make_helium_analyzer(transport=partial_transport, state_store=store)
        report = host.run_video_with_report(video, dest, analyzer, state_db=store)
        assert report["checked_ranges"] == [[0, 30]]
        assert report["unchecked_ranges"] == [[30, 60]]
        assert report["coverage_source"] == "analyzer_reported"
        assert report["coverage_complete"] is False
        assert store.get_checked_ranges() == [(0, 30)]
        assert store.get_unchecked_ranges() == [(30, 60)]

    resumed = host.run_video_with_report(
        video,
        dest,
        lambda *_a, **_k: pytest.fail("analyze must not re-run on resume"),
        state_db=state_db,
        resume=True,
    )
    assert resumed["resumed"] is True
    assert resumed["checked_ranges"] == [[0, 30]]
    assert resumed["unchecked_ranges"] == [[30, 60]]
    assert resumed["coverage_source"] == "analyzer_reported"
    assert resumed["coverage_complete"] is False

    # Legacy callback without last_checked_ranges marks coverage_source explicitly.
    legacy_db = tmp_path / "legacy.sqlite3"
    legacy_report = host.run_video_with_report(
        video,
        tmp_path / "legacy_export",
        lambda _v, _m, *, model: [("Attack", 0, 6, 0, 10)],
        state_db=legacy_db,
    )
    assert legacy_report["coverage_source"] == "legacy_callback_assumed_full"
    assert legacy_report["checked_ranges"] == [[0, 60]]
    assert legacy_report["unchecked_ranges"] == []
    assert legacy_report["coverage_complete"] is True


def test_compaction_dedup_idless_events_and_rejects_drop():
    controller = ContextBudgetController(ContextBudgetPolicy(max_tokens=100))
    ev = ("Grooming", 0, 10, 0, 12)
    snapshot = {
        "events": [ev, list(ev)],
        "covered_ranges": [[0, 10]],
        "pending_work": [],
        "call_receipts": [],
    }
    res = controller.compact(snapshot, working_tokens=55)
    assert res["actions"] == ["dedup"]
    assert len(res["snapshot"]["events"]) == 1

    # Dropping a distinct id-less event must still fail verification.
    distinct = {
        "events": [ev, ("Attack", 20, 26, 18, 30)],
        "covered_ranges": [[0, 30]],
        "pending_work": [],
        "call_receipts": [],
    }
    with pytest.raises(CompactionVerificationError, match="丢失匿名事件"):
        controller.compact(
            distinct,
            working_tokens=55,
            transform_fn=lambda s: {**s, "events": [ev]},
        )


def test_agentic_request_rejects_static_and_fps_override():
    req = build_pure_video_request({"uri": "gs://bucket/video_muted.mp4"})
    assert req["media_processing"] == "AGENTIC"
    assert "video_metadata" not in req
    assert "fps" not in req["video"]

    with pytest.raises(ValueError, match="AGENTIC"):
        build_pure_video_request({"uri": "gs://bucket/video_muted.mp4"}, media_processing="STATIC")
    with pytest.raises(ValueError, match="fps"):
        build_pure_video_request({"uri": "gs://bucket/video_muted.mp4"}, video_metadata={"fps": 8})
    with pytest.raises(ValueError, match="AGENTIC"):
        build_pure_video_request({"uri": "gs://bucket/video_muted.mp4", "media_processing": "STATIC"})
    with pytest.raises(ValueError, match="fps"):
        build_pure_video_request({"uri": "gs://bucket/video_muted.mp4", "video_metadata": {"fps": 8}})


def test_sdk_client_uses_agentic_part_without_fps():
    from google.genai import types

    captured = {}

    class FakeModels:
        def generate_content(self, *, model, contents, config):
            captured["model"] = model
            captured["contents"] = contents
            captured["config"] = config
            return {"events": [], "checked_ranges": [[0, 60]]}

    class FakeClient:
        models = FakeModels()

    analyzer = make_helium_analyzer(client=FakeClient(), video_uri="gs://bucket/video_muted.mp4")
    events = analyzer("unused.mp4", {"frame_count": 60, "fps": 10, "fps_fraction": "10"})
    assert events == []
    assert captured["model"] == "gemini-helium"
    video_part = captured["contents"][0]
    assert video_part.file_data.file_uri == "gs://bucket/video_muted.mp4"
    assert video_part.file_data.mime_type == "video/mp4"
    assert video_part.media_processing == types.MediaProcessing.AGENTIC
    assert video_part.video_metadata is None
    assert captured["config"].response_mime_type == "application/json"


def test_precise_pure_video_prompt_rules_and_hygiene():
    prompt = build_pure_video_prompt()
    for behavior in host.RULES:
        assert behavior in prompt
    assert "Attack (攻击) | 核心时长 > 0.5s" in prompt
    assert "Attack (攻击) | 核心时长 > 0.7s" not in prompt
    assert "不要求先有长距离高速追逐" in prompt
    assert "普通互嗅" in prompt
    assert "贴墙/墙角压制骑跨与啃咬" in prompt
    assert "镜面重影" in prompt
    assert "单列首尾串联" in prompt
    assert "底板-白墙交界线" in prompt
    assert "节律" in prompt
    assert "松散并行/斜穿流" in prompt
    assert "1–3.5 倍体长" in prompt
    assert "分批/逐只朝不同发散方向" in prompt
    assert "SocialAggregation 与 GroupDispersal" in prompt
    assert "三遍" in prompt
    assert "均匀逐帧" in prompt
    assert "额外专项动态浏览" in prompt
    assert "50" in prompt
    assert "checked_ranges" in prompt
    assert "Rearing (站立) | 核心时长 > 0.7s" in prompt
    assert "Grooming (理毛) | 核心时长 > 0.7s" in prompt
    assert "Chasing (追逐) | 核心时长 > 0.7s" in prompt
    assert "SocialAggregation (社会聚集) | 核心时长 >= 3.0s" in prompt
    assert "GroupSynchronousMovement (群体同步运动) | 核心时长 >= 3.0s" in prompt
    assert "Huddling (扎堆) | 核心时长 >= 5.0s" in prompt
    assert "GroupDispersal (群体分散) | 核心时长 >= 5.0s" in prompt

    lowered = prompt.lower()
    for forbidden in (
        "tracks.json",
        "metadata.json",
        "yolo",
        "track_id",
        "mouse_id",
        "四文件",
        "codex",
        "gpt",
        "read_tracks",
        "json 读取",
        "id 对应",
        "轨迹",
        "video project 22",
        "总数据集",
    ):
        assert forbidden not in lowered, f"forbidden term leaked into prompt: {forbidden}"
    assert "同行为裁剪不重叠" in prompt
    assert "prev_right <= cur_left" in prompt
    assert "首尾相接" in prompt


def test_same_behavior_overlap_rejected_and_self_repaired(synthetic_video, tmp_path, monkeypatch):
    monkeypatch.setenv(host.PREFLIGHT_ENV, "1")
    video, tools = synthetic_video
    media = inspect_video(video, tools["ffprobe"])

    # Overlapping same-behavior crops rejected.
    overlapping = [
        ("Grooming", 2, 10, 0, 20),
        ("Grooming", 18, 28, 15, 30),
    ]
    with pytest.raises(ValueError, match=r"同行为裁剪片段重叠: Grooming \[0, 20\) 与 \[15, 30\)"):
        host.validate_no_same_behavior_overlap(overlapping)

    # Touching endpoints and different-behavior overlaps are allowed.
    touching_and_cross = [
        ("Grooming", 2, 10, 0, 30),
        ("Grooming", 32, 42, 30, 60),
        ("Attack", 10, 20, 5, 25),
    ]
    host.validate_no_same_behavior_overlap(touching_and_cross)

    # run_video_with_report rejects overlapping same-behavior crops before exporting.
    out_dir = tmp_path / "overlap_out"
    with pytest.raises(ValueError, match="同行为裁剪片段重叠"):
        host.run_video_with_report(video, out_dir, lambda _v, _m, *, model: overlapping)
    assert not out_dir.exists()

    # parse_analyzer_response reports concrete conflicting indices and feeds self-repair.
    raw_bad = {
        "events": [
            {"behavior": "Grooming", "start": 2, "end": 10, "left": 0, "right": 20},
            {"behavior": "Unknown", "start": 0, "end": 5, "left": 0, "right": 5},
            {"behavior": "Grooming", "start": 18, "end": 28, "left": 15, "right": 30},
        ],
        "checked_ranges": [[0, 60]],
    }
    _parsed, _ranges, errors = parse_analyzer_response(raw_bad, media)
    assert any("events[0],events[2]: 同行为裁剪片段重叠: Grooming [0, 20) 与 [15, 30)" in e for e in errors)

    seen_prompts = []

    def repair_overlap(request):
        seen_prompts.append(request["prompt"])
        if len(seen_prompts) == 1:
            return {
                "events": [
                    {"behavior": "Grooming", "start": 2, "end": 10, "left": 0, "right": 20},
                    {"behavior": "Grooming", "start": 18, "end": 28, "left": 15, "right": 30},
                ],
                "checked_ranges": [[0, 60]],
            }
        return {
            "events": [
                {"behavior": "Grooming", "start": 2, "end": 10, "left": 0, "right": 15},
                {"behavior": "Grooming", "start": 18, "end": 28, "left": 15, "right": 30},
                {"behavior": "Attack", "start": 5, "end": 12, "left": 4, "right": 14},
            ],
            "checked_ranges": [[0, 60]],
        }

    analyzer = make_helium_analyzer(transport=repair_overlap, max_repair_attempts=2)
    repaired = analyzer(video, media)
    assert len(repaired) == 3
    assert len(seen_prompts) == 2
    assert "同行为裁剪片段重叠" in seen_prompts[1]
    assert analyzer.stats["repair_attempts"] == 1


def test_diagnostics_parsing_persistence_and_resume(synthetic_video, tmp_path, monkeypatch):
    monkeypatch.setenv(host.PREFLIGHT_ENV, "1")
    video, tools = synthetic_video
    media = inspect_video(video, tools["ffprobe"])
    dest = tmp_path / "diag_clips"
    state_db = tmp_path / "diag.sqlite3"

    # Backwards compatibility: list response still works with empty diagnostics.
    events_list, ranges_list, errs_list, diag_list = parse_analyzer_response_with_diagnostics(
        [{"behavior": "Attack", "start": 0, "end": 6, "left": 0, "right": 10}],
        media,
    )
    assert len(events_list) == 1
    assert ranges_list == []
    assert errs_list == []
    assert diag_list["coverage"] == []
    assert diag_list["excluded_clues"] == []
    assert diag_list["unresolved"] == []
    assert diag_list["warnings"] == []

    # Malformed diagnostic shapes yield warnings without dropping valid events.
    events_w, _ranges_w, errs_w, diag_w = parse_analyzer_response_with_diagnostics(
        {
            "events": [{"behavior": "Attack", "start": 0, "end": 6, "left": 0, "right": 10}],
            "checked_ranges": [[0, 60]],
            "coverage": [{"behavior": "Unknown", "status": "found", "candidate_count": 1}],
            "excluded_clues": [{"behavior": "Grooming", "start": 0, "end": 999, "reason": "oob"}],
            "unresolved": "not_a_list",
        },
        media,
    )
    assert len(events_w) == 1
    assert errs_w == []
    assert len(diag_w["warnings"]) == 3

    raw_seen = []

    def transport_with_diag(_req):
        return {
            "events": [{"behavior": "Grooming", "start": 5, "end": 13, "left": 2, "right": 16}],
            "checked_ranges": [[0, 60]],
            "coverage": [
                {
                    "behavior": "Grooming",
                    "status": "found",
                    "candidate_count": 1,
                    "notes": "clear self-grooming",
                },
                {
                    "behavior": "Attack",
                    "status": "no_event_observed",
                    "candidate_count": 0,
                    "notes": "checked full range",
                },
            ],
            "excluded_clues": [
                {"behavior": "Attack", "start": 20, "end": 23, "reason": "shorter than 0.5s"},
            ],
            "unresolved": [
                {"behavior": "Rearing", "start": 30, "end": 38, "reason": "occluded near wall"},
            ],
        }

    with VideoOnlyState(state_db) as store:
        analyzer = make_helium_analyzer(
            transport=transport_with_diag,
            state_store=store,
            on_raw_response=lambda meta: raw_seen.append(meta),
        )
        report = host.run_video_with_report(video, dest, analyzer, state_db=store)
        assert len(raw_seen) == 1
        assert raw_seen[0]["phase"] == "pass1"
        assert report["diagnostics"]["coverage"][0]["behavior"] == "Grooming"
        assert report["diagnostics"]["excluded_clues"][0]["reason"] == "shorter than 0.5s"
        assert report["diagnostics"]["unresolved"][0]["behavior"] == "Rearing"
        assert report["diagnostics"]["zero_candidate_recheck"]["triggered"] is False

        # Exported directory must still contain MP4 files only.
        exported_files = [p for p in dest.rglob("*") if p.is_file()]
        assert exported_files and all(p.suffix == ".mp4" for p in exported_files)

    resumed = host.run_video_with_report(
        video,
        dest,
        lambda *_a, **_k: pytest.fail("analyze must not re-run on resume"),
        state_db=state_db,
        resume=True,
    )
    assert resumed["resumed"] is True
    assert resumed["diagnostics"]["coverage"][0]["behavior"] == "Grooming"
    assert resumed["diagnostics"]["excluded_clues"][0]["behavior"] == "Attack"
    assert resumed["diagnostics"]["unresolved"][0]["behavior"] == "Rearing"


def test_multi_overlap_keeps_max_right_endpoint(synthetic_video):
    video, tools = synthetic_video
    media = inspect_video(video, tools["ffprobe"])
    raw = {
        "events": [
            {"behavior": "Grooming", "start": 2, "end": 10, "left": 0, "right": 50},
            {"behavior": "Grooming", "start": 10, "end": 18, "left": 10, "right": 20},
            {"behavior": "Grooming", "start": 25, "end": 35, "left": 25, "right": 35},
        ],
        "checked_ranges": [[0, 60]],
    }
    _events, _ranges, errors = parse_analyzer_response(raw, media)
    assert any("events[0],events[1]" in e for e in errors)
    assert any("events[0],events[2]" in e for e in errors)


def test_zero_candidate_recheck_happy_unexpected_and_outcome_unknown(synthetic_video, tmp_path, monkeypatch):
    monkeypatch.setenv(host.PREFLIGHT_ENV, "1")
    video, tools = synthetic_video
    media = inspect_video(video, tools["ffprobe"])

    # 1. Happy path: pass-1 finds Grooming; recheck finds Attack + leaves others zero; preserves pass-1.
    db_ok = tmp_path / "recheck_ok.sqlite3"
    seen_prompts = []

    def transport_ok(req):
        seen_prompts.append(req["prompt"])
        if len(seen_prompts) == 1:
            return {
                "events": [{"behavior": "Grooming", "start": 5, "end": 13, "left": 2, "right": 16}],
                "checked_ranges": [[0, 30]],
                "coverage": [
                    {"behavior": "Grooming", "status": "found", "candidate_count": 1, "notes": "p1"}
                ],
                "excluded_clues": [{"behavior": "Rearing", "start": 0, "end": 4, "reason": "short"}],
                "unresolved": [{"behavior": "Attack", "start": 40, "end": 48, "reason": "check"}],
            }
        if len(seen_prompts) == 2:
            # First recheck attempt returns an unexpected pass-1 category -> triggers bounded self-repair.
            assert "目标零候选类别" in req["prompt"]
            assert "Attack" in req["prompt"]
            return {
                "events": [
                    {"behavior": "Grooming", "start": 5, "end": 13, "left": 2, "right": 16},
                    {"behavior": "Attack", "start": 40, "end": 46, "left": 38, "right": 48},
                ],
                "checked_ranges": [[30, 60]],
            }
        assert "复查仅允许零候选类别" in req["prompt"]
        return {
            "events": [{"behavior": "Attack", "start": 40, "end": 46, "left": 38, "right": 48}],
            "checked_ranges": [[30, 60]],
            "coverage": [{"behavior": "Attack", "status": "found", "candidate_count": 1, "notes": "recheck"}],
            "excluded_clues": [{"behavior": "Chasing", "start": 10, "end": 14, "reason": "slow"}],
            "unresolved": [],
        }

    with VideoOnlyState(db_ok) as store:
        analyzer = make_helium_analyzer(
            transport=transport_ok,
            state_store=store,
            enable_zero_candidate_recheck=True,
            max_repair_attempts=2,
        )
        report = host.run_video_with_report(video, tmp_path / "recheck_clips", analyzer, state_db=store)
        assert len(seen_prompts) == 3
        assert report["event_count"] == 2
        assert {e["behavior"] for e in report["events"]} == {"Grooming", "Attack"}
        assert report["checked_ranges"] == [[0, 60]]
        assert report["coverage_complete"] is True
        recheck_info = report["diagnostics"]["zero_candidate_recheck"]
        assert recheck_info["triggered"] is True
        assert recheck_info["found_by_recheck"] == ["Attack"]
        assert "Grooming" not in recheck_info["missing_before"]
        assert "Attack" in recheck_info["missing_before"]
        assert "Attack" not in recheck_info["still_zero"]
        assert len(report["diagnostics"]["excluded_clues"]) == 2
        assert len(store.list_call_receipts()) == 3
        statuses = [r["status"] for r in store.list_call_receipts()]
        assert statuses == ["completed", "failed", "completed"]

    # 2. outcome_unknown during recheck pauses immediately without retry and preserves pass-1 receipt.
    db_unk = tmp_path / "recheck_unk.sqlite3"
    calls = 0

    def transport_recheck_timeout(_req):
        nonlocal calls
        calls += 1
        if calls == 1:
            return {
                "events": [{"behavior": "Grooming", "start": 5, "end": 13, "left": 2, "right": 16}],
                "checked_ranges": [[0, 60]],
            }
        raise TimeoutError("recheck dropped after dispatch")

    with VideoOnlyState(db_unk) as store:
        store.initialize_or_verify(
            video_sha256=sha256_file(video),
            video_name=video.name,
            media=media,
        )
        analyzer = make_helium_analyzer(
            transport=transport_recheck_timeout,
            state_store=store,
            enable_zero_candidate_recheck=True,
        )
        with pytest.raises(HeliumFaultError) as exc_info:
            analyzer(video, media)
        assert exc_info.value.fault["outcome_unknown"] is True
        assert calls == 2
        receipts = store.list_call_receipts()
        assert [r["status"] for r in receipts] == ["completed", "outcome_unknown"]

        with pytest.raises(OutcomeUnknownError):
            analyzer(video, media)
        assert calls == 2


def test_prompt_media_header_and_zero_candidate_prompt():
    media = {"width": 1920, "height": 1080, "fps_fraction": "30/1", "frame_count": 17864}
    p1 = build_pure_video_prompt(media=media)
    assert "width: 1920" in p1
    assert "frame_count: 17864" in p1
    assert "ffprobe 画面头信息" in p1
    assert "excluded_clues" in p1
    assert "unresolved" in p1

    pr = build_zero_candidate_recheck_prompt(
        ["Attack", "GroupDispersal"],
        media=media,
        pass1_summary={"checked_ranges": [[0, 17864]], "unresolved": [{"behavior": "Attack"}]},
    )
    assert "目标零候选类别：Attack, GroupDispersal" in pr
    assert "Attack (攻击) | 核心时长 > 0.5s" in pr
    assert "GroupDispersal (群体分散) | 核心时长 >= 5.0s" in pr
    assert "Rearing (站立)" not in pr
    assert "同行为裁剪区间 [left, right) 严禁重叠" in pr
    assert "常见保守漏检纠偏" in pr
    assert "video project 22" not in pr.lower()
    assert "总数据集" not in pr


def test_run_video_only_helium_script_status_smoke(tmp_path, capsys):
    import importlib.util
    from pathlib import Path

    script_path = Path(__file__).resolve().parents[2] / "scripts" / "run_video_only_helium.py"
    spec = importlib.util.spec_from_file_location("run_video_only_helium", script_path)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)

    run_dir = tmp_path / "script_run"
    run_dir.mkdir()
    with VideoOnlyState(run_dir / "state.sqlite3") as store:
        store.save_diagnostics(
            {
                "coverage": [{"behavior": "Attack", "status": "no_event_observed", "candidate_count": 0}],
                "excluded_clues": [{"behavior": "Attack", "start": 0, "end": 5, "reason": "short"}],
                "unresolved": [],
                "warnings": [],
                "zero_candidate_recheck": {"enabled": True, "triggered": True},
            }
        )
    assert mod.cmd_status(run_dir) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["state_db"]["diagnostics"]["coverage_count"] == 1
    assert out["state_db"]["diagnostics"]["excluded_clues_count"] == 1
    assert out["state_db"]["diagnostics"]["zero_candidate_recheck"]["triggered"] is True


def test_sdk_client_passes_max_output_tokens():
    from google.genai import types

    captured = {}

    class FakeModels:
        def generate_content(self, *, model, contents, config):
            captured["config"] = config
            return {"events": [], "checked_ranges": [[0, 60]]}

    class FakeClient:
        models = FakeModels()

    analyzer = make_helium_analyzer(
        client=FakeClient(),
        video_uri="gs://bucket/video_muted.mp4",
        max_output_tokens=32768,
    )
    analyzer("unused.mp4", {"frame_count": 60, "fps": 10, "fps_fraction": "10"})
    assert captured["config"].max_output_tokens == 32768
    assert captured["config"].response_mime_type == "application/json"
    assert isinstance(captured["config"], types.GenerateContentConfig)

"""Offline regression tests for the formal workflow gate (grounded_participants_v1)."""

import json
import pytest
from test_langgraph_workflow import (
    offline as offline,
    no_network as no_network,
    publish,
    prepare,
    confirm,
    latest,
)
from mouse_harness import analysis_worker, graph_runtime
from mouse_harness.delivery import run_archive_manifest, finalize_run_archive
from mouse_harness.domain import DomainError
from mouse_harness.graph_definition import defaults
from mouse_harness.offline_fixture import OfflineProvider
from mouse_harness.store import connect
from mouse_harness.video_context import draft

ALL = "找站立、理毛、攻击、追逐、扎堆、社会聚集、群体同步运动、群体分散，整个视频"


def grounded_config():
    cfg = draft(defaults())
    cfg["clip_overlap_policy"] = "same_behavior_shared_id_v1"
    cfg["participant_grounding_policy"] = "grounded_participants_v1"
    cfg["target_event_count"] = 50
    cfg["json_access"] = "gemini_tools_v1"
    return cfg


def test_missing_id_gets_feedback_and_queries_tool_then_exports_qualified(client, offline, monkeypatch):
    from test_shared_video_delivery import request_context

    class ToolFeedbackProvider(OfflineProvider):
        feedback_seen = False
        tool_called = False

        def generate(self, payload):
            for c in payload["contents"]:
                for p in c.get("parts", []):
                    if "validation_feedback" in p.get("text", ""):
                        ToolFeedbackProvider.feedback_seen = True
            replies = [
                p["functionResponse"]
                for c in payload["contents"]
                for p in c.get("parts", [])
                if "functionResponse" in p
            ]
            if ToolFeedbackProvider.feedback_seen and not replies and not ToolFeedbackProvider.tool_called:
                ToolFeedbackProvider.tool_called = True
                return {
                    "candidates": [
                        {
                            "finishReason": "STOP",
                            "content": {
                                "role": "model",
                                "parts": [
                                    {
                                        "functionCall": {
                                            "name": "read_tracks_at_times",
                                            "id": "grounding-call-1",
                                            "args": {"times_seconds": [0.5, 1.0]},
                                        },
                                        "thoughtSignature": "offline-sig",
                                    }
                                ],
                            },
                        }
                    ],
                    "offline_fixture": True,
                }
            body = super().generate(payload)
            ctx = request_context(payload)
            if ctx and ctx.get("current_stage") == "behavior_detect":
                part = body["candidates"][0]["content"]["parts"][0]
                val = json.loads(part["text"])
                for c in val.get("candidates", []):
                    c["visual_track_ids"] = []
                    c["participants_complete"] = False
                part["text"] = json.dumps(val)
            elif ctx and ctx.get("current_stage") == "event_refine":
                part = body["candidates"][0]["content"]["parts"][0]
                val = json.loads(part["text"])
                if replies:
                    tool_ids = []
                    for rep in replies:
                        r_obj = rep.get("response", rep)
                        if isinstance(r_obj, str):
                            try:
                                r_obj = json.loads(r_obj)
                            except Exception:
                                r_obj = {}
                        for f in r_obj.get("frames", []):
                            for d in f.get("detections", []):
                                tid = d.get("track_id") or d.get("visual_track_id")
                                if tid is not None and int(tid) not in tool_ids:
                                    tool_ids.append(int(tid))
                    for r in val.get("refinements", []):
                        if r.get("event"):
                            b_id = r["event"]["behavior_id"]
                            if b_id in {"Attack", "Chasing"}:
                                req = 2
                            elif b_id in {"Grooming", "Rearing", "Static", "Locomotion", "Isolation"}:
                                req = 1
                            else:
                                req = 3
                            assigned = tool_ids[:req]
                            r["event"]["visual_track_ids"] = assigned
                            r["event"]["participants_complete"] = True
                            if ctx.get("export_profile"):
                                from mouse_harness.dataset_outputs import ROLES

                                names = ROLES.get(b_id, ())
                                if names:
                                    r["participant_roles"] = [
                                        {"role_name": name, "track_ids": [tid]}
                                        for name, tid in zip(names, assigned, strict=False)
                                    ]
                                else:
                                    r["participant_roles"] = []
                    part["text"] = json.dumps(val)
                elif not ToolFeedbackProvider.feedback_seen:
                    for r in val.get("refinements", []):
                        if r.get("event"):
                            r["event"]["visual_track_ids"] = []
                            r["event"]["participants_complete"] = False
                    part["text"] = json.dumps(val)
            return body

    monkeypatch.setattr(graph_runtime, "OfflineProvider", ToolFeedbackProvider)
    cfg = grounded_config()
    publish(client, cfg)
    run = prepare(client, offline, text=ALL)
    confirm(client, offline, run)
    assert analysis_worker.process_one()
    row = latest(client, offline)
    assert row["state"] == "awaiting_confirmation"
    assert ToolFeedbackProvider.feedback_seen is True
    assert ToolFeedbackProvider.tool_called is True
    manifest_res = run_archive_manifest(run["id"], version="draft")
    manifest = manifest_res["manifest"]
    assert manifest["archive_status"] == "complete"
    assert manifest["pending_count"] == 0
    assert manifest["sample_count"] == 8
    assert manifest["qualified_count"] == 8
    for sample in manifest["samples"]:
        assert "behavior" in sample
        assert "mouse_ids" in sample["crop"]
        b = sample["behavior"]
        if b in {"Attack", "Chasing"}:
            assert len(sample["crop"]["mouse_ids"]) == 2
        elif b in {"Grooming", "Rearing"}:
            assert len(sample["crop"]["mouse_ids"]) == 1
        else:
            assert len(sample["crop"]["mouse_ids"]) >= 3
    archive_res = finalize_run_archive(
        run["id"], expected_manifest_sha256=manifest_res["manifest_sha256"], version="draft"
    )
    assert archive_res["id"]
    from mouse_harness.delivery import ready_run_archive

    assert ready_run_archive(run["id"], version="draft") is not None


def test_unresolved_candidate_persists_as_pending_and_archive_is_partial(client, offline, monkeypatch):
    from test_shared_video_delivery import request_context

    class UnresolvedProvider(OfflineProvider):
        tool_called = False

        def generate(self, payload):
            ctx = request_context(payload)
            replies = [
                p["functionResponse"]
                for c in payload["contents"]
                for p in c.get("parts", [])
                if "functionResponse" in p
            ]
            if (
                ctx
                and ctx.get("current_stage") == "event_refine"
                and not replies
                and not UnresolvedProvider.tool_called
            ):
                UnresolvedProvider.tool_called = True
                return {
                    "candidates": [
                        {
                            "finishReason": "STOP",
                            "content": {
                                "role": "model",
                                "parts": [
                                    {
                                        "functionCall": {
                                            "name": "read_tracks_at_times",
                                            "id": "grounding-call-unresolved-1",
                                            "args": {"times_seconds": [0.5, 1.0]},
                                        },
                                        "thoughtSignature": "offline-sig",
                                    }
                                ],
                            },
                        }
                    ],
                    "offline_fixture": True,
                }
            body = super().generate(payload)
            if ctx and ctx.get("current_stage") == "event_refine":
                part = body["candidates"][0]["content"]["parts"][0]
                val = json.loads(part["text"])
                refs = val.get("refinements", [])
                tool_ids = []
                for rep in replies:
                    r_obj = rep.get("response", rep)
                    if isinstance(r_obj, str):
                        try:
                            r_obj = json.loads(r_obj)
                        except Exception:
                            r_obj = {}
                    for f in r_obj.get("frames", []):
                        for d in f.get("detections", []):
                            tid = d.get("track_id") or d.get("visual_track_id")
                            if tid is not None and int(tid) not in tool_ids:
                                tool_ids.append(int(tid))
                if not tool_ids:
                    tool_ids = [1, 2, 3]
                for idx, r in enumerate(refs):
                    if idx == 1:
                        r["decision"] = "unresolved"
                        r["event"] = None
                        r["notes"] = "遮挡严重，无法确认参与小鼠ID"
                    elif r.get("event"):
                        b_id = r["event"]["behavior_id"]
                        if b_id in {"Attack", "Chasing"}:
                            req = 2
                        elif b_id in {"Grooming", "Rearing", "Static", "Locomotion", "Isolation"}:
                            req = 1
                        else:
                            req = 3
                        assigned = tool_ids[:req]
                        r["event"]["visual_track_ids"] = assigned
                        r["event"]["participants_complete"] = True
                        if ctx.get("export_profile"):
                            from mouse_harness.dataset_outputs import ROLES

                            names = ROLES.get(b_id, ())
                            if names:
                                r["participant_roles"] = [
                                    {"role_name": name, "track_ids": [tid]}
                                    for name, tid in zip(names, assigned, strict=False)
                                ]
                            else:
                                r["participant_roles"] = []
                part["text"] = json.dumps(val)
            return body

    monkeypatch.setattr(graph_runtime, "OfflineProvider", UnresolvedProvider)
    cfg = grounded_config()
    publish(client, cfg)
    run = prepare(client, offline, text=ALL)
    confirm(client, offline, run)
    assert analysis_worker.process_one()
    row = latest(client, offline)
    with connect() as db:
        rec = json.loads(
            db.execute("SELECT record FROM analysis_runs WHERE id=?", (run["id"],)).fetchone()["record"]
        )
    assert rec.get("pending_count", 0) == 1
    assert rec.get("qualified_count", 0) == 7
    assert row.get("result_status") == "partial_with_pending"

    # Test manifest and archive gates
    manifest_res = run_archive_manifest(run["id"], version="draft")
    manifest = manifest_res["manifest"]
    assert manifest["archive_status"] == "partial"
    assert manifest["pending_count"] == 1
    assert manifest["qualified_count"] == 7
    assert manifest["sample_count"] == 7
    assert manifest["pending_candidates"][0]["reason"] == "遮挡严重，无法确认参与小鼠ID"
    assert manifest["quantity_target_status"] == "target_not_met"


def test_empty_qualified_samples_cannot_finalize_archive(client, offline, monkeypatch):
    from test_shared_video_delivery import request_context

    class AllUnresolvedProvider(OfflineProvider):
        def generate(self, payload):
            body = super().generate(payload)
            ctx = request_context(payload)
            if ctx and ctx.get("current_stage") == "event_refine":
                part = body["candidates"][0]["content"]["parts"][0]
                val = json.loads(part["text"])
                for r in val.get("refinements", []):
                    r["decision"] = "unresolved"
                    r["event"] = None
                    r["notes"] = "全段未决"
                part["text"] = json.dumps(val)
            return body

    monkeypatch.setattr(graph_runtime, "OfflineProvider", AllUnresolvedProvider)
    cfg = grounded_config()
    publish(client, cfg)
    run = prepare(client, offline, text=ALL)
    confirm(client, offline, run)
    analysis_worker.process_one()
    row = latest(client, offline)
    assert row.get("result_status") == "partial_with_pending"
    with connect() as db:
        rec = json.loads(
            db.execute("SELECT record FROM analysis_runs WHERE id=?", (run["id"],)).fetchone()["record"]
        )
    assert rec.get("pending_count", 0) == 8
    assert rec.get("qualified_count", 0) == 0
    from mouse_harness.delivery import ready_run_archive

    assert ready_run_archive(run["id"], version="draft") is None
    manifest_res = run_archive_manifest(run["id"], version="draft")
    manifest = manifest_res["manifest"]
    assert manifest["archive_status"] == "partial"
    assert manifest["pending_count"] == 8
    assert manifest["sample_count"] == 0
    with pytest.raises(DomainError, match="没有合格的已核验行为样本"):
        finalize_run_archive(
            run["id"], expected_manifest_sha256=manifest_res["manifest_sha256"], version="draft"
        )

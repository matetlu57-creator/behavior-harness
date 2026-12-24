"""Whole-video context, safe summary boundaries and Gemini-directed server delivery."""

import copy
import json
from pathlib import Path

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
from mouse_harness.delivery import ready_run_archive
from mouse_harness.domain import DomainError
from mouse_harness.graph_definition import defaults, validate
from mouse_harness.harness_tools import invoke
from mouse_harness.offline_fixture import OfflineProvider
from mouse_harness.store import connect
from mouse_harness.video_context import draft
from mouse_harness.workflow_prompts import digest

ALL = "找站立、理毛、攻击、追逐、扎堆、社会聚集、群体同步运动、群体分散，整个视频"


def request_context(payload):
    for content in reversed(payload["contents"]):
        for part in reversed(content["parts"]):
            if "text" in part:
                try:
                    context = json.loads(part["text"]).get("application_context")
                except ValueError:
                    continue
                if context:
                    return context
    raise AssertionError("Missing stage context")


def run_fixture(client, offline, monkeypatch, provider=OfflineProvider):
    monkeypatch.setattr(graph_runtime, "OfflineProvider", provider)
    config = draft(defaults())
    config["clip_overlap_policy"] = "same_behavior_shared_id_v1"
    config["video_context_prompts"]["video_understand"] += "\nUSER_CONTEXT_PROMPT"
    publish(client, config)
    run = prepare(client, offline, text=ALL)
    confirm(client, offline, run)
    assert analysis_worker.process_one()
    return run, latest(client, offline)


def calls_for(run_id):
    with connect() as db:
        return [
            {**json.loads(r["record"]), "_call_id": r["id"]}
            for r in db.execute("SELECT id,record FROM graph_calls WHERE run_id=? ORDER BY rowid", (run_id,))
        ]


def test_shared_native_understanding_all_eight_refinement_model_tools_and_archive(
    client, offline, monkeypatch
):
    run, result = run_fixture(client, offline, monkeypatch)
    assert result["state"] == "awaiting_confirmation", result
    calls = calls_for(run["id"])
    stages = [r["stage"] for r in calls]
    assert stages[:3] == ["video_understand", "behavior_detect", "event_refine"]
    assert stages.count("export_files") == 2 and stages.count("deliver_archive") == 3
    assert len(calls) == 8 and result["actual_cloud_calls"] == 0
    assert len({r["rendered_system_sha256"] for r in calls}) == 1
    assert all("【冻结输出目录契约】" in r["payload"]["systemInstruction"]["parts"][0]["text"] for r in calls)
    assert all(r["context"]["output_layout"] == "behavior_clip_folders_v1" for r in calls)
    assert "USER_CONTEXT_PROMPT" in calls[-1]["payload"]["systemInstruction"]["parts"][0]["text"]
    anchor = result["initial_video_context"]
    first_history = calls[1]["payload"]["contents"]
    assert any(p.get("nativeVideoContext") for c in first_history for p in c["parts"])
    for record in calls[1:]:
        ctx = record["context"]
        assert ctx["initial_context_sha256"] == anchor["sha256"]
        assert ctx["initial_video_context"]["source"]["call_id"] == calls[0]["_call_id"]
        assert len(ctx["target_behaviors"]) == 8
        uris = [
            p["fileData"]["fileUri"]
            for c in record["payload"]["contents"]
            for p in c["parts"]
            if "fileData" in p
        ]
        assert len(uris) == 1
    ready = ready_run_archive(run["id"])
    assert ready["sample_count"] == 8 and ready["requires_review"] is True
    assert result["delivery_archive"]["archive_sha256"] == ready["archive_sha256"]
    with connect() as db:
        tools = [
            dict(r) for r in db.execute("SELECT name,state FROM harness_tools WHERE run_id=?", (run["id"],))
        ]
    assert {t["name"] for t in tools} == {
        "stage_behavior_exports",
        "audit_run_exports",
        "finalize_run_archive",
    }
    assert all(t["state"] == "completed" for t in tools)
    assert client.get("/api/v1" + ready["download_url"], headers={"Range": "bytes=0-99"}).status_code == 206


def test_model_compression_keeps_initial_source_full_history_and_all_candidates(client, offline, monkeypatch):
    class BulkyNative(OfflineProvider):
        def generate(self, payload):
            ctx = request_context(payload)
            body = super().generate(payload)
            if ctx["current_stage"] in {"video_understand", "behavior_detect", "event_refine"}:
                body["candidates"][0]["content"]["parts"].append(
                    {"nativeVideoContext": {"opaque": "X" * 900000}}
                )
            return body

    run, result = run_fixture(client, offline, monkeypatch, BulkyNative)
    assert result["state"] == "awaiting_confirmation", result
    assert result["context_compressions"] >= 3
    calls = calls_for(run["id"])
    summaries = [c for c in calls if c["stage"] == "context_compress"]
    assert len(summaries) == result["context_compressions"]
    assert any(c["context"]["context_checkpoint"]["candidate_count"] == 8 for c in summaries)
    assert any(c["context"]["context_checkpoint"]["refine_offset"] == 8 for c in summaries)
    summary = result["context_summary"]
    stored = json.loads(Path(summary["native_history_archive"]["path"]).read_text(encoding="utf-8"))
    assert digest(stored) == summary["native_history_archive"]["sha256"]
    assert "X" * 900000 in json.dumps(stored)
    assert ready_run_archive(run["id"])["sample_count"] == 8
    for index, record in enumerate(calls[:-1]):
        if record["stage"] == "context_compress":
            next_call = calls[index + 1]
            assert next_call["context"]["derived_context"]["kind"] == "model_derived_summary_not_native_state"
            assert "X" * 900000 not in json.dumps(next_call["payload"])
            assert next_call["payload"]["contents"][0]["parts"][0].get("fileData")


def test_compression_after_tool_result_preserves_call_id_signed_parts_and_closed_response(
    client, offline, monkeypatch
):
    class ToolBeforeSummary(OfflineProvider):
        asked = False

        def generate(self, payload):
            if request_context(payload)["current_stage"] == "behavior_detect" and not self.asked:
                self.asked = True
                return {
                    "candidates": [
                        {
                            "finishReason": "STOP",
                            "content": {
                                "role": "model",
                                "parts": [
                                    {
                                        "functionCall": {
                                            "name": "read_source_metadata",
                                            "id": "closed-tool-1",
                                            "args": {"filename": "metadata.json"},
                                        },
                                        "thoughtSignature": "exact-tool-signature",
                                    },
                                    {"nativeVideoContext": {"opaque": "Y" * 900000}},
                                ],
                            },
                        }
                    ],
                    "offline_fixture": True,
                }
            return super().generate(payload)

    run, result = run_fixture(client, offline, monkeypatch, ToolBeforeSummary)
    assert result["state"] == "awaiting_confirmation", result
    summary = next(c for c in calls_for(run["id"]) if c["stage"] == "context_compress")
    parts = [p for c in summary["payload"]["contents"] for p in c["parts"]]
    call = next(p for p in parts if "functionCall" in p)
    reply = next(p["functionResponse"] for p in parts if "functionResponse" in p)
    assert call["thoughtSignature"] == "exact-tool-signature"
    assert call["functionCall"]["id"] == reply["id"] == "closed-tool-1"
    assert reply["name"] == "read_source_metadata" and "data" in reply["response"]
    assert ready_run_archive(run["id"])["sample_count"] == 8


def test_page_boundary_compression_does_not_restart_cursor_or_lose_first_page_candidates(
    client, offline, monkeypatch
):
    class TwoPages(OfflineProvider):
        def generate(self, payload):
            ctx = request_context(payload)
            body = super().generate(payload)
            if ctx["current_stage"] not in {"behavior_detect", "event_refine"}:
                return body
            part = body["candidates"][0]["content"]["parts"][0]
            value = json.loads(part["text"])
            if ctx["current_stage"] == "behavior_detect":
                start = ctx["discovery_progress"]["next_start_seconds"]
                end = start + 2.0
                value["analysis_progress"].update(start_seconds=start, end_seconds=end, has_more=end < 4)
                for event in value["candidates"]:
                    event.update(
                        start_seconds=start + 0.25,
                        end_seconds=end - 0.25,
                        onset_uncertainty=[start + 0.25] * 2,
                        offset_uncertainty=[end - 0.25] * 2,
                    )
                if start == 0:
                    body["candidates"][0]["content"]["parts"].append(
                        {"nativeVideoContext": {"opaque": "Z" * 900000}}
                    )
            else:
                for item in value["refinements"]:
                    item.update(
                        crop_start_seconds=item["event"]["start_seconds"],
                        crop_end_seconds=item["event"]["end_seconds"],
                    )
            part["text"] = json.dumps(value)
            return body

    run, result = run_fixture(client, offline, monkeypatch, TwoPages)
    assert result["state"] == "awaiting_confirmation", result
    detection = [c for c in calls_for(run["id"]) if c["stage"] == "behavior_detect"]
    assert [request_context(c["payload"])["discovery_progress"]["next_start_seconds"] for c in detection] == [
        0,
        2.0,
    ]
    assert detection[1]["context"]["context_checkpoint"]["candidate_count"] == 8
    assert (
        result["analysis_progress"]["candidate_count"] == result["analysis_progress"]["refined_count"] == 16
    )
    assert result["analysis_progress"]["reviewed_until_seconds"] == 4
    assert ready_run_archive(run["id"])["sample_count"] == 16


def test_incorrect_initial_context_anchor_stops_before_any_export(client, offline, monkeypatch):
    class WrongSource(OfflineProvider):
        def generate(self, payload):
            body = super().generate(payload)
            if request_context(payload)["current_stage"] == "behavior_detect":
                part = body["candidates"][0]["content"]["parts"][0]
                value = json.loads(part["text"])
                value["initial_context_sha256"] = "0" * 64
                part["text"] = json.dumps(value)
            return body

    run, result = run_fixture(client, offline, monkeypatch, WrongSource)
    assert result["state"] == "failed" and result["error_type"] == "VIDEO_CONTEXT_STALE"
    assert ready_run_archive(run["id"]) is None
    with connect() as db:
        assert (
            db.execute("SELECT count(*) FROM conversation_artifacts WHERE run_id=?", (run["id"],)).fetchone()[
                0
            ]
            == 0
        )


@pytest.mark.parametrize("change", ["bypass_understanding", "bypass_archive", "missing_summary_prompt"])
def test_new_graph_does_not_allow_context_or_delivery_gate_bypass(change):
    config = draft(defaults())
    if change == "missing_summary_prompt":
        del config["video_context_prompts"]["context_compress"]
    else:
        remove = "video_understand" if change == "bypass_understanding" else "deliver_archive"
        successor = next(e["target"] for e in config["edges"] if e["source"] == remove)
        config["nodes"] = [n for n in config["nodes"] if n["id"] != remove]
        config["edges"] = [
            {**e, "target": successor} if e["target"] == remove else e
            for e in config["edges"]
            if e["source"] != remove
        ]
    with pytest.raises(DomainError):
        validate(config)


def test_invalid_tool_arguments_are_recoverable_and_ready_archive_remains_downloadable(
    client, offline, monkeypatch
):
    run, result = run_fixture(client, offline, monkeypatch)
    with connect() as db:
        snapshot = json.loads(
            db.execute("SELECT snapshot FROM analysis_runs WHERE id=?", (run["id"],)).fetchone()[0]
        )
    snapshot["run_id"] = run["id"]
    response, pending = invoke(
        "finalize_run_archive",
        {"version": "draft", "expected_manifest_sha256": "bad"},
        snapshot=snapshot,
        chunk={"index": 0},
        tracks=[],
        attempt_id="bad-local-tool",
        evidence_round=0,
        stage="deliver_archive",
    )
    assert response["error"] == "TOOL_ARGUMENT_INVALID" and pending is None
    ready = ready_run_archive(run["id"])
    assert client.get("/api/v1" + ready["download_url"]).status_code == 200


def test_draft_is_idempotent_and_preserves_user_behavior_text():
    original = draft(defaults())
    original["model_prompting"]["profiles"]["gemini-3.8-flash"]["behaviors"]["Grooming"]["definition"] += (
        " 用户自定义理毛正文"
    )
    before = copy.deepcopy(original)
    assert draft(original) == original and original == before


@pytest.mark.parametrize("unknown_after_archive", [False, True])
def test_new_graph_paid_call_ledger_and_unknown_do_not_destroy_ready_files(
    client, offline, tmp_path, monkeypatch, unknown_after_archive
):
    from test_real_behavior_graph import prepared, PaidFake
    from mouse_harness.behavior_test import run_authorized, token_receipt
    from mouse_harness.gcs_transport import TransportError

    class SharedPaid(PaidFake):
        count_generated = 0

        def generate(self, payload):
            self.count_generated += 1
            with connect() as db:
                paid = db.execute(
                    "SELECT state,record,reserved_usd,cost_usd FROM harness_calls ORDER BY rowid DESC LIMIT 1"
                ).fetchone()
            assert (
                paid["state"] == "generation_dispatched"
                and paid["reserved_usd"] > 0
                and paid["cost_usd"] is None
            )
            if unknown_after_archive and self.count_generated == 8:
                assert ready_run_archive(run["run_id"]) is not None
                raise TransportError("incomplete_model_stream_no_retry")
            body = OfflineProvider.generate(self, payload)
            body["usageMetadata"] = {
                "promptTokenCount": 1000,
                "candidatesTokenCount": 100,
                "totalTokenCount": 1100,
            }
            return body

    run = prepared(client, offline, tmp_path, monkeypatch, shared=True)
    run_authorized(**run, provider_factory=SharedPaid)
    with connect() as db:
        state = db.execute("SELECT state FROM analysis_runs WHERE id=?", (run["run_id"],)).fetchone()[0]
    assert state == ("outcome_unknown" if unknown_after_archive else "awaiting_confirmation")
    usage = token_receipt(run["run_id"])
    assert len(usage["calls"]) == 8 and usage["generation_limit"] is None
    assert (
        usage["outstanding_reserved_usd"] > 0
        if unknown_after_archive
        else usage["outstanding_reserved_usd"] == 0
    )
    assert len([c for c in usage["calls"] if c["estimated_cost_usd"] is not None]) == (
        7 if unknown_after_archive else 8
    )
    ready = ready_run_archive(run["run_id"])
    assert ready["sample_count"] == 8
    assert client.get("/api/v1" + ready["download_url"], headers={"Range": "bytes=0-99"}).status_code == 206

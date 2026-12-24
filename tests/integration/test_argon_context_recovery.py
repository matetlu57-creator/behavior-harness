"""Closed unsigned Argon tool turns resume as explicit facts, never forged signatures."""

import copy
import json
from pathlib import Path

import pytest

from test_langgraph_workflow import offline as offline, no_network as no_network
from test_real_behavior_graph import PaidFake, prepared
from test_completion_driven import context_of
from mouse_harness import behavior_test
from mouse_harness.candidate_provider import collect_stream
from mouse_harness.delivery import ready_run_archive, run_archive_manifest
from mouse_harness.gcs_transport import TransportError
from mouse_harness.offline_fixture import OfflineProvider
from mouse_harness.store import connect


class UnsignedTools(PaidFake):
    contexts = []

    def generate(self, payload):
        ctx = context_of(payload)
        type(self).contexts.append(copy.deepcopy(ctx))
        if any("functionCall" in p for c in payload["contents"] for p in c["parts"]):
            raise TransportError("http_error_no_retry", 400)
        if any(set(p) == {"thoughtSignature"} for c in payload["contents"] for p in c["parts"]):
            raise TransportError("http_error_no_retry", 400)
        recovery = ctx.get("provider_context_recovery")
        if ctx["current_stage"] == "video_understand" and not recovery:
            contents = [
                {
                    "role": "model",
                    "parts": [
                        {"thoughtSignature": "opaque-before-one"},
                        {"thoughtSignature": "opaque-before-two"},
                        {
                            "functionCall": {
                                "id": "fixture_metadata",
                                "name": "read_source_metadata",
                                "args": {"filename": "metadata.json"},
                            }
                        },
                    ],
                },
                {"role": "model", "parts": [{"thoughtSignature": "opaque-after-one"}]},
                {"role": "model", "parts": [{"thoughtSignature": "opaque-after-two"}]},
            ]
            chunks = [{"modelVersion": "gemini-4-argon", "candidates": [{"content": c}]} for c in contents]
            chunks[-1]["candidates"][0]["finishReason"] = "STOP"
            chunks[-1]["usageMetadata"] = {
                "promptTokenCount": 1000,
                "candidatesTokenCount": 100,
                "totalTokenCount": 1100,
            }
            return collect_stream(chunks)
        if recovery:
            assert recovery["native_state_preserved"] is False
            assert not any("functionResponse" in p for c in payload["contents"] for p in c["parts"])
            assert payload["contents"][0]["parts"][0].get("fileData")
            if ctx["current_stage"] == "video_understand":
                assert ctx["initial_video_context"] is None, "metadata is not an initial video understanding"
                assert recovery["completed_tool_observations"][0]["name"] == "read_source_metadata"
                assert recovery["completed_tool_observations"][0]["result"]["data"]["clip"]["fps"] == 6
        # Interpret persisted facts as the real model should; do not pretend they are native tool Parts.
        fixture_payload = copy.deepcopy(payload)
        if recovery:
            updated = copy.deepcopy(ctx)
            receipts = updated.setdefault("delivery_receipts", {})
            for observation in recovery["completed_tool_observations"]:
                if observation["name"] in {
                    "stage_behavior_exports",
                    "audit_run_exports",
                    "finalize_run_archive",
                }:
                    receipts[observation["name"]] = observation["result"]
            fixture_payload["contents"][-1]["parts"][-1]["text"] = json.dumps(
                {"application_context": updated}
            )
        body = OfflineProvider.generate(self, fixture_payload)
        for part in body["candidates"][0]["content"]["parts"]:
            if "functionCall" in part:
                part.pop("thoughtSignature", None)
            elif "text" in part:
                part["thoughtSignature"] = "opaque-payload-signature-kept"
        body["candidates"][0]["content"]["parts"].insert(0, {"thoughtSignature": "opaque-nav-before"})
        body["candidates"][0]["content"]["parts"].append({"thoughtSignature": "opaque-nav-after"})
        body["usageMetadata"] = {
            "promptTokenCount": 1000,
            "candidatesTokenCount": 100,
            "totalTokenCount": 1100,
        }
        return body


@pytest.mark.parametrize("first_known_400", [False, True])
def test_argon_closed_tool_facts_continue_without_reexecution_and_export_provenance(
    client, offline, tmp_path, monkeypatch, first_known_400
):
    monkeypatch.setattr(UnsignedTools, "contexts", [])
    run = prepared(client, offline, tmp_path, monkeypatch, shared=True, model="gemini-4-argon")
    old_calls = []
    if first_known_400:
        original = behavior_test.prepare_vertex_replay
        monkeypatch.setattr(behavior_test, "prepare_vertex_replay", lambda payload, profile: (payload, None))
        behavior_test.run_authorized(**run, provider_factory=UnsignedTools)
        with connect() as db:
            assert (
                db.execute("SELECT state FROM analysis_runs WHERE id=?", (run["run_id"],)).fetchone()[0]
                == "failed"
            )
            old_calls = [
                dict(r)
                for r in db.execute(
                    "SELECT * FROM harness_calls WHERE run_id=? ORDER BY rowid", (run["run_id"],)
                )
            ]
        monkeypatch.setattr(behavior_test, "prepare_vertex_replay", original)
        behavior_test.recover_known_rejection(**run, provider_factory=UnsignedTools)
    else:
        behavior_test.run_authorized(**run, provider_factory=UnsignedTools)
    with connect() as db:
        row = db.execute("SELECT state,record FROM analysis_runs WHERE id=?", (run["run_id"],)).fetchone()
        record = json.loads(row["record"])
        assert row["state"] == "awaiting_confirmation", record
        assert record["native_context_recovery"]["native_state_preserved"] is False
        assert record["native_context_recovery"]["recovery_count"] == 4
        tools = [
            dict(r)
            for r in db.execute("SELECT name,state FROM harness_tools WHERE run_id=?", (run["run_id"],))
        ]
        assert [t["name"] for t in tools].count("read_source_metadata") == 1
        assert len(tools) == 4 and all(t["state"] == "completed" for t in tools)
        for prior in old_calls:
            assert (
                dict(db.execute("SELECT * FROM harness_calls WHERE id=?", (prior["id"],)).fetchone()) == prior
            )
        calls = [
            json.loads(r[0])
            for r in db.execute(
                "SELECT record FROM graph_calls WHERE run_id=? ORDER BY rowid", (run["run_id"],)
            )
        ]
        outputs = [
            json.loads(r[0])
            for r in db.execute("SELECT draft FROM dataset_outputs WHERE run_id=?", (run["run_id"],))
        ]
    projected = [
        r
        for r in calls
        if r.get("native_history_projection", {}).get("policy")
        == "vertex_argon_unsigned_tool_fresh_session_v1"
    ]
    assert len(projected) == 4
    for call in projected:
        assert call["native_state_preserved"] is False and call["native_history_source_scope_ref"]["sha256"]
        assert call["source"]["native_context_recovery"]["native_state_preserved"] is False
    for bundle in outputs:
        metadata = json.loads((Path(bundle["path"]) / "metadata.json").read_text(encoding="utf-8"))
        source = metadata["provenance"]["analysis_provenance"]["candidate"]["sources"][0]
        assert source["native_context_recovery"]["native_state_preserved"] is False
    assert ready_run_archive(run["run_id"])["sample_count"] == 8
    evidence = run_archive_manifest(run["run_id"])["manifest"]["analysis_evidence"][0]
    assert evidence["native_context_recovery"]["native_state_preserved"] is False
    # The audited scope precedes the later audit/finalize tool turns; keep its own time point.
    assert evidence["native_context_recovery"]["recovery_count"] == 2
    assert "completed_tool_observations" not in evidence["native_context_recovery"]
    anchors = {
        ctx["initial_context_sha256"] for ctx in UnsignedTools.contexts if ctx.get("initial_context_sha256")
    }
    assert len(anchors) == 1
    receipt = behavior_test.token_receipt(run["run_id"])
    assert len(receipt["calls"]) == (10 if first_known_400 else 9)
    assert receipt["outstanding_reserved_usd"] == 0

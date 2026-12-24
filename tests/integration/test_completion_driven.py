"""Completion, native protocol replay and all output checks on the real StateGraph."""

import json
from contextlib import contextmanager
from pathlib import Path

import pytest

from test_langgraph_workflow import offline as offline, no_network as no_network
from test_real_behavior_graph import prepared, PaidFake
from mouse_harness.behavior_test import run_authorized, token_receipt, recover_known_rejection
from mouse_harness.candidate_provider import collect_stream
from mouse_harness.gcs_transport import TransportError
from mouse_harness.graph_runtime import trace
from mouse_harness.offline_fixture import OfflineProvider
from mouse_harness.store import connect
from mouse_harness.config import data_root
from mouse_harness.workflow_prompts import digest


def context_of(payload):
    for c in reversed(payload["contents"]):
        for p in reversed(c["parts"]):
            if p.get("text"):
                context = json.loads(p["text"]).get("application_context")
                if context:
                    return context
    raise AssertionError("Missing application context")


class NativeToolsFixture(PaidFake):
    tools_needed = 9
    fail_at = None

    def generate(self, payload):
        ctx = context_of(payload)
        replies = [
            p["functionResponse"] for c in payload["contents"] for p in c["parts"] if "functionResponse" in p
        ]
        if ctx["current_stage"] == "behavior_detect" and len(replies) < self.tools_needed:
            if replies:
                model_messages = [c for c in payload["contents"] if c["role"] == "model"]
                assert len(model_messages) == 3 * len(replies), "Do not flatten signed native Content frames"
                for offset in range(0, len(model_messages), 3):
                    assert model_messages[offset]["parts"][0]["text"] == ""
                    assert model_messages[offset + 1]["parts"][0]["text"] == ""
                    assert "functionCall" in model_messages[offset + 2]["parts"][0]
            if self.fail_at == len(replies):
                raise TransportError("incomplete_model_stream_no_retry")
            step = len(replies)
            contents = [
                {"role": "model", "parts": [{"text": "", "thoughtSignature": f"opaque-video-a-{step}"}]},
                {"role": "model", "parts": [{"text": "", "thoughtSignature": f"opaque-video-b-{step}"}]},
                {
                    "role": "model",
                    "parts": [
                        {
                            "functionCall": {
                                "name": "read_tracks_at_times",
                                "id": f"call_{step}",
                                "args": {"times_seconds": [step / 10]},
                            },
                            "thoughtSignature": f"opaque-fc-{step}",
                        },
                        {"text": ""},
                    ],
                },
            ]
            chunks = [{"candidates": [{"content": c}]} for c in contents]
            chunks[-1]["candidates"][0]["finishReason"] = "STOP"
            chunks[-1]["usageMetadata"] = {
                "promptTokenCount": 1000,
                "candidatesTokenCount": 100,
                "totalTokenCount": 1100,
            }
            return collect_stream(chunks)
        result = OfflineProvider.generate(self, payload)
        result["usageMetadata"] = {
            "promptTokenCount": 1000,
            "candidatesTokenCount": 100,
            "totalTokenCount": 1100,
        }
        return result


def test_completion_allows_more_than_four_eight_and_six_calls_and_preserves_native_frames(
    client, offline, tmp_path, monkeypatch
):
    from mouse_harness import behavior_test

    original = behavior_test.compiled_test

    @contextmanager
    def short_checkpoint_segment(*args, **kwargs):
        with original(*args, **kwargs) as (graph, runtime, config):
            yield graph, runtime, {**config, "recursion_limit": 6}

    monkeypatch.setattr(behavior_test, "compiled_test", short_checkpoint_segment)
    run = prepared(client, offline, tmp_path, monkeypatch, completion=True)
    run_authorized(**run, provider_factory=NativeToolsFixture)
    result = trace(run["run_id"])
    assert result["state"] == "awaiting_confirmation", result
    assert result["cloud_calls"] == 11
    receipt = token_receipt(run["run_id"])
    assert receipt["generation_limit"] is None and len(receipt["calls"]) == 11
    assert all(c["estimated_cost_usd"] > 0 for c in receipt["calls"])
    with connect() as db:
        detail = json.loads(
            db.execute("SELECT record FROM analysis_runs WHERE id=?", (run["run_id"],)).fetchone()[0]
        )
    assert detail["analysis_progress"]["discovery_complete"] is True
    assert detail["analysis_progress"]["candidate_count"] == detail["analysis_progress"]["refined_count"] == 2


def test_completion_stops_unknown_without_retry_after_more_than_four_calls(
    client, offline, tmp_path, monkeypatch
):
    class UnknownOnFifth(NativeToolsFixture):
        fail_at = 4

    run = prepared(client, offline, tmp_path, monkeypatch, completion=True)
    run_authorized(**run, provider_factory=UnknownOnFifth)
    assert trace(run["run_id"])["state"] == "outcome_unknown"
    receipt = token_receipt(run["run_id"])
    assert len(receipt["calls"]) == 5
    assert receipt["outstanding_reserved_usd"] > 0


def test_changed_source_is_reported_before_any_provider_call(client, offline, tmp_path, monkeypatch):
    from mouse_harness.behavior_test import snapshot_for_test

    run = prepared(client, offline, tmp_path, monkeypatch, completion=True)
    snapshot = snapshot_for_test(run["run_id"])
    path = Path(next(f["path"] for f in snapshot["input_report"]["files"] if f["name"] == "metadata.json"))
    path.write_bytes(path.read_bytes() + b"\n")
    run_authorized(**run, provider_factory=NativeToolsFixture)
    with connect() as db:
        row = db.execute("SELECT state,record FROM analysis_runs WHERE id=?", (run["run_id"],)).fetchone()
    assert row["state"] == "failed"
    assert json.loads(row["record"])["error_type"] == "INPUT_CHANGED"
    assert len(token_receipt(run["run_id"])["calls"]) == 0


def test_provider_signature_rejection_is_reported_explicitly(client, offline, tmp_path, monkeypatch):
    class SignatureRejection(NativeToolsFixture):
        def generate(self, payload):
            responses = [p for c in payload["contents"] for p in c["parts"] if "functionResponse" in p]
            if len(responses) == 2:
                with connect() as db:
                    row = db.execute(
                        "SELECT id FROM harness_calls WHERE stage='behavior_detect' ORDER BY rowid DESC LIMIT 1"
                    ).fetchone()
                (
                    data_root() / "harness_context" / run["run_id"] / row["id"] / "provider-error.json"
                ).write_text('{"message":"Invalid thought signature"}', encoding="utf-8")
                raise TransportError("http_error_no_retry", 400)
            return super().generate(payload)

    run = prepared(client, offline, tmp_path, monkeypatch, completion=True)
    run_authorized(**run, provider_factory=SignatureRejection)
    with connect() as db:
        record = json.loads(
            db.execute("SELECT record FROM analysis_runs WHERE id=?", (run["run_id"],)).fetchone()[0]
        )
    assert record["error_type"] == "PROVIDER_THOUGHT_SIGNATURE_INVALID"
    assert "HTTP400" in record["error_message"]
    assert record["actual_cloud_calls"] == 3
    assert len(token_receipt(run["run_id"])["calls"]) == 3


def test_known_400_recovery_projects_bare_navigation_without_resending_completed_calls(
    client, offline, tmp_path, monkeypatch
):
    from mouse_harness import behavior_test

    class NavigationFixture(NativeToolsFixture):
        tools_needed = 2

        def generate(self, payload):
            if any(set(p) == {"thoughtSignature"} for c in payload["contents"] for p in c["parts"]):
                raise TransportError("http_error_no_retry", 400)
            body = super().generate(payload)
            if body.get("stream_chunks"):
                chunks = body["stream_chunks"]
                chunks[2:2] = [
                    {
                        "candidates": [
                            {
                                "content": {
                                    "role": "model",
                                    "parts": [{"thoughtSignature": f"bare-navigation-{i}"}],
                                }
                            }
                        ]
                    }
                    for i in range(4)
                ]
                return collect_stream(chunks)
            return body

    run = prepared(client, offline, tmp_path, monkeypatch, completion=True)
    projection = behavior_test.prepare_vertex_replay
    monkeypatch.setattr(behavior_test, "prepare_vertex_replay", lambda payload, _: (payload, None))
    run_authorized(**run, provider_factory=NavigationFixture)
    first = token_receipt(run["run_id"])["calls"]
    assert len(first) == 2 and first[-1]["state"] == "failed_http_response"
    with connect() as db:
        original = [
            dict(r)
            for r in db.execute(
                "SELECT * FROM harness_calls WHERE run_id=? AND stage='behavior_detect' ORDER BY ordinal",
                (run["run_id"],),
            )
        ]
    monkeypatch.setattr(behavior_test, "prepare_vertex_replay", projection)
    recover_known_rejection(**run, provider_factory=NavigationFixture)
    assert trace(run["run_id"])["state"] == "awaiting_confirmation"
    assert len(token_receipt(run["run_id"])["calls"]) == 5
    with connect() as db:
        prior = [
            dict(db.execute("SELECT * FROM harness_calls WHERE id=?", (r["id"],)).fetchone())
            for r in original
        ]
        records = [
            json.loads(r[0])
            for r in db.execute(
                "SELECT record FROM graph_calls WHERE run_id=? ORDER BY rowid", (run["run_id"],)
            )
        ]
    assert prior == original
    projected = [r for r in records if r.get("native_history_projection")]
    assert len(projected) == 2
    for record in projected:
        assert len(record["native_history_projection"]["omitted_parts"]) == 4
        assert record["request_sha256"] == digest(record["payload"])
        assert not any(
            set(p) == {"thoughtSignature"} for c in record["payload"]["contents"] for p in c["parts"]
        )
    raw = json.loads(Path(records[0]["response_file"]).read_text(encoding="utf-8"))
    assert (
        sum(
            set(p) == {"thoughtSignature"}
            for c in raw["stream_chunks"]
            for v in c["candidates"]
            for p in v["content"]["parts"]
        )
        == 4
    )


@pytest.mark.parametrize("invalid_progress", [False, True])
def test_discovery_pages_accumulate_and_invalid_progress_cannot_publish(
    client, offline, tmp_path, monkeypatch, invalid_progress
):
    class PagesFixture(PaidFake):
        def generate(self, payload):
            ctx = context_of(payload)
            result = OfflineProvider.generate(self, payload)
            value = json.loads(result["candidates"][0]["content"]["parts"][0]["text"])
            if ctx["current_stage"] == "behavior_detect":
                start = ctx["discovery_progress"]["next_start_seconds"]
                end = 2.0 if start == 0 else 4.0
                value["analysis_progress"].update(
                    start_seconds=0.0 if invalid_progress else float(start), end_seconds=end, has_more=end < 4
                )
                for event in value["candidates"]:
                    event.update(
                        start_seconds=float(start + 0.25),
                        end_seconds=float(start + 1.25),
                        onset_uncertainty=[float(start + 0.25)] * 2,
                        offset_uncertainty=[float(start + 1.25)] * 2,
                    )
            else:
                for item in value["refinements"]:
                    item.update(
                        crop_start_seconds=item["event"]["start_seconds"],
                        crop_end_seconds=item["event"]["end_seconds"],
                    )
            result["candidates"][0]["content"]["parts"][0]["text"] = json.dumps(value)
            result["usageMetadata"] = {
                "promptTokenCount": 1000,
                "candidatesTokenCount": 100,
                "totalTokenCount": 1100,
            }
            return result

    run = prepared(client, offline, tmp_path, monkeypatch, completion=True)
    run_authorized(**run, provider_factory=PagesFixture)
    result = trace(run["run_id"])
    with connect() as db:
        artifact_count = db.execute(
            "SELECT count(*) FROM conversation_artifacts WHERE run_id=?", (run["run_id"],)
        ).fetchone()[0]
    if invalid_progress:
        assert result["state"] == "failed"
        assert artifact_count == 0
        with connect() as db:
            record = json.loads(
                db.execute("SELECT record FROM analysis_runs WHERE id=?", (run["run_id"],)).fetchone()[0]
            )
        assert record["error_type"] == "ANALYSIS_PROGRESS_INVALID"
    else:
        assert result["state"] == "awaiting_confirmation", result
        assert artifact_count == 4
        assert result["clip_overlap_audit"]["status"] == "verified"

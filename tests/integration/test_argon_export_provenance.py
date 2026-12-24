"""Synthetic exports bind the selected provider model without creating model or human truth."""

import json
from pathlib import Path

import pytest

from test_langgraph_workflow import offline as offline, no_network as no_network, prepare
from mouse_harness import analysis_worker
from mouse_harness.dataset_outputs import normalize, read_parent
from mouse_harness.domain import DomainError
from mouse_harness.clip_export import build_bundle
from mouse_harness.store import connect, uid


@pytest.mark.parametrize(
    "snapshot_model,plan_model,expected",
    [
        ("gemini-4-argon", "gemini-3.8-flash", "gemini-4-argon"),
        (None, "gemini-4-argon", "gemini-4-argon"),
        (None, None, "gemini-3.8-flash"),
    ],
)
def test_selected_model_survives_four_file_export_and_dataset_normalization(
    client, offline, snapshot_model, plan_model, expected
):
    frozen = prepare(client, offline, text="找理毛，前2秒，每段2秒")
    with connect() as db:
        snapshot = json.loads(
            db.execute("SELECT snapshot FROM analysis_runs WHERE id=?", (frozen["id"],)).fetchone()[0]
        )
    snapshot.update(run_id=frozen["id"], conversation_id=offline[0]["id"], execution_mode="test_transport")
    if snapshot_model:
        snapshot["provider_profile"] = {**snapshot["plan"]["provider_profile"], "model": snapshot_model}
    else:
        snapshot.pop("provider_profile", None)
    if plan_model:
        snapshot["plan"]["provider_profile"]["model"] = plan_model
    else:
        snapshot["plan"].pop("provider_profile", None)
    candidate = {
        "candidate_id": uid(),
        "behavior_id": "Grooming",
        "start_frame": 0,
        "end_frame": 12,
        "crop_start_frame": 0,
        "crop_end_frame": 12,
        "visual_track_ids": [1],
        "participants_complete": True,
        "visible_evidence_summary": "SYNTHETIC EXPORT PROVENANCE TEST ONLY",
        "sources": [{"request_sha256": "a" * 64, "response_sha256": "b" * 64, "evidence_id": "synthetic"}],
    }
    analysis_worker.publish_candidates(snapshot, [candidate])
    with connect() as db:
        artifact = dict(
            db.execute("SELECT * FROM conversation_artifacts WHERE run_id=?", (frozen["id"],)).fetchone()
        )
    root = Path(artifact["video_path"]).parent
    assert {p.name for p in root.iterdir()} == {"annotation.json", "metadata.json", "tracks.json", "clip.mp4"}
    parent = read_parent(artifact)
    assert parent["annotation"]["analysis_provenance"]["model"] == expected
    assert parent["metadata"]["analysis_provenance"]["model"] == expected
    assert parent["annotation"]["review_status"] == "unreviewed"
    assert "manual_review_id" not in parent["annotation"]
    normalized = normalize(parent)
    assert normalized["metadata"]["provenance"]["analysis_provenance"]["model"] == expected
    assert normalized["annotation"]["requires_review"] is True
    assert "manual_review_id" not in normalized["annotation"]


@pytest.mark.parametrize(
    "mode,model",
    [
        ("offline_fixture", "gemini-4-argon"),
        ("offline_fixture", "unverified-provider-model"),
        ("test_transport", "unverified-provider-model"),
    ],
)
def test_export_provenance_rejects_unverified_models_and_fixture_relabelling(
    client, offline, mode, model, tmp_path
):
    frozen = prepare(client, offline, text="找理毛，前2秒，每段2秒")
    with connect() as db:
        snapshot = json.loads(
            db.execute("SELECT snapshot FROM analysis_runs WHERE id=?", (frozen["id"],)).fetchone()[0]
        )
    origin = {
        "run_id": frozen["id"],
        "candidate_id": uid(),
        "provider": "offline_fixture" if mode == "offline_fixture" else "vertex_ai",
        "model": model,
        "request_sha256": "a" * 64,
        "response_sha256": "b" * 64,
        "evidence_id": "synthetic",
        "input_event_frame_range": {"start": 0, "end": 12},
        "participants_complete": True,
        "candidate": {},
        "execution_mode": mode,
    }
    with pytest.raises(DomainError) as error:
        build_bundle(
            snapshot["input_report"], 0, 12, "Grooming", [], tmp_path / "rejected", analysis_candidate=origin
        )
    assert error.value.code == "EXPORT_CANDIDATE_PROVENANCE"
    assert not (tmp_path / "rejected").exists()


def test_authorized_argon_adapter_freezes_own_prices_and_preserves_model_through_audited_outputs(
    client, offline, tmp_path, monkeypatch
):
    from test_real_behavior_graph import PaidFake, prepared
    from mouse_harness.behavior_test import run_authorized, snapshot_for_test, token_receipt
    from mouse_harness.graph_runtime import trace
    from mouse_harness.offline_fixture import OfflineProvider

    class ArgonFixture(PaidFake):
        generated = 0

        def __init__(self, settings, *, profile):
            assert profile["model"] == "gemini-4-argon"
            super().__init__(settings, profile=profile)

        def generate(self, payload):
            type(self).generated += 1
            # Do not inject PaidFake's Flash-specific navigation-signature sentinel.
            body = OfflineProvider.generate(self, payload)
            body["usageMetadata"] = {
                "promptTokenCount": 1000,
                "toolUsePromptTokenCount": 400,
                "cachedContentTokenCount": 1200,
                "candidatesTokenCount": 50,
                "thoughtsTokenCount": 20,
                "totalTokenCount": 999999,
            }
            return body

    run = prepared(client, offline, tmp_path, monkeypatch, model="gemini-4-argon", whole=True)
    snapshot = snapshot_for_test(run["run_id"])
    assert snapshot["provider_profile"]["model"] == snapshot["pricing"]["model"] == "gemini-4-argon"
    assert snapshot["pricing"]["input_per_million_usd"] == 4
    assert snapshot["pricing"]["output_per_million_usd"] == 20
    assert run_authorized(**run, provider_factory=ArgonFixture)
    assert trace(run["run_id"])["state"] == "awaiting_confirmation"
    assert ArgonFixture.generated == 2
    receipt = token_receipt(run["run_id"])
    assert receipt["estimated_cost_usd"] == pytest.approx(0.014)
    assert (
        receipt["pricing"]["usage_cost_basis"]
        == "conservative_standard_input_rate_cached_tokens_not_discounted"
    )
    assert all(call["raw_usage"]["cachedContentTokenCount"] == 1200 for call in receipt["calls"])
    with connect() as db:
        drafts = db.execute("SELECT draft FROM dataset_outputs WHERE run_id=?", (run["run_id"],)).fetchall()
        parents = [
            dict(r)
            for r in db.execute("SELECT * FROM conversation_artifacts WHERE run_id=?", (run["run_id"],))
        ]
    assert len(drafts) == 2
    assert all(
        read_parent(parent)["annotation"]["analysis_provenance"]["model"] == "gemini-4-argon"
        for parent in parents
    )
    for row in drafts:
        root = Path(json.loads(row["draft"])["path"])
        metadata = json.loads((root / "metadata.json").read_text(encoding="utf-8"))
        annotation = json.loads((root / "annotation.json").read_text(encoding="utf-8"))
        assert metadata["provenance"]["analysis_provenance"]["model"] == "gemini-4-argon"
        assert annotation["requires_review"] is True and "manual_review_id" not in annotation

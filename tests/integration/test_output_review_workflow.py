"""Actual graph interrupts, source-derived four files and honest software review."""

import io
import json
import re
import zipfile
from pathlib import Path

import pytest

from test_langgraph_workflow import (
    offline as offline,
    no_network as no_network,
    publish,
    prepare,
    confirm,
    latest,
    graph,
)
from mouse_harness import analysis_worker
from mouse_harness.clip_export import _sha256
from mouse_harness.dataset_outputs import KEYPOINTS
from mouse_harness.graph_definition import defaults, output_review_draft, DATASET_VERSION
from mouse_harness.offline_fixture import OfflineProvider
from mouse_harness.store import connect
from test_batch_workflow import made, freeze, start, drain


def staged(client, offline, *, output_layout=None):
    content = output_review_draft(defaults())
    if output_layout:
        content["output_layout"] = output_layout
    publish(client, content)
    run = prepare(client, offline, text="找理毛和追逐，前2秒，每段2秒")
    confirm(client, offline, run)
    assert analysis_worker.process_one()
    state = latest(client, offline)
    assert state["state"] == "awaiting_confirmation", state
    traced = graph(client, offline, run)
    assert traced["interrupts"][0]["value"]["kind"] == "human_event_review"
    base = f"/api/v1/conversations/{offline[0]['id']}/runs/{run['id']}/output-review"
    body = client.get(base).json()
    choices = [
        {
            "output_id": t["output_id"],
            "audit_sha256": t["audit"]["sha256"],
            "decision": "accept",
            "mouse_ids": t["mouse_ids"],
            "participants": t["participants"],
        }
        for t in body["outputs"]
    ]
    payload = {
        "graph_digest": traced["graph_digest"],
        "interrupt_id": traced["interrupts"][0]["id"],
        "review_kind": "offline_software",
        "reviewer_label": "TEST_ONLY_SOFTWARE_REVIEWER",
        "note": "仅验软件结构与流程，不确认动物行为。",
        "confirm_review": True,
        "decisions": choices,
    }
    return run, base, body, payload


def test_output_audit_human_gate_and_versioned_four_file_successors(client, offline):
    run, base, data, payload = staged(client, offline)
    assert len(data["outputs"]) == 2 and data["review_kind"] == "offline_software"
    state = latest(client, offline)
    assert (
        state["workflow_version"] == DATASET_VERSION
        and state["graph_model_calls"] == 2
        and state["provider_calls"] == 0
    )
    with connect() as db:
        parents = [
            dict(r) for r in db.execute("SELECT * FROM conversation_artifacts WHERE run_id=?", (run["id"],))
        ]
    old_hashes = {r["id"]: _sha256(r["archive_path"]) for r in parents}
    for output in data["outputs"]:
        assert output["audit"]["passed"] and output["publication"] is None
        assert client.get(f"{base}/{output['output_id']}/download?version=reviewed").status_code == 409
        preview = client.get(f"{base}/{output['output_id']}/json-preview")
        assert preview.status_code == 200
        assert re.findall(r"```json:([^\n]+)", preview.text) == [
            "annotation.json",
            "metadata.json",
            "tracks.json",
        ]
        response = client.get(f"{base}/{output['output_id']}/download")
        with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
            assert archive.testzip() is None and set(archive.namelist()) == {
                "clip.mp4",
                "annotation.json",
                "metadata.json",
                "tracks.json",
            }
            a, m, tracks = [
                json.loads(archive.read(n)) for n in ("annotation.json", "metadata.json", "tracks.json")
            ]
            assert a["frame_range"] == {"start": 0, "end": 11}
            assert a["time_range"]["end"] == pytest.approx(11 / 6)
            assert m["clip"]["frame_count"] == len(tracks) == 12
            assert m["source"]["end_time"] == pytest.approx(m["source"]["end_frame"] / 6)
            assert m["pose"]["keypoint_names"] == KEYPOINTS
            assert m["provenance"]["canonical_from_source_indices"] == [0, 2, 1, 3, 4, 5, 6]
            assert {d["track_id"] for f in tracks for d in f["detections"]} == {1, 2, 3}
            assert all(f["original_clip_frame"] == f["frame"] for f in tracks)
            assert a["requires_review"] is True and "manual_review_id" not in a
            if output["behavior"] == "Grooming":
                assert "participants" not in a
            else:
                assert {p["role_name"] for p in a["participants"]} == {"Chasing", "Chased"}
        overlay = client.get(f"{base}/{output['output_id']}/overlay").json()
        assert len(overlay["frames"]) == 12 and overlay["fps"] == 6
    generic = client.post(
        f"/api/v1/conversations/{offline[0]['id']}/runs/{run['id']}/graph/confirm",
        json={
            "graph_digest": payload["graph_digest"],
            "interrupt_id": payload["interrupt_id"],
            "confirm_offline": True,
        },
    )
    assert generic.status_code == 422 and generic.json()["error_code"] == "OUTPUT_REVIEW_REQUIRED"
    fake_human = client.post(base, json={**payload, "review_kind": "human_behavior"})
    assert fake_human.status_code == 409 and fake_human.json()["error_code"] == "OUTPUT_REVIEW_KIND"
    missing = client.post(base, json={**payload, "decisions": payload["decisions"][:1]})
    assert missing.status_code == 422 and missing.json()["error_code"] == "OUTPUT_REVIEW_INCOMPLETE"
    saved = client.post(base, json=payload)
    assert saved.status_code == 200, saved.text
    assert analysis_worker.process_one()
    final = latest(client, offline)
    assert final["state"] == "completed", final
    assert final["graph_model_calls"] == 2 and final["provider_calls"] == 0
    outputs = client.get(base).json()["outputs"]
    for output in outputs:
        assert (
            output["publication"]["decision"] == "accepted"
            and output["publication"]["training_ready"] is False
        )
        response = client.get(f"{base}/{output['output_id']}/download?version=reviewed")
        assert response.status_code == 200
        with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
            a = json.loads(archive.read("annotation.json"))
            assert a["confidence"] != "human_confirmed" and a["requires_review"] is True
            assert a["screening_status"] == "offline_software_reviewed" and "manual_review_id" not in a
            for role in a.get("participants") or []:
                assert re.fullmatch(r"role_[a-f0-9]{32}", role["role_key"])
    assert client.post(base, json=payload).json()["review_set_id"] == saved.json()["review_set_id"]
    assert not analysis_worker.process_one()
    assert old_hashes == {r["id"]: _sha256(r["archive_path"]) for r in parents}


def test_rejected_samples_never_publish_an_accepted_bundle(client, offline):
    run, base, data, payload = staged(client, offline)
    for d in payload["decisions"]:
        d.update(decision="reject", mouse_ids=[], participants=[])
    assert client.post(base, json=payload).status_code == 200
    assert analysis_worker.process_one()
    assert latest(client, offline)["state"] == "completed"
    for output in client.get(base).json()["outputs"]:
        assert output["publication"]["decision"] == "rejected"
        assert client.get(f"{base}/{output['output_id']}/download?version=reviewed").status_code == 409


def test_changed_output_after_review_stops_before_publication(client, offline):
    run, base, data, payload = staged(client, offline)
    assert client.post(base, json=payload).status_code == 200
    with connect() as db:
        bundle = json.loads(
            db.execute(
                "SELECT draft FROM dataset_outputs WHERE id=?", (data["outputs"][0]["output_id"],)
            ).fetchone()[0]
        )
    target = Path(bundle["path"]) / "tracks.json"
    target.write_text(target.read_text(encoding="utf-8") + " ", encoding="utf-8")
    assert analysis_worker.process_one()
    result = latest(client, offline)
    assert result["state"] == "failed" and result["error_type"] == "OUTPUT_AUDIT_FAILED"
    with connect() as db:
        assert (
            db.execute("SELECT COUNT(*) FROM dataset_outputs WHERE publication IS NOT NULL").fetchone()[0]
            == 0
        )


def test_no_candidates_audits_empty_scope_without_human_or_training_labels(client, offline):
    publish(client, output_review_draft(defaults()))
    run = prepare(client, offline)
    confirm(client, offline, run)

    class NoEvents(OfflineProvider):
        def generate(self, payload):
            body = super().generate(payload)
            part = body["candidates"][0]["content"]["parts"][0]
            result = json.loads(part["text"])
            result["candidates"] = []
            for coverage in result["coverage"]:
                coverage["decision"] = "unresolved"
            part["text"] = json.dumps(result)
            return body

    assert analysis_worker.process_one(provider_factory=NoEvents)
    result = latest(client, offline)
    assert result["state"] == "completed" and result["graph_model_calls"] == 1 and not result["artifacts"]
    traced = graph(client, offline, run)
    assert not traced["interrupts"] and "output_audit" in {n["node"] for n in traced["nodes"]}
    with connect() as db:
        assert db.execute("SELECT COUNT(*) FROM dataset_review_sets").fetchone()[0] == 0


def test_output_audit_and_human_gate_cannot_be_bypassed(client):
    content = output_review_draft(defaults())
    for edge in content["edges"]:
        if edge["source"] == "export_files":
            edge["target"] = "publish_training_dataset"
    response = client.post("/api/v1/graph/config/validate", json={"content": content})
    assert response.status_code == 422 and response.json()["error_code"] == "GRAPH_INVALID"


def test_batch_does_not_approve_output_review_automatically(client):
    publish(client, output_review_draft(defaults()))
    batch = freeze(client, made(client, count=1), sample_count=1)
    start(client, batch)
    drain()
    with connect() as db:
        row = dict(db.execute("SELECT * FROM analysis_runs").fetchone())
        assert db.execute("SELECT COUNT(*) FROM dataset_review_sets").fetchone()[0] == 0
        assert (
            db.execute("SELECT COUNT(*) FROM dataset_outputs WHERE publication IS NOT NULL").fetchone()[0]
            == 0
        )
    assert row["state"] == "awaiting_confirmation"
    response = client.get(f"/api/v1/conversations/{row['conversation_id']}/runs/{row['id']}/graph")
    assert response.json()["interrupts"][0]["value"]["kind"] == "human_event_review"

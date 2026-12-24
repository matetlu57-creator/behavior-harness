import copy
import json
from pathlib import Path

import pytest

from test_real_behavior_graph import PaidFake, prepared
from test_langgraph_workflow import offline as offline, no_network as no_network
from mouse_harness import analysis_worker as ledger
from mouse_harness.behavior_test import run_authorized, snapshot_for_test
from mouse_harness.domain import DomainError
from mouse_harness.graph_runtime import trace
from mouse_harness.store import connect, uid


def test_real_graph_audits_actual_crops_and_rejects_duplicate_later_export(
    client, offline, tmp_path, monkeypatch
):
    run = prepared(client, offline, tmp_path, monkeypatch, overlap_policy=True)
    run_authorized(**run, provider_factory=PaidFake)
    current = trace(run["run_id"])
    assert current["state"] == "awaiting_confirmation", current
    with connect() as db:
        outputs = db.execute("SELECT audit FROM dataset_outputs WHERE run_id=?", (run["run_id"],)).fetchall()
        artifacts = db.execute(
            "SELECT * FROM conversation_artifacts WHERE run_id=?", (run["run_id"],)
        ).fetchall()
    assert all("same_behavior_shared_id_actual_crop" in json.loads(o[0])["checks"] for o in outputs)
    old_hashes = {a["archive_path"]: ledger.sha(a["archive_path"]) for a in artifacts}
    parent = Path(artifacts[0]["video_path"]).parent
    candidate = json.loads((parent / "annotation.json").read_text(encoding="utf-8"))["analysis_provenance"][
        "candidate"
    ]
    candidate["candidate_id"] = uid()

    def must_not_encode(*args, **kwargs):
        raise AssertionError("The duplicate must be rejected before encoding")

    monkeypatch.setattr(ledger, "build_bundle", must_not_encode)
    with pytest.raises(DomainError) as error:
        ledger.publish_candidates(snapshot_for_test(run["run_id"]), [candidate])
    assert error.value.code == "CROP_OVERLAP_DETECTED"
    assert {p: ledger.sha(p) for p in old_hashes} == old_hashes


def test_post_export_audit_detects_overlap_even_when_export_precheck_is_bypassed(
    client, offline, tmp_path, monkeypatch
):
    run = prepared(client, offline, tmp_path, monkeypatch, overlap_policy=True)
    publish = ledger.publish_candidates

    def faulty_publish(snapshot, events, **kwargs):
        altered = copy.deepcopy(snapshot)
        altered["plan"].pop("clip_overlap_policy")
        duplicate = copy.deepcopy(events[0])
        duplicate["candidate_id"] = events[1]["candidate_id"]
        publish(altered, [events[0], duplicate], **kwargs)

    monkeypatch.setattr(ledger, "publish_candidates", faulty_publish)
    run_authorized(**run, provider_factory=PaidFake)
    with connect() as db:
        row = db.execute("SELECT state,record FROM analysis_runs WHERE id=?", (run["run_id"],)).fetchone()
        reviews = db.execute(
            "SELECT COUNT(*) FROM dataset_review_sets WHERE run_id=?", (run["run_id"],)
        ).fetchone()[0]
        drafts = db.execute(
            "SELECT COUNT(*) FROM dataset_outputs WHERE run_id=?", (run["run_id"],)
        ).fetchone()[0]
    assert row["state"] == "failed" and json.loads(row["record"])["error_type"] == "CROP_OVERLAP_DETECTED"
    assert reviews == 0
    assert drafts == 0


def test_explicit_output_set_checks_all_its_runs_without_rewriting_history(
    client, offline, tmp_path, monkeypatch
):
    run = prepared(client, offline, tmp_path, monkeypatch, overlap_policy=True)
    run_authorized(**run, provider_factory=PaidFake)
    snapshot = snapshot_for_test(run["run_id"])
    with connect() as db:
        artifact = db.execute(
            "SELECT * FROM conversation_artifacts WHERE run_id=? LIMIT 1", (run["run_id"],)
        ).fetchone()
    parent = Path(artifact["video_path"]).parent
    candidate = json.loads((parent / "annotation.json").read_text(encoding="utf-8"))["analysis_provenance"][
        "candidate"
    ]
    candidate["candidate_id"] = uid()
    second = copy.deepcopy(snapshot)
    second["run_id"] = uid()  # Shares an explicitly frozen export_set_id with the first run.
    monkeypatch.setattr(ledger, "update_run", lambda *a, **k: None)
    monkeypatch.setattr(ledger, "cancelled", lambda _: False)
    with pytest.raises(DomainError) as error:
        ledger.publish_candidates(second, [candidate])
    assert error.value.code == "CROP_OVERLAP_DETECTED"


def test_human_id_edit_conflict_is_rejected_before_saving_decision(client, offline, tmp_path, monkeypatch):
    run = prepared(client, offline, tmp_path, monkeypatch, overlap_policy=True)
    generate = PaidFake.generate

    def two_same_behavior(self, payload):
        body = generate(self, payload)
        for part in body["candidates"][0]["content"]["parts"]:
            if "text" not in part:
                continue
            value = json.loads(part["text"])
            if "candidates" in value:
                for i, event in enumerate(value["candidates"]):
                    event.update(behavior_id="Grooming", visual_track_ids=[i + 1])
                for c in value["coverage"]:
                    c["decision"] = "candidates" if c["behavior_id"] == "Grooming" else "no_event_observed"
                part["text"] = json.dumps(value)
        return body

    monkeypatch.setattr(PaidFake, "generate", two_same_behavior)
    run_authorized(**run, provider_factory=PaidFake)
    current = trace(run["run_id"])
    assert current["state"] == "awaiting_confirmation", current
    base = f"/api/v1/conversations/{offline[0]['id']}/runs/{run['run_id']}/output-review"
    outputs = client.get(base).json()["outputs"]
    assert len(outputs) == 2 and {tuple(o["mouse_ids"]) for o in outputs} == {(1,), (2,)}
    payload = {
        "graph_digest": current["graph_digest"],
        "interrupt_id": current["interrupts"][0]["id"],
        "review_kind": "offline_software",
        "reviewer_label": "TEST_ONLY",
        "note": "Software check only",
        "confirm_review": True,
        "decisions": [
            {
                "output_id": o["output_id"],
                "audit_sha256": o["audit"]["sha256"],
                "decision": "accept",
                "mouse_ids": [1],
                "participants": [],
            }
            for o in outputs
        ],
    }
    response = client.post(base, json=payload)
    assert response.status_code == 422 and response.json()["error_code"] == "CROP_OVERLAP_DETECTED", (
        response.text
    )
    with connect() as db:
        assert (
            db.execute(
                "SELECT COUNT(*) FROM dataset_review_sets WHERE run_id=?", (run["run_id"],)
            ).fetchone()[0]
            == 0
        )
    assert trace(run["run_id"])["state"] == "awaiting_confirmation"
    payload["decisions"][1].update(decision="reject", mouse_ids=[])
    assert client.post(base, json=payload).status_code == 200

"""Four-stage prompt adoption preserves editors, old snapshots, and dataset time semantics."""

import copy
import io
import json
import zipfile

import pytest

from test_langgraph_workflow import (
    offline as offline,
    no_network as no_network,
    publish,
    prepare,
    confirm,
    latest,
)
from mouse_harness import analysis_worker
from mouse_harness.dataset_outputs import audit_bundle, read_parent
from mouse_harness.domain import DomainError
from mouse_harness.graph_definition import defaults, four_stage_draft, output_review_draft
from mouse_harness.graph_planning import apply_prompt_profile
from mouse_harness.store import connect
from mouse_harness.visual_prompt_profiles import MODELS


def test_supplements_preserve_custom_edits_and_are_idempotent(client):
    content = output_review_draft(defaults())
    for profile in content["model_prompting"]["profiles"].values():
        profile["system"] += "\nUSER_ROLE\n"
        profile["stages"]["event_refine"] += "\nUSER_REFINE\n"
        profile["behaviors"]["Grooming"]["definition"] += "USER_BEHAVIOR"
    original = copy.deepcopy(content)
    response = client.post("/api/v1/graph/four-stage-draft", json={"content": content})
    assert response.status_code == 200, response.text
    assert response.json()["provider_called"] is False
    draft = response.json()["content"]
    assert content == original
    assert draft["export_profile"] == "dataset_review_v2"
    assert four_stage_draft(draft) == draft
    assert output_review_draft(draft) == draft  # Reloading does not downgrade the contract.
    for model, profile in draft["model_prompting"]["profiles"].items():
        assert "USER_ROLE" in profile["system"]
        assert "USER_REFINE" in profile["stages"]["event_refine"]
        assert profile["behaviors"] == original["model_prompting"]["profiles"][model]["behaviors"]
        assert "末帧时间戳，视频实际时长" not in profile["stages"]["export_files"]


@pytest.mark.parametrize("model", MODELS)
def test_actual_graph_freezes_supplements_and_exports_duration_endpoints(client, offline, model):
    content = four_stage_draft(defaults())
    content["model_prompting"]["base_model"] = model
    publish(client, content)
    run = prepare(client, offline, text="找理毛和追逐，前2秒，每段2秒")
    # Publishing a later edit must not alter this run's system instructions or output contract.
    content["model_prompting"]["profiles"][model]["system"] += "LATER_EDIT_NEVER_SENT"
    publish(client, content)
    confirm(client, offline, run)
    assert analysis_worker.process_one()
    state = latest(client, offline)
    assert state["state"] == "awaiting_confirmation", state
    assert state["graph_model_calls"] == 2 and state["provider_calls"] == 0
    with connect() as db:
        plan = json.loads(
            db.execute("SELECT snapshot FROM analysis_runs WHERE id=?", (run["id"],)).fetchone()[0]
        )["plan"]
        records = [
            json.loads(r[0])
            for r in db.execute("SELECT record FROM graph_calls WHERE run_id=? ORDER BY rowid", (run["id"],))
        ]
    assert plan["output_contract"]["version"] == "dataset_review_v2"
    assert plan["output_contract"]["time_range_end"] == "exclusive_end_boundary"
    for record in records:
        payload = record["payload"]
        system = payload["systemInstruction"]["parts"][0]["text"]
        assert "【四阶段工作约定" in system
        assert "【冻结输出时间契约】" in system
        assert "time_range.end=N/fps" in system
        assert "LATER_EDIT_NEVER_SENT" not in system
        facts = json.dumps(payload["contents"], ensure_ascii=False)
        assert "keypoints" not in facts and "detection_confidence" not in facts
        assert {f["name"] for f in payload["tools"][0]["functionDeclarations"]} == {
            "read_task_memory",
            "request_evidence",
        }
    base = f"/api/v1/conversations/{offline[0]['id']}/runs/{run['id']}/output-review"
    outputs = client.get(base).json()["outputs"]
    assert len(outputs) == 2
    for output in outputs:
        assert output["audit"]["profile"] == "dataset_review_v2"
        response = client.get(f"{base}/{output['output_id']}/download")
        with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
            assert set(archive.namelist()) == {"clip.mp4", "annotation.json", "metadata.json", "tracks.json"}
            a, m, tracks = [
                json.loads(archive.read(n)) for n in ("annotation.json", "metadata.json", "tracks.json")
            ]
        n, fps = m["clip"]["frame_count"], m["clip"]["fps"]
        assert n == len(tracks) == a["frame_range"]["end"] + 1
        assert a["time_range"]["end"] == pytest.approx(n / fps)
        assert tracks[-1]["time"] == pytest.approx((n - 1) / fps)
        assert m["source"]["end_time"] == pytest.approx((m["source"]["end_frame"] + 1) / fps)
        assert m["source"]["end_time"] - m["source"]["start_time"] == pytest.approx(n / fps)
        assert m["provenance"]["time_range_end_semantics"] == "exclusive_end_boundary"
        assert a["requires_review"] is True and "manual_review_id" not in a
        with connect() as db:
            row = db.execute("SELECT * FROM dataset_outputs WHERE id=?", (output["output_id"],)).fetchone()
            artifact = dict(
                db.execute(
                    "SELECT * FROM conversation_artifacts WHERE id=?", (row["artifact_id"],)
                ).fetchone()
            )
        with pytest.raises(DomainError, match="时间端点"):
            audit_bundle(json.loads(row["draft"]), read_parent(artifact), export_profile="dataset_review_v1")
    # The same frozen contract must survive the manual software gate and final audit.
    trace = client.get(f"/api/v1/conversations/{offline[0]['id']}/runs/{run['id']}/graph").json()
    response = client.post(
        base,
        json={
            "graph_digest": trace["graph_digest"],
            "interrupt_id": trace["interrupts"][0]["id"],
            "review_kind": "offline_software",
            "reviewer_label": "TEST_ONLY",
            "note": "Only verify software serialization, never real behavior.",
            "confirm_review": True,
            "decisions": [
                {
                    "output_id": o["output_id"],
                    "audit_sha256": o["audit"]["sha256"],
                    "decision": "accept",
                    "mouse_ids": o["mouse_ids"],
                    "participants": o["participants"],
                }
                for o in outputs
            ],
        },
    )
    assert response.status_code == 200, response.text
    assert analysis_worker.process_one()
    assert latest(client, offline)["state"] == "completed"
    for output in client.get(base).json()["outputs"]:
        publication = output["publication"]
        assert publication["audit"]["profile"] == "dataset_review_v2"
        assert publication["audit"]["passed"] and publication["training_ready"] is False


def test_old_contract_remains_last_frame_timestamp():
    config = output_review_draft(defaults())
    plan = {"provider_profile": {}, "behaviors": [], "workflow": {}}
    apply_prompt_profile(plan, config, 3)
    assert config["export_profile"] == "dataset_review_v1"
    assert plan["output_contract"]["time_range_end"] == "last_frame_timestamp"

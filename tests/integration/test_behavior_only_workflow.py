"""Prompt-driven raw-ID graph, real crop/export, no cloud or identity repair."""

import io
import json
import zipfile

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
from mouse_harness.graph_definition import defaults
from mouse_harness.offline_fixture import OfflineProvider
from mouse_harness.store import connect


def simplified(client):
    content = defaults(identity_policy="preserve_visual_ids")
    content["prompts"]["stages"]["behavior_detect"] += "\nUSER_BEHAVIOR_ONLY_PROMPT\n"
    content["prompts"]["stages"]["event_refine"] += "\nUSER_CROP_BOUNDARY_PROMPT\n"
    publish(client, content)
    return content


def test_prompt_crop_flow_has_no_identity_nodes_and_preserves_raw_tracks(client, offline):
    content = simplified(client)
    run = prepare(client, offline, text="找理毛，前2秒，每段2秒")
    before = graph(client, offline, run)
    assert not {"identity_repair", "identity_review", "commit_identity"} & set(before["compiled"]["nodes"])
    assert not before["model_calls"]
    confirm(client, offline, run)

    class ExactCrop(OfflineProvider):
        def generate(self, payload):
            body = super().generate(payload)
            part = body["candidates"][0]["content"]["parts"][0]
            value = json.loads(part["text"])
            if "refinements" in value:
                for item in value["refinements"]:
                    item.update(crop_start_seconds=0.5, crop_end_seconds=1.5)
                    item["event"].update(
                        start_seconds=0.6,
                        end_seconds=1.2,
                        onset_uncertainty=[0.55, 0.65],
                        offset_uncertainty=[1.15, 1.25],
                    )
                part["text"] = json.dumps(value)
            return body

    assert analysis_worker.process_one(provider_factory=ExactCrop)
    result = latest(client, offline)
    assert result["state"] == "completed", result
    assert result["graph_model_calls"] == 2 and result["provider_calls"] == 0
    assert result["identity_revisions"] == 0 and len(result["artifacts"]) == 1
    traced = graph(client, offline, run)
    assert [n["node"] for n in traced["nodes"]] == [n["id"] for n in content["nodes"]]
    with connect() as db:
        records = [
            json.loads(r[0])
            for r in db.execute("SELECT record FROM graph_calls WHERE run_id=? ORDER BY rowid", (run["id"],))
        ]
        assert (
            db.execute("SELECT COUNT(*) FROM harness_identities WHERE run_id=?", (run["id"],)).fetchone()[0]
            == 0
        )
    assert "USER_BEHAVIOR_ONLY_PROMPT" in records[0]["payload"]["systemInstruction"]["parts"][0]["text"]
    assert "USER_CROP_BOUNDARY_PROMPT" in records[1]["payload"]["systemInstruction"]["parts"][0]["text"]
    for record in records:
        schema = record["payload"]["generationConfig"]["responseSchema"]
        assert "identity_revision" not in schema["properties"]
    artifact = result["artifacts"][0]
    assert artifact["start_seconds"] == 0.5 and artifact["end_seconds"] == 1.5
    response = client.get("/api/v1" + artifact["download_url"])
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        assert sorted(archive.namelist()) == ["annotation.json", "clip.mp4", "metadata.json", "tracks.json"]
        tracks = json.loads(archive.read("tracks.json"))
        metadata = json.loads(archive.read("metadata.json"))
        annotation = json.loads(archive.read("annotation.json"))
        assert len(tracks) == metadata["clip"]["frame_count"] == 6
        assert {d["track_id"] for f in tracks for d in f["detections"]} == {1, 2, 3}
        assert all("local_mouse_id" not in d for f in tracks for d in f["detections"])
        assert metadata["identity_semantics"] == "unverified_visual_track_id"
        assert "identity_binding" not in metadata
        assert annotation["identity_semantics"] == "unverified_visual_track_id"


def test_simplified_graph_still_requires_crop_refinement_for_candidates(client):
    content = simplified(client)
    content["edges"] = [
        {**e, "target": "export_files"}
        if e["source"] == "behavior_detect" and e["condition"] == "candidates"
        else e
        for e in content["edges"]
    ]
    response = client.post("/api/v1/graph/config/validate", json={"content": content})
    assert response.status_code == 422 and response.json()["error_code"] == "GRAPH_INVALID"


def test_legacy_graph_requires_identity_and_new_default_does_not(client):
    legacy = defaults(identity_policy="repair")
    assert {"identity_repair", "identity_review", "commit_identity"} <= {n["type"] for n in legacy["nodes"]}
    assert client.post("/api/v1/graph/config/validate", json={"content": legacy}).status_code == 200
    current = client.get("/api/v1/graph/config").json()["content"]
    assert current["identity_policy"] == "preserve_visual_ids"
    assert not {"identity_repair", "identity_review", "commit_identity"} & {
        n["type"] for n in current["nodes"]
    }


def test_raw_mode_no_candidates_skips_refine_and_exports_nothing(client, offline):
    simplified(client)
    run = prepare(client, offline)
    confirm(client, offline, run)

    class NoCandidates(OfflineProvider):
        def generate(self, payload):
            body = super().generate(payload)
            part = body["candidates"][0]["content"]["parts"][0]
            value = json.loads(part["text"])
            value["candidates"] = []
            for c in value["coverage"]:
                c["decision"] = "no_event_observed"
            part["text"] = json.dumps(value)
            return body

    analysis_worker.process_one(provider_factory=NoCandidates)
    result = latest(client, offline)
    assert result["state"] == "completed" and result["graph_model_calls"] == 1
    assert result["identity_revisions"] == 0 and not result["artifacts"]
    assert "event_refine" not in [x["node"] for x in graph(client, offline, run)["nodes"]]


def test_raw_mode_evidence_refresh_returns_to_behavior_not_identity(client, offline):
    simplified(client)
    run = prepare(client, offline)
    confirm(client, offline, run)

    class ExtraEvidence(OfflineProvider):
        sent = False

        def generate(self, payload):
            if not self.sent:
                self.sent = True
                return {
                    "candidates": [
                        {
                            "finishReason": "STOP",
                            "content": {
                                "role": "model",
                                "parts": [
                                    {
                                        "functionCall": {
                                            "name": "request_evidence",
                                            "args": {
                                                "start_frame": 2,
                                                "end_frame": 8,
                                                "reason": "局部时间补证的软件验收",
                                            },
                                        }
                                    }
                                ],
                            },
                        }
                    ]
                }
            return super().generate(payload)

    analysis_worker.process_one(provider_factory=ExtraEvidence)
    result = latest(client, offline)
    assert result["state"] == "completed", result
    assert result["graph_model_calls"] == 3 and result["identity_revisions"] == 0
    nodes = [x["node"] for x in graph(client, offline, run)["nodes"]]
    assert "__evidence_refresh" in nodes and nodes.count("behavior_detect") == 2
    assert not {"identity_repair", "identity_review", "commit_identity"} & set(nodes)


def test_batch_new_policy_uses_only_two_behavior_stages(client):
    from test_batch_workflow import made, freeze, start, drain, get

    simplified(client)
    batch = start(client, freeze(client, made(client, 1), 1))
    drain()
    batch = get(client, batch)
    runs = batch["rounds"][0]["runs"]
    assert len(runs) == 1 and runs[0]["state"] == "completed", batch
    assert runs[0]["graph_model_calls"] == 2 and runs[0]["identity_revisions"] == 0
    assert [j["stage"] for j in batch["jobs"]] == ["behavior_detect", "event_refine"]

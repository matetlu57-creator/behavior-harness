import io
import json
import sqlite3
import zipfile

import pytest

from test_clip_export import material as material, media_tools as media_tools
from test_clip_export_api import registered
from test_custom_behavior import custom_definition

from mouse_harness.config import data_root
from mouse_harness import api as api_module


def request_for(input_id):
    return {
        "input_id": input_id,
        "start_seconds": 0.21,
        "end_seconds": 1.17,
        "behavior_id": "CustomContact",
        "expected_behavior_version": 2,
        "participants": [
            {"role_key": "actor", "role_name": "Attacker", "track_ids": [1]},
            {"role_key": "recipient", "role_name": "Attacked", "track_ids": [2]},
        ],
        "material_only": True,
    }


def publish_custom(client):
    content = custom_definition(client)
    response = client.post("/api/v1/behavior/versions", json={"expected_version": 1, "content": content})
    assert response.status_code == 200
    return response.json()


@pytest.mark.parametrize("explicit_version", [True, False])
def test_seconds_export_binds_published_count_definition_and_actual_source_interval(
    client, material, explicit_version
):
    published = publish_custom(client)
    project_id, input_id = registered(client, material)
    body = request_for(input_id)
    if not explicit_version:
        del body["expected_behavior_version"]
    response = client.post(f"/api/v1/projects/{project_id}/clip-exports", json=body)
    assert response.status_code == 200, response.text
    summary = response.json()
    assert (summary["start_frame"], summary["end_frame"], summary["frame_count"]) == (1, 8, 7)
    assert summary["selection"]["mode"] == "seconds"
    assert summary["selection"]["requested"] == {"start": 0.21, "end": 1.17}
    assert summary["selection"]["actual"] == {
        "start_frame": 1,
        "end_frame": 8,
        "start_seconds": 1 / 6,
        "end_seconds": 8 / 6,
        "duration_seconds": 7 / 6,
        "fps": 6,
    }
    assert summary["behavior_snapshot"] == published
    assert summary["participant_count"]["selected_count"] == 2
    assert summary["participant_count"]["rule_checked"] is True
    downloaded = client.get("/api/v1" + summary["download_url"])
    with zipfile.ZipFile(io.BytesIO(downloaded.content)) as archive:
        assert set(archive.namelist()) == {"annotation.json", "metadata.json", "tracks.json", "clip.mp4"}
        metadata = json.loads(archive.read("metadata.json"))
        annotation = json.loads(archive.read("annotation.json"))
        tracks = json.loads(archive.read("tracks.json"))
    assert metadata["selection"] == summary["selection"]
    assert metadata["behavior_snapshot"] == published
    assert metadata["participant_count"] == annotation["participant_count"] == summary["participant_count"]
    assert metadata["source"]["start_frame"] == 101 and metadata["source"]["end_frame"] == 107
    assert annotation["time_range"] == {"start": 0, "end": 7 / 6}
    assert annotation["behavior_version"] == 2 and annotation["review_status"] == "unreviewed"
    assert [frame["frame"] for frame in tracks] == list(range(7))
    assert tracks[0]["detections"][0]["keypoints"][0][0] == 1
    changed = {**published["content"], "participant_count": {"min": 3, "max": 3}, "clip_duration_s": 2}
    assert (
        client.post("/api/v1/behavior/versions", json={"expected_version": 2, "content": changed}).status_code
        == 200
    )
    listed = client.get(f"/api/v1/projects/{project_id}/clip-exports").json()[0]
    assert listed == summary
    assert client.get("/api/v1" + summary["download_url"]).content == downloaded.content


@pytest.mark.parametrize(
    "changes,code",
    [
        ({"participants": []}, "EXPORT_PARTICIPANT_COUNT"),
        ({"expected_behavior_version": None, "participants": []}, "EXPORT_PARTICIPANT_COUNT"),
        (
            {"participants": [{"role_key": "actor", "role_name": "Attacker", "track_ids": [1]}]},
            "EXPORT_PARTICIPANT_COUNT",
        ),
        (
            {"participants": [{"role_key": "unknown", "role_name": "未知", "track_ids": [1, 2]}]},
            "EXPORT_PARTICIPANT_ROLE",
        ),
        ({"expected_behavior_version": 1}, "VERSION_CONFLICT"),
        ({"behavior_id": "OtherCustom"}, "VERSION_CONFLICT"),
    ],
)
def test_invalid_count_role_or_stale_version_never_creates_media(client, material, changes, code):
    publish_custom(client)
    project_id, input_id = registered(client, material)
    response = client.post(
        f"/api/v1/projects/{project_id}/clip-exports", json={**request_for(input_id), **changes}
    )
    assert response.status_code in {409, 422}
    assert response.json()["error_code"] == code
    assert not (data_root() / "exports" / project_id).exists()


@pytest.mark.parametrize(
    "changes",
    [
        {"start_frame": 0, "end_frame": 3},
        {"start_seconds": None},
        {"start_seconds": True},
        {"end_seconds": 0.1},
    ],
)
def test_export_rejects_mixed_incomplete_or_reversed_time_modes(client, material, changes):
    project_id, input_id = registered(client, material)
    response = client.post(
        f"/api/v1/projects/{project_id}/clip-exports", json={**request_for(input_id), **changes}
    )
    assert response.status_code == 422
    assert not (data_root() / "exports" / project_id).exists()


def test_custom_count_time_snapshot_survives_index_recovery_and_later_publish(client, material, monkeypatch):
    published = publish_custom(client)
    project_id, input_id = registered(client, material)
    real_audit = api_module.audit

    def fail_index(db, action, *args):
        if action == "export_unreviewed_material":
            raise sqlite3.OperationalError("controlled index failure")
        return real_audit(db, action, *args)

    monkeypatch.setattr(api_module, "audit", fail_index)
    failed = client.post(f"/api/v1/projects/{project_id}/clip-exports", json=request_for(input_id))
    assert failed.status_code == 409 and failed.json()["error_code"] == "EXPORT_INDEX_FAILED"
    saved = client.get(f"/api/v1/projects/{project_id}/clip-exports").json()[0]
    assert saved["behavior_snapshot"] == published
    assert saved["selection"]["requested"] == {"start": 0.21, "end": 1.17}
    changed = {**published["content"], "participant_count": {"min": 3, "max": 3}, "clip_duration_s": 2}
    assert (
        client.post("/api/v1/behavior/versions", json={"expected_version": 2, "content": changed}).status_code
        == 200
    )

    def never_recut(*args, **kwargs):
        pytest.fail("Recovering an existing export must not recut or use the new behavior version")

    monkeypatch.setattr(api_module, "build_bundle", never_recut)
    restored = client.post("/api/v1" + saved["recovery_url"])
    assert restored.status_code == 200
    restored = restored.json()
    assert restored["behavior_snapshot"] == published
    assert restored["selection"] == saved["selection"]
    assert restored["participant_count"] == saved["participant_count"]
    with zipfile.ZipFile(io.BytesIO(client.get("/api/v1" + restored["download_url"]).content)) as archive:
        assert json.loads(archive.read("metadata.json"))["behavior_snapshot"] == published


def test_id_only_selection_does_not_invent_directed_roles_or_change_definition(client, material):
    published = publish_custom(client)
    project_id, input_id = registered(client, material)
    body = request_for(input_id)
    del body["participants"]
    body["participant_track_ids"] = [2, 1]
    response = client.post(f"/api/v1/projects/{project_id}/clip-exports", json=body)
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["role_assignment_status"] == "unassigned"
    assert result["participant_count"]["selected_count"] == 2
    assert result["behavior_snapshot"] == published
    with zipfile.ZipFile(io.BytesIO(client.get("/api/v1" + result["download_url"]).content)) as archive:
        annotation = json.loads(archive.read("annotation.json"))
        metadata = json.loads(archive.read("metadata.json"))
    assert annotation["mouse_ids"] == [1, 2]
    assert annotation["participants"] == [
        {"role_key": "participant", "role_name": "Participant", "track_ids": [2, 1]}
    ]
    assert annotation["participants_status"] == "selected_ids_roles_unassigned"
    assert annotation["role_assignment_status"] == metadata["role_assignment_status"] == "unassigned"
    assert annotation["review_status"] == "unreviewed"


@pytest.mark.parametrize("ids", [[True], [1, 1], [0], [1.2], [1]])
def test_id_only_count_and_schema_cannot_bypass_existing_rules(client, material, ids):
    publish_custom(client)
    project_id, input_id = registered(client, material)
    body = request_for(input_id)
    del body["participants"]
    body["participant_track_ids"] = ids
    assert client.post(f"/api/v1/projects/{project_id}/clip-exports", json=body).status_code == 422
    assert not (data_root() / "exports" / project_id).exists()


def test_id_only_and_legacy_role_parameters_are_mutually_exclusive(client, material):
    project_id, input_id = registered(client, material)
    body = {**request_for(input_id), "participant_track_ids": [1, 2]}
    assert client.post(f"/api/v1/projects/{project_id}/clip-exports", json=body).status_code == 422

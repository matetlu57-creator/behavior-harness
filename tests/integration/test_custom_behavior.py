import copy

import pytest

from conftest import job_payload


def custom_definition(client):
    content = copy.deepcopy(client.get("/api/v1/bootstrap").json()["behavior"]["content"])
    content.update(
        behavior_id="CustomContact",
        display_name="自定义接触",
        definition="由用户定义的可见接触事件，仍待实验验证。",
        participant_count={"min": 2, "max": 2},
        clip_duration_s=1.25,
    )
    return content


@pytest.mark.parametrize(
    "changes",
    [
        {"participant_count": {"min": 0, "max": 2}},
        {"participant_count": {"min": True, "max": 2}},
        {"participant_count": {"min": 1.5, "max": 2}},
        {"participant_count": {"min": 3, "max": 2}},
        {"participant_count": {"min": None, "max": 2}},
        {"participant_count": {"min": 2, "max": 2, "human_confirmed": True}},
        {"clip_duration_s": -1},
        {"clip_duration_s": 0},
        {"clip_duration_s": True},
        {"context_before_s": -0.1},
        {"roles": [{"role_key": "a", "role_name": "A"}, {"role_key": "a", "role_name": "B"}]},
    ],
)
def test_invalid_custom_count_and_time_cannot_publish_or_mutate_history(client, changes):
    content = {**custom_definition(client), **changes}
    response = client.post("/api/v1/behavior/versions", json={"expected_version": 1, "content": content})
    assert response.status_code == 422, response.text
    assert client.get("/api/v1/bootstrap").json()["behavior"]["version"] == 1
    assert len(client.get("/api/v1/versions/behavior/default").json()) == 1


def test_custom_types_remain_selectable_and_job_count_time_snapshots_are_frozen(client, ready):
    first = custom_definition(client)
    published = client.post(
        "/api/v1/behavior/versions", json={"expected_version": 1, "content": first}
    ).json()
    assert published["version"] == 2
    job = client.post("/api/v1/jobs", json=job_payload(client, ready["id"])).json()
    second = {**first, "participant_count": {"min": 3, "max": None}, "clip_duration_s": 2}
    assert (
        client.post("/api/v1/behavior/versions", json={"expected_version": 2, "content": second}).status_code
        == 200
    )
    third = {**second, "behavior_id": "AnotherCustom", "display_name": "另一自定义行为"}
    assert (
        client.post("/api/v1/behavior/versions", json={"expected_version": 3, "content": third}).status_code
        == 200
    )
    saved = {
        item["content"]["behavior_id"]: item
        for item in client.get("/api/v1/bootstrap").json()["saved_behaviors"]
    }
    assert saved["CustomContact"]["content"] == second
    assert saved["CustomContact"]["version"] == 3
    assert saved["AnotherCustom"]["content"] == third
    frozen = client.get(f"/api/v1/jobs/{job['id']}").json()["snapshot"]["behavior"]
    assert frozen["version"] == 2 and frozen["content"] == first

import pytest

from conftest import job_payload
from mouse_harness.behavior_catalog import behavior_presets


EXPECTED = {
    "Attack": "攻击",
    "Grooming": "理毛",
    "Rearing": "站立",
    "Chasing": "追逐",
    "Huddling": "扎堆",
    "SocialAggregation": "社会聚集",
    "GroupDispersal": "群体分散",
    "GroupSynchronousMovement": "群体同步运动",
}


def test_catalog_browse_does_not_replace_saved_behavior_or_reviews(client):
    before = client.get("/api/v1/bootstrap").json()["behavior"]
    boot = client.get("/api/v1/bootstrap").json()
    presets = boot["behavior_presets"]
    assert {item["id"]: item["content"]["display_name"] for item in presets} == EXPECTED
    assert boot["behavior"] == before
    assert before["content"]["behavior_id"] == "Attack"
    assert len(client.get("/api/v1/versions/behavior/default").json()) == 1
    assert client.get("/api/v1/drafts/behavior/default").json() is None


@pytest.mark.parametrize("behavior_id", EXPECTED)
def test_catalog_definition_can_publish_through_existing_version_contract(client, behavior_id):
    preset = next(item for item in behavior_presets() if item["id"] == behavior_id)
    content = preset["content"]
    assert content["scope"] == "all_relevant_participants"
    assert content["min_duration_s"] is None and content["merge_gap_s"] is None
    assert content["definition_status"] in {
        "draft_requires_user_review",
        "example_requires_user_definition_review",
    }
    assert (
        content["required_evidence"]
        and content["exclusions"]
        and content["onset_rule"]
        and content["offset_rule"]
    )
    response = client.post("/api/v1/behavior/versions", json={"expected_version": 1, "content": content})
    assert response.status_code == 200
    assert response.json()["version"] == 2
    assert response.json()["content"] == content
    conflict = client.post("/api/v1/behavior/versions", json={"expected_version": 1, "content": content})
    assert conflict.status_code == 409
    assert client.get("/api/v1/versions/behavior/default").json()[-1]["content"]["behavior_id"] == "Attack"


def test_catalog_returns_fresh_values():
    first = behavior_presets()
    first[1]["content"]["required_evidence"].clear()
    first[1]["content"]["roles"].clear()
    second = behavior_presets()
    assert second[1]["content"]["required_evidence"]
    assert second[1]["content"]["roles"]


def test_switching_behavior_keeps_job_snapshot_and_draft_independent(client, ready):
    presets = {item["id"]: item["content"] for item in behavior_presets()}
    publish = client.post(
        "/api/v1/behavior/versions", json={"expected_version": 1, "content": presets["Grooming"]}
    )
    assert publish.status_code == 200
    job = client.post("/api/v1/jobs", json=job_payload(client, ready["id"])).json()
    assert job["snapshot"]["target_behavior_id"] == "Grooming"
    assert (
        client.post(
            "/api/v1/drafts/behavior/default", json={"expected_revision": 0, "content": presets["Rearing"]}
        ).status_code
        == 200
    )
    assert client.get("/api/v1/bootstrap").json()["behavior"]["content"]["behavior_id"] == "Grooming"
    assert (
        client.post(
            "/api/v1/behavior/versions", json={"expected_version": 2, "content": presets["Rearing"]}
        ).status_code
        == 200
    )
    frozen = client.get(f"/api/v1/jobs/{job['id']}").json()
    assert frozen["snapshot"]["behavior"]["content"] == presets["Grooming"]
    assert frozen["snapshot"]["behavior"]["version"] == 2

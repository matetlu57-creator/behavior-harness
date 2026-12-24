import copy

import pytest

from conftest import job_payload
from mouse_harness.behavior_catalog import behavior_presets
from mouse_harness.store import connect
from mouse_harness.worker import tick
from mouse_harness.prompting import render_prompt_preview
from mouse_harness.behavior_prompts import GUIDANCE


def test_published_preview_binds_real_definition_instead_of_placeholder_explanations(client):
    response = client.post(
        "/api/v1/prompts/preview", json={"stage_id": "30_behavior_detect", "source": "published"}
    )
    assert response.status_code == 200
    preview = response.json()
    behavior = client.get("/api/v1/bootstrap").json()["behavior"]
    assert behavior["content"]["definition"] in preview["text"]
    assert preview["behavior_version"] == behavior["version"]
    assert preview["provider_called"] is False
    assert preview["context_ready"] is False
    assert "{{behavior_definition_json}}" not in preview["text"]
    assert "攻击：动作—作用对象—反应的连续证据" in preview["text"]


def test_editor_preview_is_concrete_read_only_and_different_from_published(client, monkeypatch):
    import httpx

    def no_provider(*args, **kwargs):
        pytest.fail("A prompt preview must never create a provider client")

    monkeypatch.setattr(httpx, "Client", no_provider)
    boot = client.get("/api/v1/bootstrap").json()
    definition = copy.deepcopy(
        next(item["content"] for item in boot["behavior_presets"] if item["id"] == "Grooming")
    )
    definition["participant_count"] = {"min": 3, "max": 4}
    definition["definition"] = "编辑中的特殊定义，不是已发布配置。"
    definition["behavior_prompts"]["detect"] = "本实验的用户专用判定说明。"
    template = next(item["content"] for item in boot["prompts"] if item["entity_id"] == "30_behavior_detect")
    response = client.post(
        "/api/v1/prompts/preview",
        json={
            "stage_id": "30_behavior_detect",
            "source": "editor",
            "template": template,
            "behavior": definition,
        },
    )
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["source"] == "editor" and result["behavior_version"] is None
    assert "3–4" in result["text"] and definition["definition"] in result["text"]
    assert "本实验的用户专用判定说明。" in result["text"]
    assert client.get("/api/v1/bootstrap").json()["behavior"] == boot["behavior"]
    assert client.get("/api/v1/drafts/behavior/default").json() is None
    with connect() as db:
        assert db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0
    published = client.post(
        "/api/v1/prompts/preview", json={"stage_id": "30_behavior_detect", "source": "published"}
    ).json()
    assert "编辑中的特殊定义" not in published["text"]
    assert published["behavior_id"] == "Attack"


def test_new_jobs_freeze_specific_instructions_and_hashes_without_calling_models(client, ready):
    definition = next(item["content"] for item in behavior_presets() if item["id"] == "Grooming")
    first = client.post(
        "/api/v1/behavior/versions", json={"expected_version": 1, "content": definition}
    ).json()
    preview = client.post(
        "/api/v1/prompts/preview", json={"stage_id": "30_behavior_detect", "source": "published"}
    ).json()
    job = client.post("/api/v1/jobs", json=job_payload(client, ready["id"])).json()
    frozen = job["snapshot"]["prompt_composition"]
    assert frozen["behavior_prompts"] == definition["behavior_prompts"]
    assert frozen["behavior_version"] == first["version"]
    assert frozen["stages"][0]["sha256"] == preview["sha256"]
    assert frozen["provider_called"] is frozen["context_ready"] is False
    definition["behavior_prompts"]["detect"] = "后来修改的说明"
    assert (
        client.post(
            "/api/v1/behavior/versions", json={"expected_version": 2, "content": definition}
        ).status_code
        == 200
    )
    assert client.get(f"/api/v1/jobs/{job['id']}").json()["snapshot"]["prompt_composition"] == frozen
    for _ in range(6):
        assert tick()
    result = client.get(f"/api/v1/jobs/{job['id']}").json()
    assert result["state"] == "completed_mock" and result["events"] == [] and result["actual_usd"] == 0
    logs = client.get(f"/api/v1/jobs/{job['id']}/events").json()
    assert any("Grooming 专用提示词" in row["message"] and "未发送模型请求" in row["message"] for row in logs)


@pytest.mark.parametrize(
    "changes",
    [
        {"behavior_prompts": {"detect": "", "refine": "精查"}},
        {"behavior_prompts": {"detect": "判定"}},
        {"behavior_prompts": {"detect": "判定", "refine": "精查", "extra": "未知"}},
        {"behavior_prompts": {"detect": "A" * 12001, "refine": "精查"}},
    ],
)
def test_invalid_behavior_specific_instructions_cannot_publish(client, changes):
    definition = client.get("/api/v1/bootstrap").json()["behavior"]["content"]
    response = client.post(
        "/api/v1/behavior/versions", json={"expected_version": 1, "content": {**definition, **changes}}
    )
    assert response.status_code == 422
    assert client.get("/api/v1/bootstrap").json()["behavior"]["version"] == 1


@pytest.mark.parametrize(
    "payload",
    [
        {"stage_id": "30_behavior_detect", "source": "editor"},
        {"stage_id": "30_behavior_detect", "source": "published", "template": "混入草稿"},
        {"stage_id": "unknown", "source": "published"},
    ],
)
def test_preview_rejects_incomplete_or_mixed_sources(client, payload):
    assert client.post("/api/v1/prompts/preview", json=payload).status_code in {404, 422}


def test_frozen_legacy_prompt_plan_reconstructs_hashes_even_after_defaults_change(client, ready, monkeypatch):
    job = client.post("/api/v1/jobs", json=job_payload(client, ready["id"])).json()
    snapshot = job["snapshot"]
    plan = snapshot["prompt_composition"]
    assert "behavior_prompts" not in snapshot["behavior"]["content"]
    monkeypatch.setitem(GUIDANCE["Attack"], "detect", "将来另一版系统建议，不应改写旧任务")
    content = {**snapshot["behavior"]["content"], "behavior_prompts": plan["behavior_prompts"]}
    prompts = {item["entity_id"]: item for item in snapshot["prompts"]}
    for stage in plan["stages"]:
        rebuilt = render_prompt_preview(
            stage["stage_id"],
            prompts[stage["stage_id"]]["content"],
            content,
            system_template=prompts["00_system"]["content"],
            behavior_version=snapshot["behavior"]["version"],
        )
        assert rebuilt["sha256"] == stage["sha256"]
    assert client.get(f"/api/v1/jobs/{job['id']}").json()["snapshot"] == snapshot

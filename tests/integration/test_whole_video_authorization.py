import copy
import json

import pytest

from test_explicit_unknown_retest import old_unknown
from test_langgraph_workflow import offline as offline, no_network as no_network
from test_real_behavior_graph import PaidFake
from mouse_harness.behavior_test import register_prepared, run_authorized
from mouse_harness.domain import DomainError
from mouse_harness.graph_planning import apply_prompt_profile
from mouse_harness.graph_runtime import trace
from mouse_harness.store import connect, uid
from mouse_harness.workflow_prompts import digest


@pytest.mark.parametrize("completion", [False, True])
def test_whole_independent_reanalysis_requires_new_exact_consent_and_keeps_old_unknown(
    client, offline, tmp_path, monkeypatch, completion
):
    old, call, snap, preview, scope = old_unknown(client, offline, tmp_path, monkeypatch)
    folder = tmp_path / "whole"
    folder.mkdir()
    preview = copy.deepcopy(preview)
    config = preview["graph_config"]
    config["content"].update(evidence_mode="whole_video_v1", clip_overlap_policy="same_behavior_shared_id_v1")
    if completion:
        config["content"]["execution_policy"] = "completion_driven_v1"
    config["content"]["limits"].update(calls_per_chunk=4, model_read_timeout_seconds=600)
    config["sha256"] = digest(config["content"])
    plan = preview["plan"]
    plan["id"] = uid()
    report = json.loads((tmp_path / "old/input_report.json").read_text(encoding="utf-8"))
    plan.update(end_frame=report["frame_count"], source_end_seconds=report["frame_count"] / plan["fps"])
    preview["prepared_evidence"]["frames"] = report["frame_count"]
    scope["range_seconds"] = [0, plan["source_end_seconds"]]
    plan["workflow"]["limits"] = copy.deepcopy(config["content"]["limits"])
    apply_prompt_profile(plan, config["content"], config["revision"])
    ack = {
        "authorization_kind": "whole_video_agentic_v1",
        "run_id": call["run_id"],
        "call_id": call["id"],
        "request_sha256": json.loads(call["record"])["request_sha256"],
        "source_video_sha256": plan["source_video_sha256"],
        "new_plan_id": plan["id"],
        "allowed_start_frame": 0,
        "allowed_end_frame": plan["end_frame"],
        "provider_profile": plan["provider_profile"],
        "evidence_sha256": preview["prepared_evidence"]["sha256"],
        "graph_sha256": config["sha256"],
        "model_transport": plan["model_transport"],
        "clip_overlap_policy": plan["clip_overlap_policy"],
        "max_output_tokens": 65536,
        "per_plan_generation_cap": None if completion else 4,
        "read_timeout_seconds": 600,
        "budget_usd": None,
        "duplicate_charge_risk_accepted": True,
        "user_authorization": "TEST_ONLY new whole-video consent",
    }
    scope.update(
        max_generation_calls=plan["max_generation_calls"],
        graph_sha256=config["sha256"],
        provider_profile=plan["provider_profile"],
    )
    if completion:
        scope["execution_policy"] = ack["execution_policy"] = "completion_driven_v1"
    for key in (
        "evidence_mode",
        "model_transport",
        "max_output_tokens",
        "clip_overlap_policy",
        "export_set_id",
    ):
        scope[key] = plan[key]
    (folder / "input_report.json").write_bytes((tmp_path / "old/input_report.json").read_bytes())
    for wrong in (
        None,
        {**ack, "authorization_kind": "old_static_approval"},
        {**ack, "evidence_sha256": "0" * 64},
    ):
        plan.pop("acknowledged_unknown_call", None)
        scope.pop("acknowledged_unknown_call", None)
        if wrong:
            plan["acknowledged_unknown_call"] = scope["acknowledged_unknown_call"] = wrong
        (folder / "plan.preview.json").write_text(json.dumps(preview), encoding="utf-8")
        with pytest.raises(DomainError):
            register_prepared(folder, offline[0]["id"], authorization_scope=scope)
    plan["acknowledged_unknown_call"] = scope["acknowledged_unknown_call"] = ack
    (folder / "plan.preview.json").write_text(json.dumps(preview), encoding="utf-8")
    run = register_prepared(folder, offline[0]["id"], authorization_scope=scope)
    run_authorized(**run, provider_factory=PaidFake)
    assert trace(run["run_id"])["state"] == "awaiting_confirmation"
    with connect() as db:
        assert dict(db.execute("SELECT * FROM harness_calls WHERE id=?", (call["id"],)).fetchone()) == call
        assert (
            db.execute("SELECT state FROM analysis_runs WHERE id=?", (old["run_id"],)).fetchone()[0]
            == "outcome_unknown"
        )

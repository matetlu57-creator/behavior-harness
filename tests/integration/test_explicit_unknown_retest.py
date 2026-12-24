"""Explicit duplicate-charge consent authorizes only bound new plans, never old retries."""

import copy
import json

import pytest

from test_real_behavior_graph import PaidFake, prepared, no_network as no_network, offline as offline
from mouse_harness.behavior_test import register_prepared, run_authorized
from mouse_harness.domain import DomainError
from mouse_harness.graph_runtime import trace
from mouse_harness.store import connect, uid


def old_unknown(client, offline, root, monkeypatch):
    folder = root / "old"
    folder.mkdir()
    run = prepared(client, offline, folder, monkeypatch)
    monkeypatch.setattr(PaidFake, "fail", True)
    run_authorized(**run, provider_factory=PaidFake)
    with connect() as db:
        call = dict(
            db.execute(
                "SELECT * FROM harness_calls WHERE run_id=? AND stage='behavior_detect'", (run["run_id"],)
            ).fetchone()
        )
        snap = json.loads(
            db.execute("SELECT snapshot FROM analysis_runs WHERE id=?", (run["run_id"],)).fetchone()[0]
        )
    monkeypatch.setattr(PaidFake, "fail", False)
    preview = json.loads((folder / "plan.preview.json").read_text())
    return run, call, snap, preview, json.loads((folder / "authorization_scope.json").read_text())


def proposed(root, original, scope, call, *, name="new"):
    folder = root / name
    folder.mkdir()
    preview, scope = copy.deepcopy(original), copy.deepcopy(scope)
    plan = preview["plan"]
    plan["id"] = uid()
    plan["provider_profile"]["media_processing"] = "STATIC"
    plan.update(sampling_fps=8, preflight_sampling_fps=8, max_generation_calls=3)
    plan["workflow"]["limits"].update(calls_per_chunk=3, model_read_timeout_seconds=600)
    ack = {
        "call_id": call["id"],
        "run_id": call["run_id"],
        "request_sha256": json.loads(call["record"])["request_sha256"],
        "source_video_sha256": plan["source_video_sha256"],
        "new_plan_id": plan["id"],
        "allowed_start_frame": plan["start_frame"],
        "allowed_end_frame": plan["end_frame"],
        "provider_profile": copy.deepcopy(plan["provider_profile"]),
        "sampling_fps": 8,
        "per_plan_generation_cap": 3,
        "read_timeout_seconds": 600,
        "budget_usd": None,
        "duplicate_charge_risk_accepted": True,
        "user_authorization": "TEST_ONLY explicit independent STATIC reanalysis, duplicate charge risk accepted",
    }
    plan["acknowledged_unknown_call"] = ack
    scope.update(
        max_generation_calls=3,
        provider_profile=copy.deepcopy(plan["provider_profile"]),
        acknowledged_unknown_call=copy.deepcopy(ack),
    )
    (folder / "plan.preview.json").write_text(json.dumps(preview), encoding="utf-8")
    (folder / "input_report.json").write_text((root / "old/input_report.json").read_text(), encoding="utf-8")
    return folder, preview, scope


def test_explicit_acknowledgement_preserves_old_unknown_and_is_not_replayable(
    client, offline, tmp_path, monkeypatch
):
    old, call, snapshot, original, scope = old_unknown(client, offline, tmp_path, monkeypatch)
    folder, preview, scope = proposed(tmp_path, original, scope, call)
    run = register_prepared(folder, offline[0]["id"], authorization_scope=scope)
    with pytest.raises(DomainError, match="已使用"):
        register_prepared(folder, offline[0]["id"], authorization_scope=scope)
    run_authorized(**run, provider_factory=PaidFake)
    assert trace(run["run_id"])["state"] == "awaiting_confirmation"
    with connect() as db:
        assert dict(db.execute("SELECT * FROM harness_calls WHERE id=?", (call["id"],)).fetchone()) == call
        prior = db.execute(
            "SELECT state,cost_usd,reserved_usd FROM analysis_runs WHERE id=?", (old["run_id"],)
        ).fetchone()
        assert prior["state"] == "outcome_unknown" and prior["cost_usd"] is None and prior["reserved_usd"] > 0
    unapproved, content, unapproved_scope = proposed(tmp_path, original, scope, call, name="unapproved")
    del content["plan"]["acknowledged_unknown_call"]
    del unapproved_scope["acknowledged_unknown_call"]
    (unapproved / "plan.preview.json").write_text(json.dumps(content), encoding="utf-8")
    with pytest.raises(DomainError, match="未知请求"):
        register_prepared(unapproved, offline[0]["id"], authorization_scope=unapproved_scope)


def test_mismatched_permission_or_execution_is_rejected_before_provider(
    client, offline, tmp_path, monkeypatch
):
    old, call, snapshot, original, scope = old_unknown(client, offline, tmp_path, monkeypatch)
    folder, preview, scope = proposed(tmp_path, original, scope, call)
    for field, value in [
        ("call_id", "0" * 32),
        ("run_id", "0" * 32),
        ("request_sha256", "0" * 64),
        ("source_video_sha256", "0" * 64),
        ("new_plan_id", "0" * 32),
        ("allowed_start_frame", 1),
        ("allowed_end_frame", 11),
        ("sampling_fps", 4),
        ("read_timeout_seconds", 300),
        ("duplicate_charge_risk_accepted", False),
    ]:
        changed, authorization = copy.deepcopy(preview), copy.deepcopy(scope)
        changed["plan"]["acknowledged_unknown_call"][field] = value
        authorization["acknowledged_unknown_call"][field] = value
        (folder / "plan.preview.json").write_text(json.dumps(changed), encoding="utf-8")
        with pytest.raises(DomainError, match="许可"):
            register_prepared(folder, offline[0]["id"], authorization_scope=authorization)
    assert PaidFake.entered == PaidFake.generated == 1


def test_new_unknown_is_not_covered_by_old_permission(client, offline, tmp_path, monkeypatch):
    old, call, snapshot, original, scope = old_unknown(client, offline, tmp_path, monkeypatch)
    folder, preview, scope = proposed(tmp_path, original, scope, call)
    run = register_prepared(folder, offline[0]["id"], authorization_scope=scope)
    monkeypatch.setattr(PaidFake, "fail", True)
    run_authorized(**run, provider_factory=PaidFake)
    assert trace(run["run_id"])["state"] == "outcome_unknown"
    later, content, later_scope = proposed(tmp_path, original, scope, call, name="later")
    with pytest.raises(DomainError, match="未知请求"):
        register_prepared(later, offline[0]["id"], authorization_scope=later_scope)


def test_new_unknown_between_registration_and_dispatch_blocks_generation(
    client, offline, tmp_path, monkeypatch
):
    old, call, snapshot, original, scope = old_unknown(client, offline, tmp_path, monkeypatch)
    folder, preview, scope = proposed(tmp_path, original, scope, call)
    run = register_prepared(folder, offline[0]["id"], authorization_scope=scope)

    def count_with_new_unknown(self, payload, *, baseline_fps):
        with connect() as db:
            extra = dict(call)
            extra.update(id=uid(), ordinal=20)
            columns = ",".join(extra)
            placeholders = ",".join("?" for _ in extra)
            db.execute(f"INSERT INTO harness_calls({columns}) VALUES({placeholders})", tuple(extra.values()))
        return 1000

    monkeypatch.setattr(PaidFake, "count", count_with_new_unknown)
    run_authorized(**run, provider_factory=PaidFake)
    assert PaidFake.generated == 1  # Only the original unknown; no new generate request.
    with connect() as db:
        current = db.execute("SELECT reserved_usd FROM analysis_runs WHERE id=?", (run["run_id"],)).fetchone()
        assert current["reserved_usd"] == 0
        assert not db.execute(
            "SELECT 1 FROM harness_calls WHERE run_id=? AND json_extract(record,'$.dispatch_started')=1",
            (run["run_id"],),
        ).fetchone()


def test_reused_upload_requires_same_original_call_uri_and_sha(client, offline, tmp_path, monkeypatch):
    old, call, snapshot, original, scope = old_unknown(client, offline, tmp_path, monkeypatch)
    folder, preview, scope = proposed(tmp_path, original, scope, call)
    with connect() as db:
        uploaded = dict(
            db.execute(
                "SELECT * FROM harness_calls WHERE run_id=? AND stage='evidence_upload'", (old["run_id"],)
            ).fetchone()
        )
    upload_record = json.loads(uploaded["record"])
    reuse = {"call_id": uploaded["id"], "run_id": old["run_id"], "uri": upload_record["file_uri"]}
    preview["prepared_evidence"]["cloud_reuse"] = reuse
    scope["cloud_reuse"] = copy.deepcopy(reuse)
    for key, value in [
        ("call_id", "0" * 32),
        ("run_id", "0" * 32),
        ("uri", "gs://not-the-original/object.mp4"),
    ]:
        bad, authorization = copy.deepcopy(preview), copy.deepcopy(scope)
        bad["prepared_evidence"]["cloud_reuse"][key] = value
        authorization["cloud_reuse"][key] = value
        (folder / "plan.preview.json").write_text(json.dumps(bad), encoding="utf-8")
        with pytest.raises(DomainError, match="复用证据"):
            register_prepared(folder, offline[0]["id"], authorization_scope=authorization)
    bad, authorization = copy.deepcopy(preview), copy.deepcopy(scope)
    bad["prepared_evidence"]["sha256"] = "0" * 64
    authorization["evidence_sha256"] = "0" * 64
    (folder / "plan.preview.json").write_text(json.dumps(bad), encoding="utf-8")
    with pytest.raises(DomainError, match="复用证据"):
        register_prepared(folder, offline[0]["id"], authorization_scope=authorization)
    (folder / "plan.preview.json").write_text(json.dumps(preview), encoding="utf-8")
    run = register_prepared(folder, offline[0]["id"], authorization_scope=scope)

    def no_upload(*args):
        raise AssertionError("No duplicate upload is permitted in this reuse case")

    monkeypatch.setattr(PaidFake, "upload", no_upload)
    monkeypatch.setattr(
        PaidFake,
        "verify_existing_upload",
        lambda self, path, uri: {"uri": uri, "generation": "1"},
        raising=False,
    )
    run_authorized(**run, provider_factory=PaidFake)
    assert trace(run["run_id"])["state"] == "awaiting_confirmation"
    with connect() as db:
        r = db.execute(
            "SELECT record FROM harness_calls WHERE run_id=? AND stage='evidence_reuse'", (run["run_id"],)
        ).fetchone()
        assert json.loads(r["record"])["new_upload_dispatched"] is False

"""Argon uses a separately bound plan; prior unknown requests and reserves stay intact."""

import copy
import json
from pathlib import Path

import pytest

from test_langgraph_workflow import offline as offline, no_network as no_network
from test_real_behavior_graph import PaidFake, prepared
from mouse_harness.behavior_test import register_prepared, run_authorized, token_receipt
from mouse_harness.conversation_store import overlapping_unknown_calls, unresolved_scope
from mouse_harness.delivery import ready_run_archive
from mouse_harness.domain import DomainError
from mouse_harness.gcs_transport import TransportError
from mouse_harness.offline_fixture import OfflineProvider
from mouse_harness.store import connect, encode, now, uid


class ArgonFixture(PaidFake):
    calls = 0
    unknown_at = None

    def generate(self, payload):
        type(self).calls += 1
        assert payload["generationConfig"]["thinkingConfig"] == {"thinkingLevel": "MEDIUM"}
        with connect() as db:
            call = db.execute(
                "SELECT reserved_usd,cost_usd FROM harness_calls ORDER BY rowid DESC LIMIT 1"
            ).fetchone()
        assert call["reserved_usd"] > 0 and call["cost_usd"] is None
        if self.calls == self.unknown_at:
            raise TransportError("incomplete_model_stream_no_retry")
        body = OfflineProvider.generate(self, payload)
        body["usageMetadata"] = {
            "promptTokenCount": 1000,
            "candidatesTokenCount": 100,
            "thoughtsTokenCount": 25,
            "toolUsePromptTokenCount": 50,
            "cachedContentTokenCount": 200,
            "totalTokenCount": 1175,
        }
        return body


def proposal_with_old_locks(client, offline, tmp_path, monkeypatch):
    old_root, new_root = tmp_path / "old", tmp_path / "argon"
    old_root.mkdir()
    new_root.mkdir()
    old = prepared(client, offline, old_root, monkeypatch, shared=True)
    monkeypatch.setattr(PaidFake, "fail", True)
    run_authorized(**old, provider_factory=PaidFake)
    # A second, independent older ledger lock exercises both ledgers.
    with connect() as db:
        call = dict(
            db.execute(
                "SELECT * FROM harness_calls WHERE run_id=? AND state='generation_dispatched'",
                (old["run_id"],),
            ).fetchone()
        )
        detail = json.loads(call["record"])
        detail["chunk"] = {**detail["chunk"], "start_frame": 3, "end_frame": 9}
        db.execute(
            "INSERT INTO analysis_attempts VALUES(?,?,?,?,?,?,?,?,?)",
            (uid(), old["run_id"], 0, "generation_dispatched", encode(detail), 0.25, None, now(), now()),
        )
        old_calls = {
            table: [
                dict(r)
                for r in db.execute(f"SELECT * FROM {table} WHERE run_id=? ORDER BY rowid", (old["run_id"],))
            ]
            for table in ("harness_calls", "analysis_attempts")
        }
    monkeypatch.setattr(PaidFake, "fail", False)
    # The global scope guard rightly prevents a new plan until all old locks are described.
    preview = json.loads((old_root / "plan.preview.json").read_text(encoding="utf-8"))
    from mouse_harness.graph_planning import apply_prompt_profile
    from mouse_harness.graph_store import save_config
    from mouse_harness.workflow_prompts import digest

    config = copy.deepcopy(preview["graph_config"])
    config["content"]["model_prompting"]["base_model"] = "gemini-4-argon"
    config = save_config(config["revision"], config["content"])
    preview["graph_config"] = config
    plan = preview["plan"]
    plan["id"] = uid()
    apply_prompt_profile(plan, config["content"], config["revision"])
    with connect() as db:
        locks = overlapping_unknown_calls(db, plan)
    plan["acknowledged_unknown_calls"] = [
        {
            **lock,
            "authorization_kind": "independent_model_switch_v1",
            "new_plan_id": plan["id"],
            "allowed_model": "gemini-4-argon",
            "allowed_start_frame": plan["start_frame"],
            "allowed_end_frame": plan["end_frame"],
            "graph_sha256": config["sha256"],
            "evidence_sha256": preview["prepared_evidence"]["sha256"],
            "old_request_not_resent": True,
            "user_authorization": "TEST_ONLY user authorized independent Argon reanalysis, old requests remain unknown",
        }
        for lock in locks
    ]
    scope = json.loads((old_root / "authorization_scope.json").read_text(encoding="utf-8"))
    scope.update(
        provider_profile=plan["provider_profile"],
        graph_sha256=digest(config["content"]),
        acknowledged_unknown_calls=copy.deepcopy(plan["acknowledged_unknown_calls"]),
    )
    (new_root / "plan.preview.json").write_text(encode(preview), encoding="utf-8")
    (new_root / "input_report.json").write_bytes((old_root / "input_report.json").read_bytes())
    return new_root, preview, scope, old, old_calls


def test_argon_new_plan_preserves_both_unknown_ledgers_and_exports_actual_model(
    client, offline, tmp_path, monkeypatch
):
    root, preview, scope, old, old_calls = proposal_with_old_locks(client, offline, tmp_path, monkeypatch)
    monkeypatch.setattr(ArgonFixture, "calls", 0)
    run = register_prepared(root, offline[0]["id"], authorization_scope=scope)
    with pytest.raises(DomainError, match="已使用"):
        register_prepared(root, offline[0]["id"], authorization_scope=scope)
    run_authorized(**run, provider_factory=ArgonFixture)
    with connect() as db:
        result = dict(db.execute("SELECT * FROM analysis_runs WHERE id=?", (run["run_id"],)).fetchone())
        snapshot = json.loads(result["snapshot"])
        for table, rows in old_calls.items():
            assert [
                dict(r)
                for r in db.execute(f"SELECT * FROM {table} WHERE run_id=? ORDER BY rowid", (old["run_id"],))
            ] == rows
        outputs = [
            json.loads(r[0])
            for r in db.execute("SELECT draft FROM dataset_outputs WHERE run_id=?", (run["run_id"],))
        ]
    assert result["state"] == "awaiting_confirmation", json.loads(result["record"])
    assert snapshot["pricing"]["model"] == "gemini-4-argon"
    assert snapshot["pricing"]["input_per_million_usd"] == 4
    assert snapshot["plan"]["system_prompts"]["base_model"] == "gemini-4-argon"
    assert len(outputs) == 8 and ready_run_archive(run["run_id"])["sample_count"] == 8
    for output in outputs:
        metadata = json.loads((Path(output["path"]) / "metadata.json").read_text(encoding="utf-8"))
        assert metadata["provenance"]["analysis_provenance"]["model"] == "gemini-4-argon"
    usage = token_receipt(run["run_id"])
    assert len(usage["calls"]) == ArgonFixture.calls == 8
    assert usage["estimated_cost_usd"] == pytest.approx(8 * ((1000 + 50) * 4 + (100 + 25) * 20) / 1e6)
    assert usage["outstanding_reserved_usd"] == 0


@pytest.mark.parametrize(
    "mutation",
    [
        "omit_lock",
        "extra_lock",
        "wrong_request",
        "wrong_table",
        "wrong_model",
        "wrong_graph",
        "wrong_scope",
        "no_user_text",
    ],
)
def test_model_switch_requires_exact_scope_model_and_every_old_lock(
    client, offline, tmp_path, monkeypatch, mutation
):
    root, preview, scope, old, old_calls = proposal_with_old_locks(client, offline, tmp_path, monkeypatch)
    acks = preview["plan"]["acknowledged_unknown_calls"]
    if mutation == "omit_lock":
        acks.pop()
    elif mutation == "extra_lock":
        acks.append({**acks[0], "call_id": "0" * 32})
    else:
        key, value = {
            "wrong_request": ("request_sha256", "0" * 64),
            "wrong_table": ("table", "other"),
            "wrong_model": ("allowed_model", "gemini-3.8-flash"),
            "wrong_graph": ("graph_sha256", "0" * 64),
            "wrong_scope": ("allowed_end_frame", 12),
            "no_user_text": ("user_authorization", ""),
        }[mutation]
        acks[0][key] = value
    scope["acknowledged_unknown_calls"] = copy.deepcopy(acks)
    (root / "plan.preview.json").write_text(encode(preview), encoding="utf-8")
    with pytest.raises(DomainError) as exc:
        register_prepared(root, offline[0]["id"], authorization_scope=scope)
    assert exc.value.code == "UNKNOWN_RETEST_AUTHORIZATION_INVALID"


def test_new_argon_unknown_is_not_covered_by_flash_model_switch_ack(client, offline, tmp_path, monkeypatch):
    root, preview, scope, old, old_calls = proposal_with_old_locks(client, offline, tmp_path, monkeypatch)
    monkeypatch.setattr(ArgonFixture, "calls", 0)
    monkeypatch.setattr(ArgonFixture, "unknown_at", 2)
    run = register_prepared(root, offline[0]["id"], authorization_scope=scope)
    run_authorized(**run, provider_factory=ArgonFixture)
    with connect() as db:
        row = db.execute("SELECT state FROM analysis_runs WHERE id=?", (run["run_id"],)).fetchone()
        assert row["state"] == "outcome_unknown"
        assert unresolved_scope(db, preview["plan"]) == run["run_id"]
    assert ArgonFixture.calls == 2 and token_receipt(run["run_id"])["outstanding_reserved_usd"] > 0


@pytest.mark.parametrize("mutation", ["flash_pack", "pack_body", "flash_config"])
def test_argon_cannot_use_stale_flash_or_unbound_model_prompt_pack(
    client, offline, tmp_path, monkeypatch, mutation
):
    from mouse_harness.graph_definition import prompt_pack
    from mouse_harness.workflow_prompts import digest

    root, preview, scope, old, old_calls = proposal_with_old_locks(client, offline, tmp_path, monkeypatch)
    if mutation == "flash_pack":
        source = copy.deepcopy(preview["graph_config"]["content"])
        source["model_prompting"]["base_model"] = "gemini-3.8-flash"
        preview["plan"]["system_prompts"] = prompt_pack(source, preview["graph_config"]["revision"])
    elif mutation == "pack_body":
        pack = preview["plan"]["system_prompts"]
        pack["system"] += " An unbound edited instruction."
        pack["sha256"] = digest({k: v for k, v in pack.items() if k != "sha256"})
    else:
        config = preview["graph_config"]
        config["content"]["model_prompting"]["base_model"] = "gemini-3.8-flash"
        config["sha256"] = digest(config["content"])
        scope["graph_sha256"] = config["sha256"]
        for ack in preview["plan"]["acknowledged_unknown_calls"]:
            ack["graph_sha256"] = config["sha256"]
        scope["acknowledged_unknown_calls"] = copy.deepcopy(preview["plan"]["acknowledged_unknown_calls"])
    (root / "plan.preview.json").write_text(encode(preview), encoding="utf-8")
    with pytest.raises(DomainError) as exc:
        register_prepared(root, offline[0]["id"], authorization_scope=scope)
    assert exc.value.code == "MODEL_PROMPT_BINDING_INVALID"

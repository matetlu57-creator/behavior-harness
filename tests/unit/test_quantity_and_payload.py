"""Unit tests for quantity target (>=50), manifest audits, immutable snapshots, and strict payload."""

import copy
import hashlib
import json
import zipfile

from mouse_harness.conversation_intent import make_plan, parse_intent
from mouse_harness.delivery import _manifest_data
from mouse_harness.graph_api import Publish
from mouse_harness.graph_definition import validate
from mouse_harness.output_review import audit_scope
from mouse_harness.store import connect, encode, initialize
from mouse_harness.visual_prompt_profiles import presets
from mouse_harness.workflow_context import build_stage_payload
from mouse_harness.workflow_prompts import digest
from scripts.generate_revision_29_payload import build_revision_29_payload


def _make_hex_id(seed: str) -> str:
    return hashlib.md5(seed.encode("utf-8")).hexdigest()


def _setup_isolated_run(tmp_path, count, target_count=50, behavior="Attack", rejected_indices=None):
    """Helper to create fully consistent SQLite schema and output fixtures in tmp_path."""
    rejected_indices = set(rejected_indices or [])
    seed = f"{count}_{target_count}_{behavior}_{list(rejected_indices)}"
    run_id = _make_hex_id(seed)
    conversation_id = f"conv_{run_id}"[:32]

    source_video_sha256 = "1" * 64
    prompts = {"system": "sys instruction", "stages": {}}
    prompts["sha256"] = digest(prompts)

    plan = {
        "id": f"plan_{run_id}"[:32],
        "delivery_policy": "gemini_tools_archive_v1",
        "source_video_sha256": source_video_sha256,
        "start_frame": 0,
        "end_frame": 1000000,
        "chunks": [{"index": 0}],
        "system_prompts": prompts,
    }
    if target_count is not None:
        plan["target_event_count"] = target_count

    snapshot = {
        "run_id": run_id,
        "graph_digest": "a" * 64,
        "plan": plan,
        "graph_config": {"nodes": [{"id": "output_audit", "type": "output_audit"}]},
        "input_report": {"files": []},
    }

    bundle_dir = tmp_path / "dataset_drafts" / run_id
    bundle_dir.mkdir(parents=True, exist_ok=True)

    output_ids = [f"out_{run_id[:8]}_{i}" for i in range(count)]
    with connect() as db:
        db.execute(
            "INSERT OR REPLACE INTO projects (id, name, mode, created_at) VALUES ('p1', 'test', 'mock', '2026-01-01')"
        )
        db.execute(
            "INSERT OR REPLACE INTO conversations (id, project_id, title, created_at, updated_at) VALUES (?, 'p1', 'title', '2026-01-01', '2026-01-01')",
            (conversation_id,),
        )
        db.execute(
            "INSERT OR REPLACE INTO conversation_plans (id, conversation_id, content, created_at) VALUES (?, ?, '{}', '2026-01-01')",
            (plan["id"], conversation_id),
        )
        db.execute(
            "INSERT OR REPLACE INTO analysis_runs (id, conversation_id, plan_id, request_id, state, record, snapshot, reserved_usd, created_at, updated_at) "
            "VALUES (?, ?, ?, 'r1', 'validating', '{}', ?, 0, '2026-01-01', '2026-01-01')",
            (run_id, conversation_id, plan["id"], encode(snapshot)),
        )
        db.execute(
            "INSERT OR REPLACE INTO harness_checkpoints (id, run_id, chunk_no, stage, state, record, created_at) "
            "VALUES (?, ?, 0, 'output_audit', 'validated', ?, '2026-01-01')",
            (f"chk_{run_id}"[:32], run_id, encode({"outputs": output_ids})),
        )

        for idx, out_id in enumerate(output_ids):
            clip_dir = bundle_dir / out_id
            clip_dir.mkdir(parents=True, exist_ok=True)

            s_frame = idx * 100
            e_frame = s_frame + 60
            annotation_data = {
                "behavior": behavior,
                "requires_review": True,
                "participants": [
                    {"role_key": f"role_{'1' * 32}", "role_name": "Attacker", "track_ids": ["1"]}
                ]
                if behavior == "Attack"
                else [],
                "mouse_ids": ["1", "2"] if behavior in ("Attack", "Chasing") else ["1"],
                "start_seconds": s_frame / 30.0,
                "end_seconds": e_frame / 30.0,
            }
            metadata_data = {
                "source": {
                    "video_sha256": source_video_sha256,
                    "start_frame": s_frame,
                    "end_frame": e_frame,
                    "fps": 30.0,
                },
                "roles": {"1": "Attacker", "2": "Attacked"} if behavior == "Attack" else {},
                "provenance": {
                    "input_files": [{"path": "video.mp4", "sha256": source_video_sha256}],
                    "input_frame_range": {"start": s_frame, "end": e_frame},
                },
            }

            files = {
                "clip.mp4": b"video_bytes",
                "tracks.json": b"{}",
                "metadata.json": json.dumps(metadata_data).encode("utf-8"),
                "annotation.json": json.dumps(annotation_data).encode("utf-8"),
            }

            hashes = {}
            for fname, content_bytes in files.items():
                p = clip_dir / fname
                p.write_bytes(content_bytes)
                hashes[fname] = hashlib.sha256(content_bytes).hexdigest()

            # Create real zip archive
            zip_path = bundle_dir / f"{out_id}.zip"
            with zipfile.ZipFile(zip_path, "w") as zf:
                for fname, content_bytes in files.items():
                    zf.writestr(fname, content_bytes)
            archive_sha256 = hashlib.sha256(zip_path.read_bytes()).hexdigest()

            bundle = {
                "path": str(clip_dir),
                "hashes": hashes,
                "archive_path": str(zip_path),
                "archive_sha256": archive_sha256,
            }

            report = {
                "passed": True,
                "bundle_hashes": hashes,
            }
            report["sha256"] = digest(report)

            db.execute(
                "INSERT OR REPLACE INTO conversation_artifacts (id, conversation_id, run_id, archive_path, archive_sha256, video_path, video_sha256, summary, created_at) "
                "VALUES (?, ?, ?, 'p', 's', 'v', 'vs', ?, '2026-01-01')",
                (
                    f"art_{out_id}",
                    conversation_id,
                    run_id,
                    json.dumps({"candidate_id": f"cand_{out_id}", "preview_url": f"/preview/{out_id}"}),
                ),
            )

            publication = None
            if idx in rejected_indices:
                pub_bundle_dir = tmp_path / "dataset_publications" / run_id / out_id
                pub_bundle_dir.mkdir(parents=True, exist_ok=True)
                for fname, content_bytes in files.items():
                    (pub_bundle_dir / fname).write_bytes(content_bytes)
                pub_zip_path = tmp_path / "dataset_publications" / run_id / f"{out_id}.zip"
                with zipfile.ZipFile(pub_zip_path, "w") as zf:
                    for fname, content_bytes in files.items():
                        zf.writestr(fname, content_bytes)
                pub_bundle = {
                    "path": str(pub_bundle_dir),
                    "hashes": hashes,
                    "archive_path": str(pub_zip_path),
                    "archive_sha256": hashlib.sha256(pub_zip_path.read_bytes()).hexdigest(),
                }
                publication = encode(
                    {
                        "decision": "rejected",
                        "bundle": pub_bundle,
                        "audit": report,
                    }
                )
            else:
                pub_bundle_dir = tmp_path / "dataset_publications" / run_id / out_id
                pub_bundle_dir.mkdir(parents=True, exist_ok=True)
                for fname, content_bytes in files.items():
                    (pub_bundle_dir / fname).write_bytes(content_bytes)
                pub_zip_path = tmp_path / "dataset_publications" / run_id / f"{out_id}.zip"
                with zipfile.ZipFile(pub_zip_path, "w") as zf:
                    for fname, content_bytes in files.items():
                        zf.writestr(fname, content_bytes)
                pub_bundle = {
                    "path": str(pub_bundle_dir),
                    "hashes": hashes,
                    "archive_path": str(pub_zip_path),
                    "archive_sha256": hashlib.sha256(pub_zip_path.read_bytes()).hexdigest(),
                }
                pub_report = {k: v for k, v in report.items() if k != "sha256"}
                pub_report["human_confirmed"] = True
                pub_report["sha256"] = digest(pub_report)
                publication = encode(
                    {
                        "decision": "human_confirmed",
                        "bundle": pub_bundle,
                        "audit": pub_report,
                    }
                )

            db.execute(
                "INSERT OR REPLACE INTO dataset_outputs (id, run_id, chunk_no, artifact_id, draft, audit, publication, created_at) "
                "VALUES (?, ?, 0, ?, ?, ?, ?, '2026-01-01')",
                (
                    out_id,
                    run_id,
                    f"art_{out_id}",
                    encode(bundle),
                    encode(report),
                    publication,
                ),
            )

    return run_id


def test_intent_parses_target_quantity():
    all_behaviors = presets()["profiles"]["gemini-3.8-flash"]["behaviors"]
    available = {k: {"content": copy.deepcopy(all_behaviors[k])} for k in ("Attack", "Rearing")}
    # User requests 50 starting events
    intent = parse_intent("找出攻击和站立，有效独立片段至少50起步", available)
    assert intent.get("target_event_count") == 50
    assert "Attack" in intent["behavior_ids"]
    assert "Rearing" in intent["behavior_ids"]

    # make_plan transmits target_event_count and returns confirmation reply (not error)
    report = {
        "id": "input-test-1",
        "valid": True,
        "input_complete": True,
        "frame_count": 3000,
        "declared_clip": {"fps": 30.0},
        "files": [
            {"name": "video.mp4", "sha256": "dummy_video"},
            {"name": "tracks.json", "sha256": "dummy_tracks"},
            {"name": "metadata.json", "sha256": "dummy_meta"},
        ],
    }
    plan, reply = make_plan(intent, report, available, "cloud-dest")
    assert plan is not None
    assert plan["target_event_count"] == 50
    # Second item is user confirmation message, not an error string
    assert isinstance(reply, str)
    assert "请核对范围和模型预算" in reply


def test_workflow_context_discovery_progress_transmits_target_count():
    prompts = {
        "system": "sys instruction",
        "stages": {
            "behavior_detect": "detect stage",
            "event_refine": "refine stage",
            "context_memory": "memory stage",
            "tool_policy": "tool stage",
            "export_files": "export stage",
        },
        "published_templates": {},
    }
    prompts["sha256"] = digest(prompts)

    plan = {
        "id": "plan-1",
        "target_event_count": 50,
        "fps": 30.0,
        "execution_policy": "completion_driven_v1",
        "identity_policy": "preserve_visual_ids",
        "analysis_basis": "video_pixels_only",
        "provider_profile": {"model": "gemini-3.8-flash", "media_processing": "AGENTIC"},
        "behaviors": [],
        "input_hashes": {},
        "system_prompts": prompts,
    }
    chunk = {"index": 0, "start_frame": 0, "end_frame": 3000}
    evidences = [{"uri": "file://dummy.mp4", "id": "ev-0"}]
    memory = {
        "facts": {
            "analysis_progress": {"reviewed_until_seconds": 10.0, "discovery_pages": 1, "candidate_count": 5}
        }
    }

    rendered, _ = build_stage_payload(
        plan,
        chunk,
        evidences,
        {},
        "behavior_detect",
        "req-1",
        tracks=[],
        pose_metadata={},
        memory=memory,
        check_size=False,
    )
    raw_text = next(p["text"] for p in rendered["contents"][0]["parts"] if "text" in p)
    parsed = json.loads(raw_text)
    app_ctx = parsed["application_context"]
    assert "discovery_progress" in app_ctx
    assert app_ctx["discovery_progress"]["target_event_count"] == 50


def test_quantity_target_manifest_reports_shortfall(tmp_path, monkeypatch):
    monkeypatch.setenv("MOUSE_HARNESS_DATA", str(tmp_path))
    monkeypatch.setattr("mouse_harness.delivery.data_root", lambda: tmp_path)
    initialize()

    # Setup database with 5 validated outputs (5 < 50)
    run_id = _setup_isolated_run(tmp_path, count=5, target_count=50, behavior="Attack")

    manifest, _, _ = _manifest_data(run_id, "draft")
    assert manifest["sample_count"] == 5
    assert manifest["quantity_target_status"] == "target_not_met"
    assert manifest["quantity_target"] == 50
    assert manifest["actual_event_count"] == 5
    assert "数量目标未达标（实际 5 / 目标 50）" in manifest["quantity_target_message"]
    # All 5 samples preserved and requires_review is True
    assert len(manifest["samples"]) == 5
    assert manifest["requires_review"] is True


def test_quantity_target_manifest_reports_met_with_many_samples(tmp_path, monkeypatch):
    monkeypatch.setenv("MOUSE_HARNESS_DATA", str(tmp_path))
    monkeypatch.setattr("mouse_harness.delivery.data_root", lambda: tmp_path)
    initialize()

    # User requires >= 50 starting events. Setup 52 events in the same class (Attack) across pages
    run_id = _setup_isolated_run(tmp_path, count=52, target_count=50, behavior="Attack")

    manifest, _, _ = _manifest_data(run_id, "draft")
    assert manifest["sample_count"] == 52
    assert manifest["quantity_target_status"] == "target_met"
    assert manifest["quantity_target"] == 50
    assert manifest["actual_event_count"] == 52
    assert "数量目标已达标（实际 52 / 目标 50）" in manifest["quantity_target_message"]
    # All 52 distinct events are retained without being collapsed into 1 representative
    assert len(manifest["samples"]) == 52


def test_quantity_target_shortfall_after_review_filtering(tmp_path, monkeypatch):
    monkeypatch.setenv("MOUSE_HARNESS_DATA", str(tmp_path))
    monkeypatch.setattr("mouse_harness.delivery.data_root", lambda: tmp_path)
    initialize()

    # 55 events initially detected, but 10 are rejected during review, leaving 45 valid (< 50)
    run_id = _setup_isolated_run(
        tmp_path,
        count=55,
        target_count=50,
        behavior="Attack",
        rejected_indices=range(10),
    )

    manifest, _, _ = _manifest_data(run_id, "reviewed")
    assert manifest["sample_count"] == 45
    assert manifest["quantity_target_status"] == "target_not_met"
    assert manifest["quantity_target"] == 50
    assert manifest["actual_event_count"] == 45
    assert "数量目标未达标（实际 45 / 目标 50）" in manifest["quantity_target_message"]
    assert len(manifest["rejected_output_ids"]) == 10
    assert len(manifest["samples"]) == 45


def test_historical_snapshot_without_target_has_no_quantity_status(tmp_path, monkeypatch):
    monkeypatch.setenv("MOUSE_HARNESS_DATA", str(tmp_path))
    monkeypatch.setattr("mouse_harness.delivery.data_root", lambda: tmp_path)
    initialize()

    # Historical plan without target_event_count
    run_id = _setup_isolated_run(tmp_path, count=5, target_count=None, behavior="Attack")

    manifest, _, _ = _manifest_data(run_id, "draft")
    assert manifest["sample_count"] == 5
    # Historical runs must NOT be retrospectively assigned a quantity status
    assert "quantity_target_status" not in manifest
    assert "quantity_target" not in manifest
    assert "quantity_target_message" not in manifest


def test_output_review_audit_scope_counts_after_bundle_audit(tmp_path, monkeypatch):
    monkeypatch.setenv("MOUSE_HARNESS_DATA", str(tmp_path))
    monkeypatch.setattr("mouse_harness.output_review.data_root", lambda: tmp_path)
    initialize()

    run_id = _make_hex_id("audit_scope_test01")
    conversation_id = f"conv_{run_id}"[:32]
    plan = {
        "id": f"plan_{run_id}"[:32],
        "target_event_count": 50,
        "export_profile": "standard_v1",
        "output_contract": "contract_v1",
    }
    snapshot = {
        "run_id": run_id,
        "plan": plan,
    }

    # Setup 3 conversation artifacts
    events = []
    with connect() as db:
        db.execute(
            "INSERT OR REPLACE INTO projects (id, name, mode, created_at) VALUES ('p1', 'test', 'mock', '2026-01-01')"
        )
        db.execute(
            "INSERT OR REPLACE INTO conversations (id, project_id, title, created_at, updated_at) VALUES (?, 'p1', 't', '2026-01-01', '2026-01-01')",
            (conversation_id,),
        )
        db.execute(
            "INSERT OR REPLACE INTO conversation_plans (id, conversation_id, content, created_at) VALUES (?, ?, '{}', '2026-01-01')",
            (plan["id"], conversation_id),
        )
        db.execute(
            "INSERT OR REPLACE INTO analysis_runs (id, conversation_id, plan_id, request_id, state, record, snapshot, reserved_usd, created_at, updated_at) "
            "VALUES (?, ?, ?, 'r1', 'validating', '{}', '{}', 0, '2026-01-01', '2026-01-01')",
            (run_id, conversation_id, plan["id"]),
        )

        for i in range(3):
            cand_id = f"cand_scope_{i}"
            art_id = f"art_scope_{i}"
            events.append({"candidate_id": cand_id})
            db.execute(
                "INSERT INTO conversation_artifacts (id, conversation_id, run_id, archive_path, archive_sha256, video_path, video_sha256, summary, created_at) "
                "VALUES (?, ?, ?, 'p', 's', 'v', 'vs', ?, '2026-01-01')",
                (
                    art_id,
                    conversation_id,
                    run_id,
                    json.dumps({"candidate_id": cand_id, "preview_url": f"/p/{i}"}),
                ),
            )

    # Mock normalize, write_bundle, audit_bundle, read_parent
    monkeypatch.setattr(
        "mouse_harness.output_review.read_parent",
        lambda art: {"video": "dummy_vid.mp4", "annotation": {}, "metadata": {}},
    )
    monkeypatch.setattr(
        "mouse_harness.output_review.normalize",
        lambda parent, export_profile: {
            "annotation": {"behavior": "Attack", "mouse_ids": ["1", "2"]},
            "metadata": {"provenance": {}},
        },
    )
    bundle_hashes = {"f": "1" * 64}

    def _mock_write_bundle(root, identifier, values, video):
        p = tmp_path / identifier
        p.mkdir(parents=True, exist_ok=True)
        (p / "annotation.json").write_text(
            json.dumps({"behavior": "Attack", "mouse_ids": ["1", "2"]}), encoding="utf-8"
        )
        return {"path": str(p), "hashes": bundle_hashes}

    monkeypatch.setattr("mouse_harness.output_review.write_bundle", _mock_write_bundle)
    monkeypatch.setattr(
        "mouse_harness.output_review.audit_bundle",
        lambda bundle, parent, export_profile: {
            "passed": True,
            "bundle_hashes": bundle_hashes,
            "checks": [],
        },
    )

    data = {"events": events, "chunk": {"index": 0}}
    audit_scope(snapshot, data)

    # Verify that ledger updated quantity_audit counting validated dataset_outputs (3 < 50)
    with connect() as db:
        row = db.execute("SELECT record FROM analysis_runs WHERE id=?", (run_id,)).fetchone()
        record = json.loads(row["record"])
        assert "quantity_audit" in record
        qa = record["quantity_audit"]
        assert qa["actual_clips"] == 3
        assert qa["target_clips"] == 50
        assert not qa["passed"]
        assert "数量目标未达标" in qa["status"]


def test_revision_29_payload_strict_compliance_and_no_leakage(tmp_path):
    # Verify build_revision_29_payload produces strictly valid payload without writing to official paths
    payload = build_revision_29_payload(write_paths=False)

    # 1. Root object strictness (ONLY expected_revision and content)
    assert set(payload.keys()) == {"expected_revision", "content"}
    publish_model = Publish.model_validate(payload)
    assert publish_model.expected_revision == 28

    # 2. Content validity
    content = payload["content"]
    assert content["target_event_count"] == 50
    validated_content = validate(content)
    assert validated_content["target_event_count"] == 50

    # 3. Preservation of all top-level user configuration fields
    for field in [
        "name",
        "identity_policy",
        "nodes",
        "edges",
        "prompts",
        "limits",
        "model_prompting",
        "export_profile",
        "output_layout",
        "clip_overlap_policy",
        "evidence_mode",
        "evidence_style",
        "json_access",
        "execution_policy",
        "video_context_policy",
        "delivery_policy",
        "video_context_prompts",
    ]:
        assert field in content, f"Missing required top-level field: {field}"

    # 4. Prompt blind evaluation and exhaustive standard rules
    serialized = json.dumps(payload, ensure_ascii=False)
    assert "用户称这个特定视频存在攻击" not in serialized
    assert "特定视频存在攻击" not in serialized
    assert "这个特定视频存在" not in serialized
    assert "通用客观盲判规范" in serialized
    assert "全片独立事件穷尽采集目标" in serialized

    # 5. Verify all durations: Attack>0.5, Rearing/Grooming/Chasing>0.7, SocialAggregation/GroupSynchronousMovement>=3, Huddling/GroupDispersal>=5
    assert "Attack>0.5s" in serialized
    assert "Rearing/Grooming/Chasing>0.7s" in serialized
    assert "SocialAggregation/GroupSynchronousMovement>=3s" in serialized
    assert "Huddling/GroupDispersal>=5s" in serialized

    # 6. Verify subsequent text after old marker was NOT truncated
    flash_sys = content["model_prompting"]["profiles"]["gemini-3.8-flash"]["system"]
    assert "【多轮浏览与高召回采集目标】" in flash_sys
    assert "不要只浏览一次或仅依据初始摘要交付少量示例" in flash_sys

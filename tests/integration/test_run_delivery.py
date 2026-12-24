"""Offline graph exports, immutable whole ZIPs and native resumable file transport."""

import hashlib
import io
import json
import zipfile
from pathlib import Path

import pytest

from test_langgraph_workflow import offline as offline, no_network as no_network
from test_output_review_workflow import staged
from mouse_harness import delivery
from mouse_harness.clip_export import BUNDLE_NAMES
from mouse_harness.config import data_root
from mouse_harness.dataset_outputs import read_parent, verify_bundle
from mouse_harness.domain import DomainError
from mouse_harness.store import connect, encode
from mouse_harness.workflow_prompts import digest


@pytest.fixture
def audited(client, offline):
    run, base, body, payload = staged(client, offline)
    with connect() as db:
        row = db.execute("SELECT snapshot FROM analysis_runs WHERE id=?", (run["id"],)).fetchone()
        snapshot = json.loads(row["snapshot"])
        snapshot["plan"]["delivery_policy"] = delivery.POLICY
        db.execute("UPDATE analysis_runs SET snapshot=? WHERE id=?", (encode(snapshot), run["id"]))
    return run, base, body, payload


@pytest.mark.parametrize("same_behavior", [False, True])
def test_behavior_folders_match_on_disk_and_in_draft_and_reviewed_zip(
    client, offline, monkeypatch, same_behavior
):
    from mouse_harness import analysis_worker
    from mouse_harness.offline_fixture import OfflineProvider

    generate = OfflineProvider.generate

    def fixture_events(self, request):
        result = generate(self, request)
        if same_behavior and "candidates" in request["generationConfig"]["responseSchema"]["properties"]:
            part = result["candidates"][0]["content"]["parts"][0]
            value = json.loads(part["text"])
            next(c for c in value["candidates"] if c["behavior_id"] == "Chasing").update(
                behavior_id="Grooming", visual_track_ids=[2]
            )
            next(c for c in value["coverage"] if c["behavior_id"] == "Chasing")["decision"] = "unresolved"
            part["text"] = encode(value)
        return result

    monkeypatch.setattr(OfflineProvider, "generate", fixture_events)
    run, base, _, payload = staged(client, offline, output_layout="behavior_clip_folders_v1")
    with connect() as db:
        snapshot = json.loads(
            db.execute("SELECT snapshot FROM analysis_runs WHERE id=?", (run["id"],)).fetchone()[0]
        )
        assert snapshot["plan"]["output_layout"] == "behavior_clip_folders_v1"
        assert snapshot["plan"]["output_contract"]["directory_layout"] == "{behavior}/{clip_id}/"
        snapshot["plan"]["delivery_policy"] = delivery.POLICY
        db.execute("UPDATE analysis_runs SET snapshot=? WHERE id=?", (encode(snapshot), run["id"]))
    for version in ("draft", "reviewed"):
        if version == "reviewed":
            assert client.post(base, json=payload).status_code == 200
            assert analysis_worker.process_one()
        preview = delivery.run_archive_manifest(run["id"], version=version)
        manifest = preview["manifest"]
        expected = {"Grooming": 2} if same_behavior else {"Grooming": 1, "Chasing": 1}
        assert manifest["output_layout"] == "behavior_clip_folders_v1"
        assert manifest["behavior_counts"] == expected
        ready = delivery.finalize_run_archive(
            run["id"], expected_manifest_sha256=preview["manifest_sha256"], version=version
        )
        response = client.get("/api/v1" + ready["download_url"])
        assert response.status_code == 200
        with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
            assert archive.testzip() is None
            assert not any(n.startswith("clips/") for n in archive.namelist())
            for sample in manifest["samples"]:
                prefix = f"{sample['behavior']}/{sample['output_id']}/"
                assert sample["directory"] == prefix
                names = {n.removeprefix(prefix) for n in archive.namelist() if n.startswith(prefix)}
                assert names == set(BUNDLE_NAMES)
                annotation = json.loads(archive.read(prefix + "annotation.json"))
                assert annotation["behavior"] == sample["behavior"]
                for member in sample["files"]:
                    assert hashlib.sha256(archive.read(member["path"])).hexdigest() == member["sha256"]
        with connect() as db:
            outputs = db.execute(
                "SELECT draft,publication FROM dataset_outputs WHERE run_id=?", (run["id"],)
            ).fetchall()
        folders = []
        for output in outputs:
            bundle = (
                json.loads(output["draft"])
                if version == "draft"
                else json.loads(output["publication"])["bundle"]
            )
            folder = Path(bundle["path"])
            label = json.loads((folder / "annotation.json").read_text(encoding="utf-8"))["behavior"]
            assert folder.parent.name == label
            assert {p.name for p in folder.iterdir()} == set(BUNDLE_NAMES)
            folders.append(folder)
        assert len(set(folders)) == 2


def test_complete_zip_exact_samples_provenance_crc_hashes_and_idempotence(
    client, offline, audited, monkeypatch
):
    run = audited[0]
    preview = delivery.run_archive_manifest(run["id"])
    manifest = preview["manifest"]
    assert manifest["sample_count"] == 2 and manifest["requires_review"] is True
    assert manifest["training_ready"] is False
    assert {s["candidate_id"] for s in manifest["samples"]}
    assert manifest["graph_digest"] and manifest["snapshot_sha256"] and manifest["prompt_pack_sha256"]
    assert manifest["authorized_frame_range_half_open"] == [0, 12]
    assert all(
        e["coverage_claim"] == "model_reported_review_progress_not_exhaustive_framewise_validation"
        for e in manifest["analysis_evidence"]
    )
    # Force the actual ZIP writer through ZIP64 without allocating a multi-GB fixture.
    monkeypatch.setattr(zipfile, "ZIP64_LIMIT", 512)
    ready = delivery.finalize_run_archive(run["id"], expected_manifest_sha256=preview["manifest_sha256"])
    response = client.get("/api/v1" + ready["download_url"])
    assert response.status_code == 200
    assert hashlib.sha256(response.content).hexdigest() == ready["archive_sha256"]
    assert b"PK\x06\x06" in response.content
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        assert archive.testzip() is None
        assert json.loads(archive.read("manifest.json")) == manifest
        for sample in manifest["samples"]:
            prefix = f"clips/{sample['output_id']}/"
            assert {n.removeprefix(prefix) for n in archive.namelist() if n.startswith(prefix)} == set(
                BUNDLE_NAMES
            )
            for member in sample["files"]:
                with archive.open(member["path"]) as stream:
                    assert hashlib.file_digest(stream, "sha256").hexdigest() == member["sha256"]
                assert archive.getinfo(member["path"]).file_size == member["bytes"]
            annotation = json.loads(archive.read(prefix + "annotation.json"))
            assert annotation["requires_review"] is True and "manual_review_id" not in annotation
        assert {n for n in archive.namelist() if not n.startswith("clips/")} == {
            "manifest.json",
            "costs.json",
            "audits/clip-overlap.json",
            *(f"audits/{s['output_id']}.json" for s in manifest["samples"]),
        }
        assert all(not n.endswith(".zip") for n in archive.namelist())
        assert json.loads(archive.read("costs.json"))["future_calls_included"] is False
    assert (
        delivery.finalize_run_archive(run["id"], expected_manifest_sha256=preview["manifest_sha256"]) == ready
    )
    assert delivery.ready_run_archive(run["id"]) == ready
    root = data_root() / "run_archives" / run["id"]
    assert len(list(root.glob("*.zip"))) == 1 and len(list(root.glob("*.receipt.json"))) == 1
    assert not list(root.glob(".building-*"))


def test_native_head_ranges_etag_and_immutable_verification_cache(client, offline, audited, monkeypatch):
    run = audited[0]
    ready = delivery.finalize_run_archive(
        run["id"], expected_manifest_sha256=delivery.run_archive_manifest(run["id"])["manifest_sha256"]
    )
    path = "/api/v1" + ready["download_url"]
    full = client.get(path)
    assert full.status_code == 200 and full.headers["etag"] == f'"{ready["archive_sha256"]}"'
    assert full.headers["accept-ranges"] == "bytes"
    assert "attachment" in full.headers["content-disposition"]
    head = client.head(path)
    assert (
        head.status_code == 200
        and head.content == b""
        and int(head.headers["content-length"]) == len(full.content)
    )
    # No repeat full-file SHA scan for unchanged Range/HEAD requests.
    monkeypatch.setattr(delivery, "_sha256", lambda _: pytest.fail("unchanged file was rehashed"))
    part = client.get(path, headers={"Range": "bytes=3-58", "If-Range": full.headers["etag"]})
    assert part.status_code == 206 and part.content == full.content[3:59]
    assert part.headers["content-range"] == f"bytes 3-58/{len(full.content)}"
    assert client.get(path, headers={"Range": "bytes=0-7", "If-Range": '"old"'}).content == full.content
    assert client.get(path, headers={"Range": f"bytes={len(full.content)}-"}).status_code == 416
    assert client.get(path, headers={"Range": "bytes=broken"}).status_code == 400
    assert client.get(path, headers={"Range": "bytes=-13"}).content == full.content[-13:]


def test_manifest_context_references_are_bound_to_output_audit_not_later_delivery_compression(
    client, offline, audited
):
    run = audited[0]
    with connect() as db:
        step = db.execute(
            "SELECT * FROM graph_steps WHERE run_id=? AND node='output_audit' AND status='completed'",
            (run["id"],),
        ).fetchone()
        result = json.loads(step["result"])
        original = Path(result["scope_ref"]["path"])
        data = json.loads(original.read_text(encoding="utf-8"))
        initial = {
            "understanding": {"scene_summary": "SYNTHETIC CONTEXT"},
            "source": {"call_id": "source-call", "response_sha256": "a" * 64},
            "evidence_revision": "evidence-test",
            "status": "model_proposed_unreviewed",
        }
        data["initial_video_context"] = {**initial, "sha256": digest(initial)}
        data["analysis_progress"] = {"discovery_complete": True, "candidate_count": 2, "refined_count": 2}
        data["context_summaries"] = [
            {
                "summary": "SYNTHETIC COMPRESSION",
                "source": {"call_id": "summary-call"},
                "initial_context_sha256": digest(initial),
                "context_checkpoint_sha256": "b" * 64,
                "native_history_archive": {"sha256": "c" * 64},
            }
        ]
        saved = original.parent / (digest(data) + ".json")
        saved.write_text(encode(data), encoding="utf-8")
        result["scope_ref"] = {"path": str(saved), "sha256": digest(data)}
        db.execute(
            "UPDATE graph_steps SET result=? WHERE run_id=? AND operation_key=?",
            (encode(result), run["id"], step["operation_key"]),
        )
    preview = delivery.run_archive_manifest(run["id"])
    evidence = preview["manifest"]["analysis_evidence"][0]
    assert evidence["initial_video_context"]["sha256"] == digest(initial)
    assert evidence["initial_video_context"]["source"]["call_id"] == "source-call"
    assert evidence["context_compressions"] == 1
    assert evidence["context_summary_references"][0]["summary_sha256"] == digest("SYNTHETIC COMPRESSION")
    assert "SYNTHETIC COMPRESSION" not in encode(evidence)
    assert evidence["analysis_progress"]["refined_count"] == 2
    assert evidence["coverage"]
    with connect() as db:
        record = json.loads(
            db.execute("SELECT record FROM analysis_runs WHERE id=?", (run["id"],)).fetchone()[0]
        )
        record["context_compressions"] = 999
        db.execute("UPDATE analysis_runs SET record=? WHERE id=?", (encode(record), run["id"]))
    assert delivery.run_archive_manifest(run["id"])["manifest_sha256"] == preview["manifest_sha256"]
    assert (
        delivery.finalize_run_archive(run["id"], expected_manifest_sha256=preview["manifest_sha256"])["state"]
        == "ready"
    )


def test_ready_archive_survives_unrelated_invalid_request_and_failed_run(client, offline, audited):
    run = audited[0]
    preview = delivery.run_archive_manifest(run["id"])
    ready = delivery.finalize_run_archive(run["id"], expected_manifest_sha256=preview["manifest_sha256"])
    endpoint = f"/api/v1/conversations/{offline[0]['id']}/runs/{run['id']}/delivery"
    assert client.get(endpoint + "/download?version=invalid").status_code == 422
    with pytest.raises(DomainError, match="过期"):
        delivery.finalize_run_archive(run["id"], expected_manifest_sha256="f" * 64)
    with connect() as db:
        db.execute("UPDATE analysis_runs SET state='failed' WHERE id=?", (run["id"],))
    assert client.get(endpoint).json()["archive"] == ready
    assert client.get("/api/v1" + ready["download_url"]).status_code == 200
    foreign = client.post("/api/v1/conversations", json={"title": "other"}).json()["id"]
    assert client.get(endpoint.replace(offline[0]["id"], foreign)).status_code == 404


@pytest.mark.parametrize(
    "failure", ["missing_scope", "missing_output", "stale_manifest", "tampered_file", "tampered_audit"]
)
def test_incomplete_or_changed_exports_never_publish_whole_archive(client, offline, audited, failure):
    run = audited[0]
    preview = delivery.run_archive_manifest(run["id"])
    with connect() as db:
        row = db.execute("SELECT * FROM dataset_outputs WHERE run_id=? LIMIT 1", (run["id"],)).fetchone()
        if failure == "missing_scope":
            db.execute(
                "DELETE FROM harness_checkpoints WHERE run_id=? AND stage='output_audit'", (run["id"],)
            )
        elif failure == "missing_output":
            db.execute("DELETE FROM dataset_outputs WHERE id=?", (row["id"],))
        elif failure == "tampered_file":
            (Path(json.loads(row["draft"])["path"]) / "clip.mp4").write_bytes(b"changed")
        elif failure == "tampered_audit":
            report = json.loads(row["audit"])
            report["frame_count"] += 1
            db.execute("UPDATE dataset_outputs SET audit=? WHERE id=?", (encode(report), row["id"]))
    with pytest.raises(DomainError):
        delivery.finalize_run_archive(
            run["id"],
            expected_manifest_sha256="f" * 64 if failure == "stale_manifest" else preview["manifest_sha256"],
        )
    assert delivery.ready_run_archive(run["id"]) is None
    assert not list((data_root() / "run_archives").rglob("*.zip"))


def test_write_failure_leaves_no_published_zip_or_receipt(client, offline, audited, monkeypatch):
    run = audited[0]
    preview = delivery.run_archive_manifest(run["id"])
    original = zipfile.ZipFile.write
    count = 0

    def fail_midway(self, *args, **kwargs):
        nonlocal count
        count += 1
        if count == 2:
            raise OSError("synthetic disk failure")
        return original(self, *args, **kwargs)

    monkeypatch.setattr(zipfile.ZipFile, "write", fail_midway)
    with pytest.raises(OSError, match="synthetic disk failure"):
        delivery.finalize_run_archive(run["id"], expected_manifest_sha256=preview["manifest_sha256"])
    root = data_root() / "run_archives" / run["id"]
    assert list(root.iterdir()) == [] and delivery.ready_run_archive(run["id"]) is None


def test_same_behavior_any_shared_id_actual_overlap_blocks_packaging(client, offline, audited):
    run = audited[0]
    with connect() as db:
        rows = db.execute(
            "SELECT id,draft FROM dataset_outputs WHERE run_id=? ORDER BY id", (run["id"],)
        ).fetchall()
    first = json.loads(
        (Path(json.loads(rows[0]["draft"])["path"]) / "annotation.json").read_text(encoding="utf-8")
    )
    root = Path(json.loads(rows[1]["draft"])["path"])
    # Preserve valid individual audit/file checks so the cross-sample gate is the deciding assertion.
    import mouse_harness.delivery as module

    original = module.selection_from_values

    def duplicate_behavior(annotation, metadata, identifier):
        annotation = {**annotation, "behavior": first["behavior"], "mouse_ids": first["mouse_ids"]}
        return original(annotation, metadata, identifier)

    assert (root / "annotation.json").is_file()
    from unittest.mock import patch

    with (
        patch.object(module, "selection_from_values", side_effect=duplicate_behavior),
        pytest.raises(DomainError) as error,
    ):
        delivery.run_archive_manifest(run["id"])
    assert error.value.code == "CROP_OVERLAP_DETECTED"


def test_zip_tamper_invalidates_stat_bound_cache(client, offline, audited):
    run = audited[0]
    ready = delivery.finalize_run_archive(
        run["id"], expected_manifest_sha256=delivery.run_archive_manifest(run["id"])["manifest_sha256"]
    )
    assert client.get("/api/v1" + ready["download_url"]).status_code == 200
    root = data_root() / "run_archives" / run["id"]
    path = next(root.glob("*.zip"))
    with path.open("r+b") as stream:
        stream.write(b"BAD!")  # Same byte length; timestamps still invalidate the verified signature.
    assert client.get("/api/v1" + ready["download_url"]).status_code == 409


def test_video_members_are_streamed_during_existing_parent_and_bundle_verification(
    client, offline, audited, monkeypatch
):
    run = audited[0]
    with connect() as db:
        artifact = dict(
            db.execute("SELECT * FROM conversation_artifacts WHERE run_id=? LIMIT 1", (run["id"],)).fetchone()
        )
        bundle = json.loads(
            db.execute("SELECT draft FROM dataset_outputs WHERE run_id=? LIMIT 1", (run["id"],)).fetchone()[0]
        )
    original = zipfile.ZipFile.read

    def no_video_read(self, name, *args, **kwargs):
        assert name != "clip.mp4", "MP4 must be streamed instead of fully materialized"
        return original(self, name, *args, **kwargs)

    monkeypatch.setattr(zipfile.ZipFile, "read", no_video_read)
    assert read_parent(artifact)["video"] == artifact["video_path"]
    verify_bundle(bundle)


def test_reviewed_archive_requires_actual_saved_review_and_omits_rejections(client, offline, audited):
    from mouse_harness import analysis_worker

    run, base, _, payload = audited
    with pytest.raises(DomainError) as error:
        delivery.run_archive_manifest(run["id"], version="reviewed")
    assert error.value.code == "OUTPUT_REVIEW_REQUIRED"
    payload["decisions"][-1]["decision"] = "reject"
    assert client.post(base, json=payload).status_code == 200
    assert analysis_worker.process_one()
    preview = delivery.run_archive_manifest(run["id"], version="reviewed")
    assert preview["manifest"]["sample_count"] == 1
    assert len(preview["manifest"]["rejected_output_ids"]) == 1
    ready = delivery.finalize_run_archive(
        run["id"], expected_manifest_sha256=preview["manifest_sha256"], version="reviewed"
    )
    assert ready["requires_review"] is True  # Offline software review cannot create human behavior claims.
    assert client.get("/api/v1" + ready["download_url"]).status_code == 200

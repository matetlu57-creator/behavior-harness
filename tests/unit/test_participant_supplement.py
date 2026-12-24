from __future__ import annotations

import json
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from supplement_participant_ids import (  # noqa: E402
    ArchiveBundle,
    check_selections_overlap,
    export_supplemented_archive,
    sha256_bytes,
    sha256_file,
    validate_bindings_syntax_and_rules,
)


def create_mock_zip(tmp_path: Path, num_samples: int = 74) -> Path:
    zip_path = tmp_path / "test_run_archive.zip"
    samples = []
    with zipfile.ZipFile(zip_path, "w") as zf:
        for i in range(num_samples):
            out_id = f"out_{i:03d}"
            d = f"candidates/{out_id}"
            if i % 3 == 0:
                behavior = "Rearing"
            elif i % 3 == 1:
                behavior = "Attack"
            else:
                behavior = "Social clustering"

            clip_bytes = f"MOCK_MP4_BYTES_{i}".encode("utf-8")
            zf.writestr(f"{d}/clip.mp4", clip_bytes)

            tracks_data = [
                {
                    "frame": f,
                    "time": f / 30.0,
                    "original_clip_frame": 1000 + i * 100 + f,
                    "original_clip_time": (1000 + i * 100 + f) / 30.0,
                    "detections": [
                        {"track_id": 1, "box": [0.1, 0.1, 0.2, 0.2], "detection_confidence": 0.95},
                        {"track_id": 2, "box": [0.3, 0.3, 0.4, 0.4], "detection_confidence": 0.90},
                        {"track_id": 3, "box": [0.5, 0.5, 0.6, 0.6], "detection_confidence": 0.88},
                        {"track_id": 4, "box": [0.7, 0.7, 0.8, 0.8], "detection_confidence": 0.85},
                    ],
                }
                for f in range(10)
            ]
            tracks_bytes = json.dumps(tracks_data).encode("utf-8")
            zf.writestr(f"{d}/tracks.json", tracks_bytes)

            ann = {
                "behavior": behavior,
                "mouse_ids": [],
                "confidence": "candidate",
                "screening_status": "candidate",
                "requires_review": False,
            }
            ann_bytes = json.dumps(ann).encode("utf-8")
            zf.writestr(f"{d}/annotation.json", ann_bytes)

            meta = {
                "clip": {"fps": 30.0, "width": 1280, "height": 720, "frame_count": 10},
                "source": {"start_frame": 1000 + i * 100, "end_frame": 1010 + i * 100},
                "provenance": {
                    "input_files": [{"path": "source.mp4", "sha256": "mock_source_sha256"}],
                    "offsets": {
                        "source_clip_local_half_open": {"start": 1000 + i * 100, "end": 1010 + i * 100}
                    },
                    "participants_complete": False,
                    "analysis_provenance": {
                        "candidate": {
                            "visual_description": "Prior candidate description",
                            "visual_track_ids": [],
                            "participants_complete": False,
                        }
                    },
                },
            }
            meta_bytes = json.dumps(meta).encode("utf-8")
            zf.writestr(f"{d}/metadata.json", meta_bytes)

            audit_data = {"output_id": out_id, "audited": False}
            zf.writestr(f"audits/{out_id}.json", json.dumps(audit_data).encode("utf-8"))

            samples.append(
                {
                    "output_id": out_id,
                    "artifact_id": f"art_{i:03d}",
                    "candidate_id": f"cand_{i:03d}",
                    "directory": d,
                    "behavior": behavior,
                    "crop": {
                        "start_frame": 1000 + i * 100,
                        "end_frame": 1010 + i * 100,
                        "source_sha256": "mock_source_sha256",
                        "behavior": behavior,
                        "mouse_ids": [],
                        "participants_complete": False,
                    },
                    "files": [
                        {
                            "path": f"{d}/clip.mp4",
                            "sha256": sha256_bytes(clip_bytes),
                            "bytes": len(clip_bytes),
                        },
                        {
                            "path": f"{d}/tracks.json",
                            "sha256": sha256_bytes(tracks_bytes),
                            "bytes": len(tracks_bytes),
                        },
                        {
                            "path": f"{d}/annotation.json",
                            "sha256": sha256_bytes(ann_bytes),
                            "bytes": len(ann_bytes),
                        },
                        {
                            "path": f"{d}/metadata.json",
                            "sha256": sha256_bytes(meta_bytes),
                            "bytes": len(meta_bytes),
                        },
                    ],
                }
            )

        manifest = {
            "version": "draft_export_v1",
            "samples": samples,
            "costs": {"parent": 1.23},
        }
        zf.writestr("manifest.json", json.dumps(manifest).encode("utf-8"))

    return zip_path


def test_archive_bundle_loading_and_track_coordinate_derivation(tmp_path: Path):
    zip_path = create_mock_zip(tmp_path, num_samples=10)
    bundle = ArchiveBundle(zip_path)
    assert len(bundle.samples) == 10
    assert "out_000" in bundle.annotations
    assert "out_000" in bundle.metadatas
    assert "out_000" in bundle.tracks

    res = bundle.read_tracks_for_clip("out_000", [0.0, 0.5, 1.0])
    assert res["clip_dimensions"] == {"width": 1280, "height": 720}
    assert res["source_start_frame"] == 1000
    assert len(res["samples"]) == 3
    # Test derived global frame mapping
    assert res["samples"][0]["clip_frame_index"] == 0
    assert res["samples"][0]["source_global_frame"] == 1000
    assert res["samples"][2]["clip_frame_index"] == 9
    assert res["samples"][2]["source_global_frame"] == 1009


def test_validate_bindings_all_valid(tmp_path: Path):
    zip_path = create_mock_zip(tmp_path, num_samples=3)
    bundle = ArchiveBundle(zip_path)

    queried_evidence = {}
    for s in bundle.samples:
        oid = s["output_id"]
        res = bundle.read_tracks_for_clip(oid, [0.0, 0.5, 1.0])
        queried_evidence[oid] = res["samples"]

    bindings = [
        {
            "output_id": "out_000",
            "status": "resolved",
            "mouse_ids": [1],
            "evidence_frames": [0, 4, 9],
            "reason": "Single rearing mouse clearly matches track 1",
        },
        {
            "output_id": "out_001",
            "status": "resolved",
            "mouse_ids": [1, 2],
            "participants": [
                {"role": "Attacker", "mouse_id": 1},
                {"role": "Attacked", "mouse_id": 2},
            ],
            "evidence_frames": [0, 4, 9],
            "reason": "Track 1 attacks track 2",
        },
        {
            "output_id": "out_002",
            "status": "resolved",
            "mouse_ids": [1, 2, 3],
            "evidence_frames": [0, 4, 9],
            "reason": "Social cluster of 3 mice",
        },
    ]

    ok, errors = validate_bindings_syntax_and_rules(bindings, bundle, queried_evidence)
    assert ok is True
    assert errors == []


def test_validate_bindings_rejects_rule_violations(tmp_path: Path):
    zip_path = create_mock_zip(tmp_path, num_samples=3)
    bundle = ArchiveBundle(zip_path)

    queried_evidence = {}
    for s in bundle.samples:
        oid = s["output_id"]
        res = bundle.read_tracks_for_clip(oid, [0.0, 0.5, 1.0])
        queried_evidence[oid] = res["samples"]

    bad_bindings = [
        {
            "output_id": "out_000",
            "status": "resolved",
            "mouse_ids": [1, 2],
            "evidence_frames": [0],
            "reason": "Rearing with 2 mice should fail",
        },
        {
            "output_id": "out_001",
            "status": "resolved",
            "mouse_ids": [1, 2],
            "participants": [
                {"role": "InvalidRole", "mouse_id": 1},
                {"role": "Attacked", "mouse_id": 2},
            ],
            "evidence_frames": [0],
            "reason": "Attack with invalid role",
        },
        {
            "output_id": "out_002",
            "status": "resolved",
            "mouse_ids": [999],
            "evidence_frames": [0],
            "reason": "Nonexistent track id 999 and only 1 mouse for Social clustering",
        },
    ]

    ok, errors = validate_bindings_syntax_and_rules(bad_bindings, bundle, queried_evidence)
    assert ok is False
    assert any("最多 1 个目标ID" in e for e in errors)
    assert any("角色分配错误" in e for e in errors)
    assert any("要求至少 3 个目标ID" in e for e in errors)
    assert any("完全不存在" in e for e in errors)


def test_validate_bindings_enforces_start_mid_end_queries(tmp_path: Path):
    zip_path = create_mock_zip(tmp_path, num_samples=1)
    bundle = ArchiveBundle(zip_path)

    # Query only at start 0.0
    res = bundle.read_tracks_for_clip("out_000", [0.0])
    queried_evidence = {"out_000": res["samples"]}

    bindings = [
        {
            "output_id": "out_000",
            "status": "resolved",
            "mouse_ids": [1],
            "evidence_frames": [0],
            "reason": "Rearing",
        }
    ]
    ok, errors = validate_bindings_syntax_and_rules(bindings, bundle, queried_evidence)
    assert ok is False
    assert any("查询证据必须覆盖首/中/末三个时点" in e for e in errors)


def test_check_selections_overlap_detects_conflict(tmp_path: Path):
    zip_path = create_mock_zip(tmp_path, num_samples=2)
    bundle = ArchiveBundle(zip_path)

    bundle.samples[0]["behavior"] = "Rearing"
    bundle.samples[1]["behavior"] = "Rearing"
    bundle.samples[0]["crop"]["start_frame"] = 1000
    bundle.samples[0]["crop"]["end_frame"] = 1050
    bundle.samples[1]["crop"]["start_frame"] = 1020
    bundle.samples[1]["crop"]["end_frame"] = 1070

    bindings = [
        {
            "output_id": "out_000",
            "status": "resolved",
            "mouse_ids": [1],
            "evidence_frames": [0],
            "reason": "Rearing 1",
        },
        {
            "output_id": "out_001",
            "status": "resolved",
            "mouse_ids": [1],
            "evidence_frames": [0],
            "reason": "Rearing 1 overlap",
        },
    ]

    audit = check_selections_overlap(bindings, bundle)
    assert audit["known_id_overlap_free"] is False
    assert len(audit["conflicts"]) == 1
    assert audit["conflicts"][0]["shared_ids"] == [1]
    assert audit["conflicts"][0]["overlap_frames_half_open"] == [1020, 1050]


def test_export_supplemented_archive_preserves_bytes_and_updates_metadata(tmp_path: Path):
    zip_path = create_mock_zip(tmp_path, num_samples=3)
    bundle = ArchiveBundle(zip_path)

    queried_evidence = {}
    for s in bundle.samples:
        oid = s["output_id"]
        res = bundle.read_tracks_for_clip(oid, [0.0, 0.5, 1.0])
        queried_evidence[oid] = res["samples"]

    bindings = [
        {
            "output_id": "out_000",
            "status": "resolved",
            "mouse_ids": [1],
            "evidence_frames": [0, 5, 9],
            "reason": "Rearing solved",
        },
        {
            "output_id": "out_001",
            "status": "resolved",
            "mouse_ids": [1, 2],
            "participants": [
                {"role": "Attacker", "mouse_id": 1},
                {"role": "Attacked", "mouse_id": 2},
            ],
            "evidence_frames": [0, 5, 9],
            "reason": "Attack solved",
        },
        {
            "output_id": "out_002",
            "status": "resolved",
            "mouse_ids": [1, 2, 3],
            "evidence_frames": [0, 5, 9],
            "reason": "Social clustering solved",
        },
    ]

    original_zip_sha_before = sha256_file(zip_path)
    output_dir = tmp_path / "out_test"
    target_zip = export_supplemented_archive(
        zip_path,
        output_dir,
        bindings,
        bundle,
        run_id="run_test_001",
        repair_uuid="repair_uuid_test",
        overlap_audit={"status": "verified", "conflicts": [], "known_id_overlap_free": True},
        cost_summary={"model": "gemini-3.8-flash", "estimated_usd": 0.05},
        latest_response_hash="mock_response_hash",
        queried_evidence=queried_evidence,
    )

    assert target_zip.exists()
    # Original zip file must not be modified
    assert sha256_file(zip_path) == original_zip_sha_before

    with zipfile.ZipFile(zip_path, "r") as src_zf, zipfile.ZipFile(target_zip, "r") as dst_zf:
        for i in range(3):
            out_id = f"out_{i:03d}"
            d = f"candidates/{out_id}"

            # Video and tracks byte-identical
            assert src_zf.read(f"{d}/clip.mp4") == dst_zf.read(f"{d}/clip.mp4")
            assert src_zf.read(f"{d}/tracks.json") == dst_zf.read(f"{d}/tracks.json")

            ann = json.loads(dst_zf.read(f"{d}/annotation.json").decode("utf-8"))
            assert ann["confidence"] == "unreviewed"
            assert ann["screening_status"] == "pending_review"
            assert ann["requires_review"] is True
            assert "manual_review_id" not in ann

            if out_id == "out_000":
                assert ann["mouse_ids"] == [1]
                assert "participants" not in ann
            elif out_id == "out_001":
                assert ann["mouse_ids"] == [1, 2]
                assert len(ann["participants"]) == 2
                assert ann["participants"][0]["role_name"] in ("Attacker", "Attacked")
                assert ann["participants"][0]["role_key"].startswith("role_")
                assert isinstance(ann["participants"][0]["track_ids"], list)
            elif out_id == "out_002":
                assert ann["mouse_ids"] == [1, 2, 3]
                assert ann["participants"] == []

            meta = json.loads(dst_zf.read(f"{d}/metadata.json").decode("utf-8"))
            prov = meta["provenance"]
            assert prov["participants_complete"] is True
            supp = prov["participant_id_supplement"]
            assert supp["repair_uuid"] == "repair_uuid_test"
            assert supp["parent_run_id"] == "run_test_001"
            assert supp["response_hash"] == "mock_response_hash"
            assert "evidence_hash" in supp
            assert "parent_provenance" in supp

        manifest = json.loads(dst_zf.read("manifest.json").decode("utf-8"))
        assert manifest["version"] == "ids_supplement_v1"
        assert manifest["requires_review"] is True
        assert manifest["training_ready"] is False
        assert manifest["parent_costs"] == {"parent": 1.23}
        assert manifest["supplement_costs"]["estimated_usd"] == 0.05
        for s in manifest["samples"]:
            assert s["crop"]["participants_complete"] is True
            assert len(s["crop"]["mouse_ids"]) > 0
            for f_entry in s["files"]:
                assert "bytes" in f_entry
                assert "/" in f_entry["path"]


def test_normalize_evidence_frames_coordinates_local_global_and_ambiguous():
    from supplement_participant_ids import normalize_evidence_frames_coordinates

    queried_evidence = {
        "out_001": [
            {"clip_frame_index": 0, "source_global_frame": 1000},
            {"clip_frame_index": 4, "source_global_frame": 1004},
            {"clip_frame_index": 9, "source_global_frame": 1009},
        ],
        "out_identical": [
            {"clip_frame_index": 0, "source_global_frame": 0},
            {"clip_frame_index": 5, "source_global_frame": 5},
        ],
        "out_ambiguous": [
            {"clip_frame_index": 0, "source_global_frame": 5},
            {"clip_frame_index": 5, "source_global_frame": 10},
        ],
    }

    bindings = [
        {"output_id": "out_001", "status": "resolved", "evidence_frames": [0, 4, 9]},
        {"output_id": "out_001", "status": "resolved", "evidence_frames": [1000, 1004, 1009]},
        {"output_id": "out_identical", "status": "resolved", "evidence_frames": [0, 5]},
        {"output_id": "out_ambiguous", "status": "resolved", "evidence_frames": [5]},
        {"output_id": "out_001", "status": "resolved", "evidence_frames": [9999]},
    ]

    # Test Case 1: clip_local preserved
    norm_1, errs_1 = normalize_evidence_frames_coordinates([bindings[0]], queried_evidence)
    assert errs_1 == []
    assert norm_1[0]["evidence_frames"] == [0, 4, 9]
    assert norm_1[0]["evidence_coordinate_basis"] == "clip_local"

    # Test Case 2: source_global mapped to clip_local
    norm_2, errs_2 = normalize_evidence_frames_coordinates([bindings[1]], queried_evidence)
    assert errs_2 == []
    assert norm_2[0]["evidence_frames"] == [0, 4, 9]
    assert norm_2[0]["original_evidence_frames"] == [1000, 1004, 1009]
    assert norm_2[0]["evidence_coordinate_basis"] == "source_global"

    # Test Case 3: identical mapping
    norm_3, errs_3 = normalize_evidence_frames_coordinates([bindings[2]], queried_evidence)
    assert errs_3 == []
    assert norm_3[0]["evidence_frames"] == [0, 5]
    assert norm_3[0]["evidence_coordinate_basis"] == "identical"

    # Test Case 4: ambiguous mapping rejected
    norm_4, errs_4 = normalize_evidence_frames_coordinates([bindings[3]], queried_evidence)
    assert any("歧义映射" in e for e in errs_4)

    # Test Case 5: unmappable rejected
    norm_5, errs_5 = normalize_evidence_frames_coordinates([bindings[4]], queried_evidence)
    assert any("unmappable" in e for e in errs_5)


def test_fragmented_json_reconstruction():
    raw_obj = {"bindings": [{"output_id": f"out_{i:03d}", "status": "resolved"} for i in range(74)]}
    serialized = json.dumps(raw_obj)
    chunks = [serialized[i : i + 32] for i in range(0, len(serialized), 32)]
    assert len(chunks) > 10
    reconstructed = "".join(chunks)
    parsed = json.loads(reconstructed)
    assert len(parsed["bindings"]) == 74

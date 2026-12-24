"""Missing classes are derived from a verified taxonomy, never guessed or unpickled."""

import copy
import json
import pickle
import zipfile

import pytest

from mouse_harness.analysis_worker import sha
from mouse_harness.dataset_outputs import audit_bundle, normalize, write_bundle
from mouse_harness.domain import DomainError
from mouse_harness.source_taxonomy import single_mouse_taxonomy
from test_dataset_output_contract import parent_case


def source(tmp_path, names=None, nc=1):
    model = tmp_path / "model.pt"
    with zipfile.ZipFile(model, "w") as z:
        z.writestr("model/data.pkl", pickle.dumps({"names": names or {0: "mouse"}, "nc": nc}))
    meta = tmp_path / "metadata.json"
    meta.write_text(json.dumps({"model": str(model), "model_sha256": sha(model)}), encoding="utf-8")
    return [{"name": "metadata.json", "path": str(meta), "sha256": sha(meta)}], model


def test_missing_class_is_documented_derived_taxonomy_and_source_is_unchanged(tmp_path):
    files, model = source(tmp_path)
    parent = parent_case()
    for f in parent["tracks"]:
        for d in f["detections"]:
            d.pop("class_id")
    parent["metadata"]["provenance"]["input_files"] = files
    before = copy.deepcopy(parent)
    result = normalize(parent)
    assert parent == before
    assert all(d["class_id"] == 0 for f in result["tracks"] for d in f["detections"])
    contract = result["metadata"]["provenance"]["class_id_completion"]
    assert contract["observed_in_source_tracks"] is False
    assert contract["source_model_sha256"] == sha(model)
    assert contract["completed_detection_count"] == 2
    assert contract["inspection_method"] == "static_pickle_opcodes_no_deserialization_or_execution"


@pytest.mark.parametrize("names,nc", [({0: "mouse", 1: "other"}, 2), ({0: "mouse"}, 2), ({0: "other"}, 1)])
def test_ambiguous_or_non_mouse_taxonomy_never_defaults_to_zero(tmp_path, names, nc):
    files, _ = source(tmp_path, names, nc)
    with pytest.raises(DomainError, match="不能推定"):
        single_mouse_taxonomy(files)


def test_changed_model_hash_blocks_class_completion(tmp_path):
    files, model = source(tmp_path)
    with model.open("ab") as f:
        f.write(b"changed")
    with pytest.raises(DomainError, match="未默认填0"):
        single_mouse_taxonomy(files)


def test_audit_rejects_derived_class_change_even_with_new_valid_archive_hashes(tmp_path, monkeypatch):
    files, _ = source(tmp_path)
    parent = parent_case()
    for frame in parent["tracks"]:
        for detection in frame["detections"]:
            detection.pop("class_id")
    parent["metadata"]["provenance"]["input_files"] = files
    video = tmp_path / "source.mp4"
    video.write_bytes(b"unit-test-media-boundary")
    parent["video"] = str(video)
    monkeypatch.setattr(
        "mouse_harness.dataset_outputs.inspect_video",
        lambda *args: {
            "frame_count": 2,
            "fps": 30.0,
            "width": 100,
            "height": 80,
            "codec_name": "h264",
            "pixel_format": "yuv420p",
            "audio_streams": 0,
        },
    )
    values = normalize(parent)
    valid = write_bundle(tmp_path / "bundles", "valid", values, video)
    assert audit_bundle(valid, parent)["passed"]
    values["tracks"][0]["detections"][0]["class_id"] = 1
    changed = write_bundle(tmp_path / "bundles", "changed", values, video)
    with pytest.raises(DomainError, match="保真"):
        audit_bundle(changed, parent)

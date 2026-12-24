from dataclasses import replace

import pytest

from mouse_harness.clip_overlap import ClipSelection, inspect_selections, require_nonoverlap
from mouse_harness.domain import DomainError


def test_shared_any_id_and_actual_crop_are_rejected():
    a = ClipSelection("a", "source", "Chasing", (1, 2), 10, 40, True)
    b = ClipSelection("b", "source", "Chasing", (1, 3), 35, 60, True)
    with pytest.raises(DomainError, match="ID") as error:
        require_nonoverlap(inspect_selections([a, b]))
    assert error.value.code == "CROP_OVERLAP_DETECTED"
    assert inspect_selections([a, b])["conflicts"][0]["overlap_frames_half_open"] == [35, 40]
    for changed in (
        replace(b, start_frame=40),
        replace(b, behavior="Attack"),
        replace(b, mouse_ids=(3, 4)),
        replace(b, source_sha256="different"),
    ):
        assert require_nonoverlap(inspect_selections([a, changed]))["known_id_overlap_free"]


def test_unknown_ids_are_not_proof_of_nonoverlap_or_invented_conflicts():
    a = ClipSelection("a", "source", "Huddling", (), 0, 100, False)
    b = replace(a, selection_id="b")
    report = require_nonoverlap(inspect_selections([a, b]))
    assert report["known_id_overlap_free"] and not report["fully_verifiable"]
    assert report["status"] == "participants_unresolved" and report["unresolved_participants"] == ["a", "b"]

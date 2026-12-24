import json

import pytest

from mouse_harness import domain
from mouse_harness.domain import DomainError, inspect_inputs


def test_nonfinite_json_metadata_rejected_as_input_error(tmp_path):
    path = tmp_path / "metadata.json"
    path.write_text('{"clip":{"fps":NaN}}', encoding="utf-8")
    with pytest.raises(DomainError, match="有效"):
        inspect_inputs([path])


def test_sparse_frame_ids_do_not_allocate_frame_span(tmp_path, monkeypatch):
    path = tmp_path / "tracks.json"
    path.write_text(json.dumps([{"frame": 0}, {"frame": 1000000000}]), encoding="utf-8")

    def no_span_allocation(*args):
        raise AssertionError("Must not enumerate a billion missing frames")

    monkeypatch.setattr(domain, "range", no_span_allocation, raising=False)
    report = inspect_inputs([path])
    assert report["frame_count"] == 2
    assert any("缺帧" in w for w in report["warnings"])

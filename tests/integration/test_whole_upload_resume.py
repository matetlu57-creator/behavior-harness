"""An explicit upload continuation keeps the object/call and cannot resend paid work."""

import json

import pytest

from test_langgraph_workflow import offline as offline, no_network as no_network
from test_real_behavior_graph import PaidFake, prepared
from mouse_harness.behavior_test import run_authorized, resume_whole_upload
from mouse_harness.config import data_root
from mouse_harness.domain import DomainError
from mouse_harness.gcs_transport import TransportError
from mouse_harness.graph_runtime import trace
from mouse_harness.harness_session import StageSession
from mouse_harness.behavior_test import snapshot_for_test
from mouse_harness.store import connect


@pytest.mark.parametrize("block_reason", [None, "cancelled", "model_dispatched"])
def test_same_upload_resumes_but_cancelled_or_paid_unknown_does_not(
    client, offline, tmp_path, monkeypatch, block_reason
):
    seen = []

    class InterruptedUpload(PaidFake):
        def upload_whole(self, path, run_id, attempt_id, before_dispatch):
            seen.append((run_id, attempt_id))
            uri = self.upload(path, run_id, attempt_id, before_dispatch)
            if len(seen) == 1:
                session = data_root() / "private/resumable" / run_id / f"{attempt_id}.json"
                session.parent.mkdir(parents=True)
                session.write_text('"TEST_ONLY_SESSION"', encoding="utf-8")
                raise TransportError("upload_interrupted_no_automatic_retry")
            return uri

    run = prepared(client, offline, tmp_path, monkeypatch, whole=True)
    run_authorized(**run, provider_factory=InterruptedUpload)
    assert trace(run["run_id"])["state"] == "outcome_unknown"
    assert InterruptedUpload.generated == 0 and len(seen) == 1
    if block_reason == "cancelled":
        with connect() as db:
            db.execute("UPDATE analysis_runs SET cancel_requested=1 WHERE id=?", (run["run_id"],))
    elif block_reason == "model_dispatched":
        snapshot = snapshot_for_test(run["run_id"])
        session = StageSession(snapshot, None)
        call = session.create_call(snapshot["plan"]["chunks"][0], "behavior_detect")
        session.update(call, "generation_dispatched", dispatch_started=True)
    if block_reason:
        with pytest.raises(DomainError, match="仅可续传"):
            resume_whole_upload(**run, provider_factory=InterruptedUpload)
        assert len(seen) == 1 and InterruptedUpload.generated == 0
    else:
        resume_whole_upload(**run, provider_factory=InterruptedUpload)
        assert trace(run["run_id"])["state"] == "awaiting_confirmation"
        assert len(seen) == 2 and seen[0] == seen[1]
        assert InterruptedUpload.generated == 2
        with connect() as db:
            uploads = db.execute(
                "SELECT id,record FROM harness_calls WHERE run_id=? AND stage='evidence_upload'",
                (run["run_id"],),
            ).fetchall()
        assert len(uploads) == 1 and uploads[0]["id"] == seen[0][1]
        assert json.loads(uploads[0]["record"])["upload_verified"] is True

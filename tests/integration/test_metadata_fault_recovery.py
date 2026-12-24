"""A real StateGraph/SDK simulation lets Gemini decide a single metadata reread."""

import json
from pathlib import Path

import pytest

from test_autonomous_sdk_runtime import sdk_case as sdk_case, simulated_google, latest
from test_langgraph_workflow import offline as offline, no_network as no_network
from mouse_harness import analysis_worker
from mouse_harness.gcs_transport import TransportError


@pytest.mark.parametrize("sdk_case", [{"supervisor": True, "metadata": True}], indirect=True)
@pytest.mark.parametrize("scenario", ["recovered", "stop", "retry_failed", "permission"])
def test_metadata_failure_is_model_diagnosed_without_video_replay(client, sdk_case, scenario):
    conv, original = sdk_case
    provider, _ = simulated_google()
    assert analysis_worker.process_one(provider_factory=provider)
    before, calls = latest(original["id"])
    assert before["state"] == "awaiting_confirmation"
    uploaded = next(c for c in calls if c["stage"] == "evidence_upload")
    snap = json.loads(before["snapshot"])
    preview = client.post(
        f"/api/v1/conversations/{conv['id']}/autonomous-agent/preview",
        json={
            "input_id": snap["plan"]["input_id"],
            "expected_config_revision": snap["graph_config_revision"],
            "enable_gemini_supervisor": True,
            "reuse_upload_call_id": uploaded["id"],
        },
    )
    assert preview.status_code == 200, preview.text
    preview = preview.json()
    assert preview["preparation_fault_policy"] == "gemini_metadata_read_recovery_v1"
    confirmed = client.post(
        f"/api/v1/conversations/{conv['id']}/autonomous-agent/confirm",
        json={
            "plan_id": preview["plan_id"],
            "preview_sha256": preview["preview_sha256"],
            "authorize_cloud": True,
            "request_id": "metadata-read-recovery-" + scenario,
        },
    )
    assert confirmed.status_code == 200, confirmed.text
    run_id = confirmed.json()["run"]["id"]
    action = "stop" if scenario == "stop" else "retry_evidence_verification"
    new_provider, wires = simulated_google(metadata_action=action)
    reads = []

    class MetadataProvider(new_provider):
        def upload_whole(self, *args):
            raise AssertionError("Existing cloud input must not be uploaded")

        def verify_existing_upload(self, path, uri):
            assert Path(path).is_file()
            reads.append(uri)
            if len(reads) == 1 or scenario == "retry_failed":
                raise TransportError(
                    "http_error_no_retry" if scenario == "permission" else "metadata_read_failed_no_retry",
                    403 if scenario == "permission" else None,
                    cause_type=None if scenario == "permission" else "ReadTimeout",
                    request_context={
                        "method": "GET",
                        "host": "storage.googleapis.com",
                        "operation": "object_metadata",
                    },
                )
            return {"uri": uri, "generation": "1"}

    assert analysis_worker.process_one(provider_factory=MetadataProvider)
    row, calls = latest(run_id)
    record = json.loads(row["record"])
    diagnoses = [c for c in calls if c["stage"] == "fault_diagnose"]
    assert len(diagnoses) == 1 and diagnoses[0]["cost_usd"] is not None
    evidence = next(c for c in calls if c["stage"] == "evidence_reuse")
    detail = json.loads(evidence["record"])
    assert detail["provider_failure"]["origin"] == "gcs_metadata"
    assert detail["provider_failure"]["billing_state"] == "not_dispatched"
    assert detail["transport_failure"]["cause_type"] == (None if scenario == "permission" else "ReadTimeout")
    assert not detail.get("dispatch_started") and not detail.get("upload_dispatch_started")
    assert len(reads) == (2 if scenario in {"recovered", "retry_failed"} else 1)
    if scenario == "recovered":
        assert row["state"] == "awaiting_confirmation", record
        assert record["agent_diagnosis"]["recovery_status"] == "succeeded"
        assert record["delivery_archive"]["state"] == "ready"
    else:
        assert row["state"] == "failed", record
        assert len([c for c in calls if json.loads(c["record"]).get("dispatch_started")]) == 1
        assert not record.get("delivery_archive")
        if scenario == "retry_failed":
            assert record["agent_diagnosis"]["recovery_status"] == "failed"
        elif scenario == "permission":
            assert record["agent_diagnosis"]["error"] == "DIAGNOSTIC_ACTION_BLOCKED"
    first_post = next(w for w in wires if w[0] == "POST" and w[1].endswith("/interactions"))
    assert all(c["type"] == "text" for s in first_post[2]["input"] for c in s["content"])
    assert latest(original["id"])[0]["snapshot"] == before["snapshot"]

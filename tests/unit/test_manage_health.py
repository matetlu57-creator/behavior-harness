import io
import json

import pytest

from scripts import manage
from mouse_harness.graph_definition import SUPPORTED_VERSIONS


@pytest.mark.parametrize("version", sorted(SUPPORTED_VERSIONS))
def test_launcher_recognizes_current_langgraph_health(monkeypatch, version):
    payload = {
        "version": "0.1.0",
        "worker_alive": True,
        "conversation_analysis_ready": True,
        "analysis_worker_alive": True,
        "conversation_provider_profile": manage.current_profile(),
        "conversation_workflow_version": version,
        "graph_workflow_version": version,
        "graph_execution_engine": "langgraph",
    }
    monkeypatch.setattr(
        manage.urllib.request, "urlopen", lambda *a, **k: io.BytesIO(json.dumps(payload).encode())
    )
    assert manage.healthy()


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("worker_alive", False),
        ("analysis_worker_alive", False),
        ("conversation_workflow_version", "identity_first_v1"),
        ("graph_workflow_version", "unsupported_version"),
        ("graph_execution_engine", "custom_state_machine"),
    ],
)
def test_launcher_rejects_unready_or_mismatched_workflow(monkeypatch, field, value):
    payload = {
        "version": "0.1.0",
        "worker_alive": True,
        "conversation_analysis_ready": True,
        "analysis_worker_alive": True,
        "conversation_provider_profile": manage.current_profile(),
        "conversation_workflow_version": "langgraph_dataset_review_v1",
        "graph_workflow_version": "langgraph_dataset_review_v1",
        "graph_execution_engine": "langgraph",
        field: value,
    }
    monkeypatch.setattr(
        manage.urllib.request, "urlopen", lambda *a, **k: io.BytesIO(json.dumps(payload).encode())
    )
    assert not manage.healthy()

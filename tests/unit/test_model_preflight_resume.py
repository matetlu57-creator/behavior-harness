"""Explicit pre-dispatch count recovery with temporary files and in-memory ledgers only."""

import copy
import json
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from mouse_harness import harness_session
from mouse_harness.candidate_provider import pricing_snapshot
from mouse_harness.domain import DomainError
from mouse_harness.gcs_transport import TransportError
from mouse_harness.harness_session import StageSession
from mouse_harness.provider_profile import current_profile
from mouse_harness.store import encode
from mouse_harness.workflow_prompts import digest


@pytest.fixture
def preflight(tmp_path, monkeypatch):
    identifier, run_id = "a" * 32, "b" * 32
    payload = {
        "contents": [{"role": "user", "parts": [{"text": "SYNTHETIC PREFLIGHT TEST"}]}],
        "generationConfig": {"maxOutputTokens": 8192},
        "fixture_value": 1,
    }
    context = {
        "request_id": "test-request",
        "scope_id": "test-scope",
        "input_revision": "input-sha",
        "evidence_revision": "evidence-sha",
        "identity_revision": "raw-ids",
        "evidence_ids": ["test-evidence"],
    }
    store = SimpleNamespace(
        row={"state": "preparing", "record": encode({}), "reserved_usd": 0}, operations=[]
    )

    class Provider:
        counts = 0
        generations = 0
        count_error = None

        def count(self, request, *, baseline_fps):
            assert request == payload and baseline_fps == 1.0
            self.counts += 1
            if self.count_error:
                raise self.count_error
            return 1000

        def generate(self, request):
            assert request == payload
            self.generations += 1
            return {"usageMetadata": {"promptTokenCount": 1000, "candidatesTokenCount": 20}}

    session = StageSession.__new__(StageSession)
    session.root = tmp_path / "context"
    session.root.mkdir()
    session.run_id, session.calls, session.dispatched = run_id, 0, False
    session.provider = Provider()
    session.plan = {
        "preflight_sampling_fps": 1.0,
        "provider_profile": current_profile(),
        "system_prompts": {"sha256": "prompt-sha"},
        "workflow": {"limits": {"model_read_timeout_seconds": 600}},
    }
    session.snapshot = {"pricing": pricing_snapshot(), "budget_usd": None}
    folder = session.root / identifier
    request_file = folder / "request.json"

    @contextmanager
    def connection():
        def execute(query, values):
            assert "harness_calls" in query and values == (identifier, run_id)
            return SimpleNamespace(fetchone=lambda: copy.deepcopy(store.row))

        yield SimpleNamespace(execute=execute)

    def update(_identifier, state, **changes):
        assert _identifier == identifier
        detail = json.loads(store.row["record"])
        detail.update(changes)
        store.row.update(state=state, record=encode(detail))

    def reserve(_run, _identifier, amount, *, table):
        assert (_run, _identifier, table) == (run_id, identifier, "harness_calls")
        store.operations.append("reserve")
        store.row.update(state="reserved", reserved_usd=amount)

    def mark(_run, _identifier, request_sha, count, calls, phase, *, table):
        assert (_run, _identifier, table) == (run_id, identifier, "harness_calls")
        assert request_sha == digest(payload) and count == 1000 and calls == 1
        store.operations.append("mark")
        update(identifier, "generation_dispatched", dispatch_started=True)

    def settle(_run, _identifier, amount, *, table):
        assert (_run, _identifier, table) == (run_id, identifier, "harness_calls")
        store.operations.append("settle")
        store.row.update(reserved_usd=0, cost_usd=amount)

    def saved(state="preparing", **detail):
        store.row.update(state=state, record=encode(detail), reserved_usd=0)
        folder.mkdir()
        request_file.write_text(encode(payload), encoding="utf-8")

    monkeypatch.setattr(harness_session, "connect", connection)
    monkeypatch.setattr(session, "update", update)
    monkeypatch.setattr(harness_session.ledger, "cancelled", lambda _: False)
    monkeypatch.setattr(harness_session.ledger, "_reserve", reserve)
    monkeypatch.setattr(harness_session.ledger, "mark_generation", mark)
    monkeypatch.setattr(harness_session.ledger, "_settle", settle)
    return SimpleNamespace(
        session=session,
        provider=session.provider,
        payload=payload,
        context=context,
        identifier=identifier,
        store=store,
        folder=folder,
        request_file=request_file,
        saved=saved,
    )


@pytest.mark.parametrize("has_hash", [False, True])
def test_explicit_preparing_resume_recounts_same_request_and_dispatches_once(preflight, has_hash):
    case = preflight
    case.saved(**({"request_sha256": digest(case.payload)} if has_hash else {}))
    original = case.request_file.read_bytes()
    body, source = case.session._dispatch(
        case.payload, case.identifier, "behavior_detect", case.context, resume_pre_dispatch=True
    )
    assert body["usageMetadata"]["promptTokenCount"] == 1000
    assert source["call_id"] == case.identifier and source["request_sha256"] == digest(case.payload)
    assert case.provider.counts == case.provider.generations == 1
    assert case.store.operations == ["reserve", "mark", "settle"]
    assert case.request_file.read_bytes() == original
    assert case.store.row["state"] == "responded" and case.store.row["reserved_usd"] == 0


def test_token_counted_resume_reuses_preflight_without_count_retry(preflight):
    case = preflight
    case.saved("token_counted", request_sha256=digest(case.payload), counted_input_tokens=1000)
    case.session._dispatch(
        case.payload, case.identifier, "behavior_detect", case.context, resume_pre_dispatch=True
    )
    assert case.provider.counts == 0 and case.provider.generations == 1
    assert case.store.operations == ["reserve", "mark", "settle"]


@pytest.mark.parametrize(
    "mutation",
    [
        "unknown",
        "dispatched_state",
        "dispatch_flag",
        "reserved",
        "changed_hash",
        "changed_file",
        "bool_integer_change",
        "missing_file",
        "invalid_json",
        "missing_row",
    ],
)
def test_resume_rejects_uncertain_dispatched_reserved_or_changed_request_before_io(preflight, mutation):
    case = preflight
    case.saved()
    if mutation == "unknown":
        case.store.row["state"] = "outcome_unknown"
    elif mutation == "dispatched_state":
        case.store.row["state"] = "generation_dispatched"
    elif mutation == "dispatch_flag":
        case.store.row["record"] = encode({"dispatch_started": True})
    elif mutation == "reserved":
        case.store.row["reserved_usd"] = 0.01
    elif mutation == "changed_hash":
        case.store.row["record"] = encode({"request_sha256": "f" * 64})
    elif mutation == "changed_file":
        case.request_file.write_text(encode({**case.payload, "different": True}), encoding="utf-8")
    elif mutation == "bool_integer_change":
        case.request_file.write_text(encode({**case.payload, "fixture_value": True}), encoding="utf-8")
    elif mutation == "missing_file":
        case.request_file.unlink()
    elif mutation == "invalid_json":
        case.request_file.write_text("{not valid", encoding="utf-8")
    elif mutation == "missing_row":
        case.store.row = None
    with pytest.raises(DomainError) as error:
        case.session._dispatch(
            case.payload, case.identifier, "behavior_detect", case.context, resume_pre_dispatch=True
        )
    assert error.value.code == "CALL_RESUME_INVALID"
    assert case.provider.counts == case.provider.generations == 0 and case.store.operations == []


def test_count_transport_failure_records_preflight_and_only_explicit_resume_can_continue(preflight):
    case = preflight
    error = TransportError("request_outcome_unknown_no_retry", cause_type="ConnectTimeout")
    case.provider.count_error = error
    with pytest.raises(TransportError) as captured:
        case.session._dispatch(case.payload, case.identifier, "behavior_detect", case.context)
    assert captured.value is error
    assert case.provider.counts == 1 and case.provider.generations == 0
    assert case.store.operations == [] and case.store.row["reserved_usd"] == 0
    assert case.store.row["state"] == "preparing" and not case.session.dispatched
    detail = json.loads(case.store.row["record"])
    assert detail["request_sha256"] == digest(case.payload)
    assert detail["request_file"] == str(case.request_file)
    assert detail["token_preflight_transport_state"] == error.state
    assert detail["token_preflight_transport_cause_type"] == "ConnectTimeout"
    assert detail["token_preflight_seconds"] >= 0 and not detail.get("dispatch_started")
    original = case.request_file.read_bytes()
    case.provider.count_error = None
    case.session._dispatch(
        case.payload, case.identifier, "behavior_detect", case.context, resume_pre_dispatch=True
    )
    assert case.provider.counts == 2 and case.provider.generations == 1
    assert case.store.operations == ["reserve", "mark", "settle"]
    assert case.request_file.read_bytes() == original


def test_default_dispatch_still_counts_and_generates_once(preflight):
    case = preflight
    case.session._dispatch(case.payload, case.identifier, "behavior_detect", case.context)
    assert case.provider.counts == case.provider.generations == 1
    assert case.store.operations == ["reserve", "mark", "settle"]
    assert (case.folder / "response.json").is_file()

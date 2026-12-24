"""Official Batch wire shape, strict result binding and no online fallback."""

import copy
import json

import httpx
import pytest

from mouse_harness.domain import DomainError
from mouse_harness.vertex_batch import (
    VertexBatchClient,
    capabilities,
    input_jsonl,
    job_request,
    parse_output,
    request_hash,
)


def request(number):
    return {
        "contents": [
            {
                "role": "user",
                "parts": [
                    {"text": str(number)},
                    {
                        "fileData": {"fileUri": f"gs://private-bucket/{number}.mp4", "mimeType": "video/mp4"},
                        "mediaProcessing": "AGENTIC",
                    },
                ],
            }
        ],
        "systemInstruction": {"parts": [{"text": "frozen prompt"}]},
        "generationConfig": {"maxOutputTokens": 8192},
    }


def test_batch_jsonl_is_vertex_request_shape_and_keeps_native_parts():
    one, two = request(1), request(2)
    one["contents"].insert(
        0,
        {
            "role": "model",
            "parts": [
                {
                    "thoughtSignature": "native-sig",
                    "nativeVideoContext": {"opaque": True},
                    "functionCall": {"id": "call-a", "name": "read_tracks", "args": {}},
                }
            ],
        },
    )
    raw = input_jsonl([one, two])
    rows = [json.loads(line) for line in raw.splitlines()]
    assert [r["request"] for r in rows] == [one, two]
    assert all(set(r) == {"request"} for r in rows)
    assert one["contents"][0]["parts"][0]["thoughtSignature"] == "native-sig"
    assert b"AGENTIC" in raw
    with pytest.raises(DomainError, match="相同"):
        input_jsonl([one, one])


def test_reordered_batch_rows_and_optional_nulls_match_exact_requests():
    one, two = request(1), request(2)
    echo = copy.deepcopy(two)
    echo["contents"][0]["parts"][0]["fileData"] = None
    outputs = "\n".join(
        json.dumps(r)
        for r in [
            {"request": echo, "response": {"answer": 2}, "status": ""},
            {"request": one, "response": {"answer": 1}, "status": {"code": 0}},
        ]
    )
    results = parse_output(outputs, {request_hash(one): "one", request_hash(two): "two"})
    assert {r["id"]: r["response"]["answer"] for r in results} == {"one": 1, "two": 2}


@pytest.mark.parametrize("problem", ["duplicate", "unknown", "missing_echo", "malformed", "no_response"])
def test_batch_rejects_untrusted_result_mapping_atomically(problem):
    one = request(1)
    row = {"request": one, "response": {"ok": True}, "status": ""}
    raw = json.dumps(row)
    if problem == "duplicate":
        raw += "\n" + raw
    elif problem == "unknown":
        row["request"] = request(999)
        raw = json.dumps(row)
    elif problem == "missing_echo":
        raw = '{"response":{}}'
    elif problem == "malformed":
        raw = "not-json"
    elif problem == "no_response":
        raw = json.dumps({"request": one, "status": ""})
    with pytest.raises(DomainError) as error:
        parse_output(raw, {request_hash(one): "one"})
    assert error.value.code == "BATCH_OUTPUT_INVALID"


def test_batch_partial_failure_and_missing_are_not_negative_behavior_decisions():
    one, two = request(1), request(2)
    results = parse_output(
        json.dumps({"request": one, "status": "permission denied"}),
        {request_hash(one): "one", request_hash(two): "two"},
    )
    assert {r["id"]: r["state"] for r in results} == {"one": "row_failed", "two": "outcome_unknown"}
    assert all(r["response"] is None for r in results)


def test_create_poll_cancel_use_batch_endpoint_and_no_generate_content():
    requests = []
    name = "projects/project-mice/locations/global/batchPredictionJobs/123"

    def transport(req):
        requests.append(req)
        assert req.headers["Authorization"] == "Bearer dummy-fixture-token"
        return httpx.Response(
            200, json={} if req.url.path.endswith(":cancel") else {"name": name, "state": "JOB_STATE_PENDING"}
        )

    with httpx.Client(transport=httpx.MockTransport(transport)) as client:
        adapter = VertexBatchClient("project-mice", "global", lambda: "dummy-fixture-token", client=client)
        assert (
            adapter.create("gs://private-mice/input.jsonl", "gs://private-mice/output/", "test")["name"]
            == name
        )
        adapter.get(name)
        adapter.cancel(name)
    assert len(requests) == 3
    assert all("batchPredictionJobs" in str(r.url) and "generateContent" not in str(r.url) for r in requests)
    body = json.loads(requests[0].content)
    assert body["inputConfig"]["gcsSource"]["uris"] == ["gs://private-mice/input.jsonl"]
    assert body["model"] == "publishers/google/models/gemini-3.8-flash"


@pytest.mark.parametrize("failure", ["timeout", "server", "bad_json", "missing_name"])
def test_ambiguous_batch_create_is_never_retried(failure):
    calls = []

    def transport(req):
        calls.append(req)
        if failure == "timeout":
            raise httpx.ReadTimeout("unknown", request=req)
        if failure == "missing_name":
            return httpx.Response(200, json={})
        return httpx.Response(500 if failure == "server" else 200, text="not-json")

    with httpx.Client(transport=httpx.MockTransport(transport)) as client:
        adapter = VertexBatchClient("project-mice", "global", lambda: "dummy", client=client)
        with pytest.raises(DomainError) as error:
            adapter.create("gs://private-mice/input.jsonl", "gs://private-mice/output/", "test")
        assert error.value.code == "BATCH_OUTCOME_UNKNOWN"
    assert len(calls) == 1


def test_wire_client_rejects_foreign_jobs_uris_and_unknown_models():
    with pytest.raises(DomainError):
        job_request("project-mice", "global", "https://public/input", "gs://private/output/", "test")
    with httpx.Client(
        transport=httpx.MockTransport(lambda _: pytest.fail("must reject before network"))
    ) as client:
        adapter = VertexBatchClient("project-mice", "global", lambda: "unused", client=client)
        with pytest.raises(DomainError):
            adapter.get("projects/other-project/locations/global/batchPredictionJobs/123")
    assert capabilities()["pricing"]["input_per_million_usd"] == 0.75
    assert not capabilities()["combined_agentic_batch_verified"]
    assert not capabilities()["cloud_execution_enabled"]

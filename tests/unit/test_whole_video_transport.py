import base64
import copy
import hashlib

import httpx
import pytest

from mouse_harness import gcs_resumable as resumable
from mouse_harness.candidate_provider import (
    VertexCandidateProvider,
    collect_stream,
    usage_cost,
    pricing_snapshot,
)
from mouse_harness.gcs_transport import TransportError, prepare_config
from mouse_harness.domain import DomainError
from mouse_harness.workflow_contract import model_history


def test_native_replay_preserves_signed_stream_content_boundaries():
    contents = [
        {"role": "model", "parts": [{"thoughtSignature": "opaque-video-step-one"}]},
        {"role": "model", "parts": [{"thoughtSignature": "opaque-video-step-two"}]},
        {
            "role": "model",
            "parts": [
                {
                    "functionCall": {
                        "name": "read_tracks_at_times",
                        "id": "call_1",
                        "args": {"times_seconds": [1.0]},
                    },
                    "thoughtSignature": "opaque-function-step",
                },
                {"text": ""},
            ],
        },
    ]
    chunks = [{"candidates": [{"content": copy.deepcopy(c)}]} for c in contents]
    chunks[-1]["candidates"][0]["finishReason"] = "STOP"
    body = collect_stream(chunks)
    before = copy.deepcopy(body)
    assert model_history(body) == contents
    assert len(model_history(body)) == 3
    assert body == before
    # Saved v9 receipts did not have a separate native-history field.
    body.pop("native_contents", None)
    assert model_history(body) == contents


def test_stream_preserves_ordered_native_parts_and_last_cumulative_usage():
    chunks = [
        {
            "candidates": [
                {
                    "index": 0,
                    "content": {
                        "parts": [{"thoughtSignature": "opaque", "step_list": [1]}, {"text": '{"ok":'}]
                    },
                }
            ],
            "usageMetadata": {"promptTokenCount": 10},
        },
        {"candidates": [{"index": 0, "content": {"parts": [{"text": "true}"}]}, "finishReason": "STOP"}]},
        {
            "usageMetadata": {
                "promptTokenCount": 10,
                "candidatesTokenCount": 2,
                "thoughtsTokenCount": 3,
                "toolUsePromptTokenCount": 4,
                "totalTokenCount": 19,
            }
        },
    ]
    original = copy.deepcopy(chunks)
    result = collect_stream(chunks)
    assert chunks == original and result["stream_chunks"] == original
    assert result["candidates"][0]["content"]["parts"] == [
        *chunks[0]["candidates"][0]["content"]["parts"],
        {"text": "true}"},
    ]
    assert result["usageMetadata"] == chunks[-1]["usageMetadata"]
    assert usage_cost(result, pricing_snapshot()) == pytest.approx((14 * 1.5 + 5 * 7.5) / 1e6)
    with pytest.raises(TransportError, match="incomplete_model_stream"):
        collect_stream(chunks[:1])
    with pytest.raises(TransportError):
        collect_stream([*chunks, {"error": {"code": 500}}])
    with pytest.raises(TransportError):
        collect_stream([*chunks, chunks[0]])
    assert usage_cost(collect_stream(chunks[:2]), pricing_snapshot()) is None


def test_stream_endpoint_and_partial_json_never_retry(tmp_path):
    settings = prepare_config("project-12345", tmp_path / "storage.json")
    seen = []

    def handler(request):
        seen.append(request.url.path)
        return httpx.Response(200, content=b'[{"candidates":')

    with VertexCandidateProvider(
        settings, token_getter=lambda _: "TEST_ONLY", http_transport=httpx.MockTransport(handler)
    ) as provider:
        provider.enable_streaming()
        with pytest.raises(TransportError, match="outcome_unknown"):
            provider.generate({"contents": []})
    assert len(seen) == 1 and seen[0].endswith(":streamGenerateContent")


@pytest.mark.parametrize("resume", [False, True])
def test_resumable_upload_is_one_object_and_resume_queries_same_session(tmp_path, monkeypatch, resume):
    monkeypatch.setenv("MOUSE_HARNESS_DATA", str(tmp_path / "data"))
    monkeypatch.setattr(resumable, "inspect_bucket", lambda *_: {"state": "ready"})
    monkeypatch.setattr(resumable, "CHUNK_BYTES", 256 * 1024)
    settings = {"bucket_name": "fixture-private"}
    path = tmp_path / "whole.mp4"
    content = b"\x00\x00\x00\x18ftyp" + b"0" * (600 * 1024)
    path.write_bytes(content)
    name = f"conversation-analysis/{'a' * 32}/{'b' * 32}.mp4"
    endpoint = f"https://storage.googleapis.com/upload/storage/v1/b/{settings['bucket_name']}/o"
    session = endpoint + "?uploadType=resumable&upload_id=TEST_PRIVATE_SESSION"
    received, seen, creates = bytearray(), [], []
    interrupted = False

    def handler(request):
        nonlocal interrupted
        seen.append((request.method, request.headers.get("content-range")))
        if request.method == "POST":
            creates.append(str(request.url))
            assert request.url.params["ifGenerationMatch"] == "0"
            return httpx.Response(200, headers={"Location": session})
        if request.headers["content-range"].startswith("bytes */"):
            return httpx.Response(308, headers={"Range": f"bytes=0-{len(received) - 1}"})
        if resume and len(received) and not interrupted:
            interrupted = True
            raise httpx.ReadTimeout("TEST_ONLY private session must not appear in error", request=request)
        start = int(request.headers["content-range"].split(" ")[1].split("-")[0])
        assert start == len(received)
        received.extend(request.read())
        if len(received) < len(content):
            return httpx.Response(308, headers={"Range": f"bytes=0-{len(received) - 1}"})
        return httpx.Response(
            200,
            json={
                "bucket": settings["bucket_name"],
                "name": name,
                "generation": "3",
                "size": str(len(content)),
                "md5Hash": base64.b64encode(hashlib.md5(content, usedforsecurity=False).digest()).decode(),
            },
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        if resume:
            with pytest.raises(TransportError) as error:
                resumable.upload_whole(client, settings, path, "a" * 32, "b" * 32, lambda _: None)
            assert "TEST_PRIVATE_SESSION" not in str(error.value)
            assert len(received) == 256 * 1024
            secret = tmp_path / "data/private/resumable" / ("a" * 32) / (("b" * 32) + ".json")
            assert secret.exists()
        uri = resumable.upload_whole(client, settings, path, "a" * 32, "b" * 32, lambda _: None)
    assert uri == "gs://fixture-private/" + name and received == content
    assert len(creates) == 1
    assert sum(v and v.startswith("bytes */") for _, v in seen if v) == int(resume)
    assert not list((tmp_path / "data/private/resumable").rglob("*.json"))


def test_resumable_progress_can_cancel_after_a_confirmed_chunk(tmp_path, monkeypatch):
    monkeypatch.setenv("MOUSE_HARNESS_DATA", str(tmp_path / "data"))
    monkeypatch.setattr(resumable, "inspect_bucket", lambda *_: {"state": "ready"})
    monkeypatch.setattr(resumable, "CHUNK_BYTES", 256 * 1024)
    path = tmp_path / "whole.mp4"
    path.write_bytes(b"0000ftyp" + b"0" * (600 * 1024))
    endpoint = "https://storage.googleapis.com/upload/storage/v1/b/fixture/o"
    received, progress = bytearray(), []

    def handler(request):
        if request.method == "POST":
            return httpx.Response(200, headers={"Location": endpoint + "?upload_id=PRIVATE"})
        received.extend(request.read())
        return httpx.Response(308, headers={"Range": f"bytes=0-{len(received) - 1}"})

    def report(sent, total):
        progress.append((sent, total))
        if sent:
            raise DomainError("cancel fixture", "RUN_CANCELLED")

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(DomainError, match="cancel fixture"):
            resumable.upload_whole(
                client,
                {"bucket_name": "fixture"},
                path,
                "a" * 32,
                "b" * 32,
                lambda _: None,
                progress=report,
            )
    assert len(received) == 256 * 1024
    assert progress == [(0, path.stat().st_size), (256 * 1024, path.stat().st_size)]
    assert (tmp_path / "data/private/resumable" / ("a" * 32) / (("b" * 32) + ".json")).is_file()


def test_resumable_redirect_cannot_receive_credentials(tmp_path, monkeypatch):
    monkeypatch.setenv("MOUSE_HARNESS_DATA", str(tmp_path / "data"))
    monkeypatch.setattr(resumable, "inspect_bucket", lambda *_: {"state": "ready"})
    path = tmp_path / "whole.mp4"
    path.write_bytes(b"0000ftypfixture")
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, headers={"Location": "https://attacker.example/upload?upload_id=secret"})

    with httpx.Client(
        transport=httpx.MockTransport(handler), headers={"Authorization": "Bearer TEST_ONLY"}
    ) as client:
        with pytest.raises(TransportError, match="invalid_resumable_endpoint"):
            resumable.upload_whole(
                client, {"bucket_name": "fixture"}, path, "a" * 32, "b" * 32, lambda _: None
            )
    assert len(requests) == 1 and requests[0].url.host == "storage.googleapis.com"


def test_long_upload_refreshes_credentials_before_request_without_retry(tmp_path):
    settings = prepare_config("project-12345", tmp_path / "storage.json")
    tokens, seen = [], []

    def token_getter(_):
        tokens.append(f"TEST_ONLY_{len(tokens) + 1}")
        return tokens[-1]

    def handler(request):
        seen.append(request.headers["authorization"])
        return httpx.Response(200, json={})

    with VertexCandidateProvider(
        settings, token_getter=token_getter, http_transport=httpx.MockTransport(handler)
    ) as provider:
        provider.client.get("https://storage.googleapis.com/test-only")
        provider._token_refreshed_at -= 45 * 60 + 1
        provider.client.get("https://storage.googleapis.com/test-only")
    assert len(tokens) == len(seen) == 2
    assert seen == ["Bearer TEST_ONLY_1", "Bearer TEST_ONLY_2"]

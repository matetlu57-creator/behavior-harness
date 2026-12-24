import base64
import json
import re
import sqlite3
import struct
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import httpx
import pytest

from scripts import probe_gemini
from scripts.probe_gemini import (
    build_payload,
    connect,
    estimate_usage,
    extract_response,
    make_fixture,
    reserve,
)


def test_cost_counts_thoughts_but_not_total_twice():
    usage = {
        "promptTokenCount": 100,
        "candidatesTokenCount": 20,
        "thoughtsTokenCount": 30,
        "totalTokenCount": 150,
    }
    assert estimate_usage(usage) == pytest.approx((100 * 0.75 + 50 * 3.75) / 1_000_000)
    assert estimate_usage({}) is None
    assert estimate_usage({**usage, "toolUsePromptTokenCount": 5}) is None


def test_unknown_calls_hold_reservations_and_stage_cannot_replay(tmp_path):
    reserve(tmp_path, "stage_a", 100, 128)
    with pytest.raises(sqlite3.IntegrityError):
        reserve(tmp_path, "stage_a", 100, 128)
    with connect(tmp_path) as db:
        row = db.execute("SELECT * FROM attempts").fetchone()
        assert row["settled_usd"] is None
        assert row["reserved_usd"] > 0


def test_concurrent_reservations_cannot_exceed_call_cap(tmp_path):
    # Initialize schema before concurrent writers; only atomic reservations are under test.
    with connect(tmp_path):
        pass

    def attempt(index):
        try:
            reserve(tmp_path, f"stage_{index}", 100, 128)
            return True
        except ValueError:
            return False

    with ThreadPoolExecutor(max_workers=5) as pool:
        assert sum(pool.map(attempt, range(10))) == 4


def test_budget_rejects_unfunded_dispatch(tmp_path):
    with pytest.raises(ValueError, match="budget"):
        reserve(tmp_path, "huge", 100000, 65536)
    with connect(tmp_path) as db:
        assert db.execute("SELECT COUNT(*) FROM attempts").fetchone()[0] == 0


def test_response_parser_excludes_thought_text():
    result = extract_response(
        {
            "candidates": [
                {
                    "finishReason": "STOP",
                    "content": {"parts": [{"thought": True, "text": "private thought"}, {"text": "OK"}]},
                }
            ],
            "usageMetadata": {"promptTokenCount": 2, "candidatesTokenCount": 1},
        }
    )
    assert result["text"] == "OK"
    assert "private thought" not in json.dumps(result)


def test_image_fixture_is_png_with_distinct_ground_truth_and_no_answer_in_prompt(tmp_path):
    a, truth_a = make_fixture(tmp_path, "a")
    _, truth_b = make_fixture(tmp_path, "b")
    assert truth_a != truth_b
    content = a.read_bytes()
    assert content.startswith(b"\x89PNG\r\n\x1a\n")
    assert struct.unpack(">II", content[16:24]) == (640, 300)
    payload, expected = build_payload("image_a", tmp_path)
    parts = payload["contents"][0]["parts"]
    assert expected["code"] not in parts[0]["text"]
    assert "EXACT uppercase letters and digits" in parts[0]["text"]
    assert not re.search(r"\b(red|green|blue)\b", parts[0]["text"])
    assert base64.b64decode(parts[1]["inlineData"]["data"]) == content
    assert parts[1]["inlineData"]["mimeType"] == "image/png"


def test_text_original_retains_original_request_parameters(tmp_path):
    payload, expected = build_payload("text_original", tmp_path)
    assert payload["generationConfig"]["maxOutputTokens"] == 128
    assert payload["generationConfig"]["thinkingConfig"] == {"thinkingLevel": "low"}
    assert expected == {"status": "ok", "sum": 4}


def test_unverified_direct_generation_option_is_rejected_before_dispatch(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(
        "sys.argv",
        [
            "probe",
            "--direct",
            "--key-file",
            str(tmp_path / "no-key.txt"),
            "--output-dir",
            str(tmp_path / "unused"),
            "--stage",
            "text_original",
        ],
    )
    with pytest.raises(SystemExit) as exc:
        probe_gemini.main()
    assert exc.value.code == 2
    assert "unrecognized arguments: --direct" in capsys.readouterr().err
    assert not (tmp_path / "unused").exists()


@pytest.mark.parametrize("wrong_case,stream", [(False, False), (True, False), (False, True)])
def test_probe_exact_case_and_sse_assembly_without_network(tmp_path, monkeypatch, capsys, wrong_case, stream):
    output = tmp_path / "results"
    credential = tmp_path / "credential.txt"
    credential.write_text("fake-test-credential-only")
    with connect(output) as db:
        db.execute(
            "INSERT INTO attempts(stage,status,reserved_usd,settled_usd) VALUES(?,?,?,?)",
            ("text_seed", "passed", 0, 0),
        )
    _, expected = make_fixture(output, "a")
    actual = {**expected, "code": expected["code"].lower() if wrong_case else expected["code"]}
    text = json.dumps(actual)
    usage = {"promptTokenCount": 1000, "candidatesTokenCount": 40, "thoughtsTokenCount": 10}
    calls = []

    def handler(request):
        calls.append(request.url.path)
        if request.url.path.endswith(":countTokens"):
            return httpx.Response(200, json={"totalTokens": 1000})
        if stream:
            packets = [
                {"candidates": [{"content": {"parts": [{"text": text[:8]}]}}]},
                {
                    "candidates": [{"content": {"parts": [{"text": text[8:]}]}, "finishReason": "STOP"}],
                    "usageMetadata": usage,
                },
            ]
            data = "\n\n".join("data: " + json.dumps(p) for p in packets) + "\n\n"
            return httpx.Response(200, content=data, headers={"Content-Type": "text/event-stream"})
        return httpx.Response(
            200,
            json={
                "candidates": [{"content": {"parts": [{"text": text}]}, "finishReason": "STOP"}],
                "usageMetadata": usage,
            },
        )

    original_client = httpx.Client
    monkeypatch.setattr(
        probe_gemini.httpx,
        "Client",
        lambda **kwargs: original_client(transport=httpx.MockTransport(handler), **kwargs),
    )
    probe_gemini.run(
        SimpleNamespace(output_dir=output, key_file=credential, stage="image_a", timeout=120, stream=stream)
    )
    report = json.loads((output / "image_a.json").read_text(encoding="utf-8"))
    assert report["passed"] is (not wrong_case)
    assert report["content_valid"] is (not wrong_case)
    assert report["streaming"] is stream
    assert report["text"] == text
    assert report["estimated_usage_cost_usd"] == pytest.approx(estimate_usage(usage))
    assert len(calls) == 2  # One preflight and one dispatch, no hidden retry.
    assert "fake-test-credential-only" not in capsys.readouterr().out
    assert "fake-test-credential-only" not in (output / "image_a.json").read_text(encoding="utf-8")

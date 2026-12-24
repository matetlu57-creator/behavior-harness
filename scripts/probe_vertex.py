"""Two bounded standalone Vertex probes using isolated ADC; no application jobs."""

import argparse
import json
import time

import httpx

from scripts.probe_gemini import (
    build_payload,
    connect,
    estimate_usage,
    extract_response,
    reserve,
    safe_json,
    stamp,
)
from scripts.vertex_cloud import ROOT, access_token, endpoint, load_settings

OUTPUT = ROOT / "artifacts/vertex_probe_20261026"
PRICE_SOURCE = "https://cloud.google.com/vertex-ai/generative-ai/pricing"
# Verified separately for global Gemini 3.8 Flash standard requests on 2026-10-26.
# Introductory rates expire 2026-12-31; do not infer these from Developer API pricing.
INPUT_RATE = 0.75 / 1_000_000
OUTPUT_RATE = 3.75 / 1_000_000


def run(stage, directory=OUTPUT, transport=None):
    if stage not in {"text_original", "image_b_nonstream"}:
        raise ValueError("Only the two authorized text/synthetic-image stages are supported.")
    with connect(directory) as db:
        if db.execute("SELECT 1 FROM attempts WHERE stage=?", (stage,)).fetchone():
            raise ValueError("Stage already dispatched/reserved; automatic retries are forbidden.")
        if (
            stage.startswith("image_")
            and not db.execute(
                "SELECT 1 FROM attempts WHERE stage='text_original' AND status='passed'"
            ).fetchone()
        ):
            raise ValueError("Text must pass before the synthetic image probe.")
    settings = load_settings()
    token = access_token(settings)
    payload, expected = build_payload(stage, directory)
    base = endpoint(settings).removesuffix(":generateContent")
    report = {
        "stage": stage,
        "started_at": stamp(),
        "provider": "vertex_ai",
        "project_id": settings["project_id"],
        "model": settings["model"],
        "location": "global",
        "application_live_enabled": False,
        "automatic_retries": 0,
        "research_material_uploaded": False,
        "synthetic_image_uploaded": stage.startswith("image_"),
        "price_source": PRICE_SOURCE,
        "price_checked_on": "2026-10-26",
        "price_effective_through": "2026-12-31",
        "input_usd_per_million_tokens": INPUT_RATE * 1_000_000,
        "output_usd_per_million_tokens": OUTPUT_RATE * 1_000_000,
        "credit_application_verified": False,
    }
    with httpx.Client(
        headers={"Authorization": f"Bearer {token}"},
        timeout=httpx.Timeout(connect=10, read=120, write=20, pool=10),
        follow_redirects=False,
        trust_env=True,
        transport=transport,
    ) as client:
        counter = client.post(base + ":countTokens", json={"contents": payload["contents"]})
        if counter.status_code != 200:
            raise ValueError(f"Token preflight HTTP {counter.status_code}; no generation dispatched.")
        input_tokens = counter.json()["totalTokens"]
        if not isinstance(input_tokens, int) or not 0 <= input_tokens <= 4096:
            raise ValueError("Unexpected input size; no generation dispatched.")
        report["counted_content_tokens"] = input_tokens
        # Vertex countTokens counts contents only. Reserve extra for the tiny schema/config,
        # in addition to the shared 20% margin; this remains an estimate, not a billing cap.
        report["reserved_usd"] = reserve(
            directory,
            stage,
            input_tokens + 512,
            payload["generationConfig"]["maxOutputTokens"],
            input_rate=INPUT_RATE,
            output_rate=OUTPUT_RATE,
        )
        report["state"] = "outcome_unknown_no_retry"
        report["passed"] = False
        start = time.monotonic()
        try:
            with client.stream("POST", base + ":generateContent", json=payload) as response:
                report["http_status"] = response.status_code
                report["headers_seconds"] = round(time.monotonic() - start, 3)
                size, blocks = 0, []
                for block in response.iter_bytes():
                    size += len(block)
                    if size > 1024 * 1024 or time.monotonic() - start > 150:
                        raise ValueError("Response byte/deadline limit reached.")
                    blocks.append(block)
                body = json.loads(b"".join(blocks))
            report["state"] = "response_received"
            if response.status_code == 200:
                report.update(extract_response(body))
                try:
                    report["content_valid"] = json.loads(report["text"]) == expected
                except (ValueError, TypeError):
                    report["content_valid"] = False
                report["passed"] = report["finish_reason"] == "STOP" and report["content_valid"]
            else:
                error = body.get("error", {})
                report["error_status"] = error.get("status")
                report["error_code"] = error.get("code")
        except (httpx.HTTPError, OSError, ValueError) as error:
            report["error_type"] = type(error).__name__
        report["elapsed_seconds"] = round(time.monotonic() - start, 3)
        report["estimated_usage_cost_usd"] = estimate_usage(
            report.get("usage_metadata", {}), input_rate=INPUT_RATE, output_rate=OUTPUT_RATE
        )
        report["cost_is_provider_invoice"] = False
        redacted = safe_json(report).replace(token, "[REDACTED]")
        with connect(directory) as db:
            db.execute(
                "UPDATE attempts SET status=?,settled_usd=?,report=? WHERE stage=?",
                (
                    "passed" if report["passed"] else report["state"],
                    report["estimated_usage_cost_usd"],
                    redacted,
                    stage,
                ),
            )
        (directory / f"{stage}.json").write_text(redacted, encoding="utf-8")
        print(redacted, flush=True)
        return report["passed"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=["text_original", "image_b_nonstream"])
    args = parser.parse_args()
    try:
        return 0 if run(args.stage) else 2
    except (OSError, ValueError) as error:
        print(f"Probe stopped: {error}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

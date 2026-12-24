"""One bounded synthetic-video probe through Vertex AI and a private gs:// file URI."""

import argparse
import base64
import hashlib
import json
import re
import sqlite3
import subprocess
import time
from datetime import date, datetime, timezone
from pathlib import Path
from urllib.parse import quote

from mouse_harness import gcs_transport as gcs
from scripts.probe_gemini import connect, estimate_usage, extract_response, reserve, safe_json, stamp
from scripts.setup_cloud_storage import AUTHORIZED_PROJECT, CONFIG, credential_settings
from scripts.vertex_cloud import ROOT, access_token

OUTPUT = ROOT / "artifacts/gcs_video_probe_20261026"
ACCEPTANCE = ROOT / "artifacts/acceptance"
STAGE = "synthetic_video_gcs_v1"
PRICE_SOURCE = "https://cloud.google.com/vertex-ai/generative-ai/pricing"
# Independently verified Vertex global introductory rates on 2026-10-26, not Developer API rates.
INPUT_RATE = 0.75 / 1_000_000
OUTPUT_RATE = 3.75 / 1_000_000
PRICE_EFFECTIVE_THROUGH = date(2026, 12, 31)
COLORS = {"red", "green", "blue", "yellow", "black", "white"}


def valid_answer(value):
    return (
        isinstance(value, dict)
        and set(value) == {"color_order"}
        and isinstance(value["color_order"], list)
        and 2 <= len(value["color_order"]) <= 6
        and all(isinstance(color, str) and color in COLORS for color in value["color_order"])
    )


def validate_fixture(video, truth, acceptance_root=ACCEPTANCE):
    root = Path(acceptance_root).resolve(strict=True)
    video, truth = Path(video).resolve(strict=True), Path(truth).resolve(strict=True)
    if not video.is_relative_to(root) or not truth.is_relative_to(root) or video == truth:
        raise ValueError("Only a synthetic fixture inside artifacts/acceptance is permitted.")
    if (
        not video.is_file()
        or not truth.is_file()
        or not 0 < video.stat().st_size <= gcs.MAX_UPLOAD_BYTES
        or truth.stat().st_size > 16384
    ):
        raise ValueError("Synthetic fixture size/type is invalid.")
    expected = json.loads(truth.read_text(encoding="utf-8"))
    if (
        not isinstance(expected, dict)
        or set(expected) != {"fixture_type", "video_sha256", "expected"}
        or expected["fixture_type"] != "synthetic_video_only"
        or not valid_answer(expected["expected"])
        or not isinstance(expected["video_sha256"], str)
        or not re.fullmatch(r"[a-f0-9]{64}", expected["video_sha256"])
    ):
        raise ValueError("Synthetic truth manifest does not match the fixed probe contract.")
    digest = hashlib.sha256()
    with video.open("rb") as source:
        for block in iter(lambda: source.read(256 * 1024), b""):
            digest.update(block)
    if digest.hexdigest() != expected["video_sha256"]:
        raise ValueError("Synthetic video SHA-256 differs from its truth manifest.")
    return video, expected["expected"], digest.hexdigest()


def claim(directory, source_hash, name):
    with connect(directory) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS pipeline_guard(
            id INTEGER PRIMARY KEY CHECK(id=1), stage TEXT, state TEXT, source_sha256 TEXT,
            object_name TEXT, report TEXT, created_at TEXT)""")
        db.execute("BEGIN IMMEDIATE")
        if (
            db.execute("SELECT 1 FROM pipeline_guard").fetchone()
            or db.execute("SELECT 1 FROM attempts").fetchone()
        ):
            raise ValueError("This probe was already claimed/reserved; no automatic retry or extra stage.")
        db.execute(
            "INSERT INTO pipeline_guard VALUES(1,?,?,?,?,?,?)",
            (
                STAGE,
                "claimed_before_cloud_access",
                source_hash,
                name,
                None,
                stamp(),
            ),
        )


def save_report(directory, report, token, *, continuation=False):
    redacted = safe_json(report).replace(token, "[REDACTED]") if token else safe_json(report)
    with connect(directory) as db:
        db.execute("UPDATE pipeline_guard SET state=?,report=? WHERE id=1", (report["state"], redacted))
        db.execute(
            "UPDATE attempts SET status=?,settled_usd=?,report=? WHERE stage=?",
            (
                "passed" if report["passed"] else report["state"],
                report.get("estimated_usage_cost_usd"),
                redacted,
                STAGE,
            ),
        )
        if continuation:
            db.execute(
                "UPDATE preflight_continuation SET state=?,report=? WHERE id=1", (report["state"], redacted)
            )
    suffix = "_continuation" if continuation else ""
    (directory / f"{STAGE}{suffix}.json").write_text(redacted, encoding="utf-8")
    return json.loads(redacted)


def sanitize_usage(usage):
    if not isinstance(usage, dict):
        return {}
    keys = {
        "promptTokenCount",
        "candidatesTokenCount",
        "thoughtsTokenCount",
        "totalTokenCount",
        "toolUsePromptTokenCount",
        "cachedContentTokenCount",
    }
    if any(type(usage[k]) is not int or not 0 <= usage[k] <= 10_000_000 for k in keys & usage.keys()):
        return {}
    return {key: usage[key] for key in keys if key in usage}


def record_failure(report, phase, error):
    if isinstance(error, gcs.TransportError):
        report.update(
            state="outcome_unknown_no_retry"
            if phase == "generation"
            else f"{phase}_outcome_unknown_no_retry",
            error_type=error.state,
            failed_phase=phase,
        )
        if error.http_status is not None:
            report["http_status"] = error.http_status
    else:
        report.update(
            state="outcome_unknown_no_retry" if phase == "generation" else f"{phase}_stopped_no_retry",
            failed_phase=phase,
        )


def model_probe(client, settings, uri, expected, directory, report, token, *, continuation=False):
    """Shared one-shot generation path; each caller must hold its durable pipeline claim."""
    phase = "count_tokens"
    try:
        report["state"] = "count_tokens_preflight"
        save_report(directory, report, token, continuation=continuation)
        payload = gcs.video_payload(settings, uri)
        base = gcs.vertex_model_base(settings)
        counted = gcs.request_json(
            client, "POST", base + ":countTokens", json_body={"contents": payload["contents"]}
        )
        count = counted.get("totalTokens")
        if type(count) is not int or not 0 <= count <= 4096:
            raise ValueError("Token preflight exceeds the bounded synthetic-video allowance.")
        report["counted_content_tokens"] = count
        phase = "budget_reservation"
        # Vertex countTokens excludes schema/config. The shared reservation adds 20%.
        report["reserved_usd"] = reserve(
            directory,
            STAGE,
            count + 512,
            payload["generationConfig"]["maxOutputTokens"],
            input_rate=INPUT_RATE,
            output_rate=OUTPUT_RATE,
        )
        phase = "generation"
        report.update(state="outcome_unknown_no_retry", generation_calls=1)
        save_report(directory, report, token, continuation=continuation)
        body = gcs.request_json(client, "POST", base + ":generateContent", json_body=payload)
        report.update(state="response_received", http_status=200)
        extracted = extract_response(body)
        finish = extracted.get("finish_reason")
        report["finish_reason"] = (
            finish if isinstance(finish, str) and re.fullmatch(r"[A-Z_]{1,40}", finish) else "UNRECOGNIZED"
        )
        try:
            actual = json.loads(extracted["text"])
        except (ValueError, TypeError):
            actual = None
        report["content_valid"] = valid_answer(actual) and actual == expected
        if valid_answer(actual):
            report["actual"] = actual
        report["usage_metadata"] = sanitize_usage(extracted.get("usage_metadata"))
        report["estimated_usage_cost_usd"] = estimate_usage(
            report["usage_metadata"],
            input_rate=INPUT_RATE,
            output_rate=OUTPUT_RATE,
        )
        cost = report["estimated_usage_cost_usd"]
        report["budget_reservation_exceeded"] = cost is not None and cost > report["reserved_usd"]
        report["passed"] = report["finish_reason"] == "STOP" and report["content_valid"]
    except (
        gcs.TransportError,
        OSError,
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        IndexError,
        sqlite3.Error,
    ) as error:
        # The original error text/response can contain credentials; retain static evidence only.
        record_failure(report, phase, error)


def claim_continuation(directory, settings, source_hash, size):
    """Only an HTTP400 preflight before any generation can receive one explicit continuation."""
    prior_path = directory / f"{STAGE}.json"
    if not prior_path.is_file() or prior_path.stat().st_size > 16384:
        raise ValueError("Original preflight failure receipt is required.")
    prior_bytes = prior_path.read_bytes()
    prior = json.loads(prior_bytes)
    required = {
        "stage": STAGE,
        "provider": "vertex_ai",
        "route": gcs.ROUTE,
        "project_id": settings["project_id"],
        "model": settings["model"],
        "location": "global",
        "bucket_name": settings["bucket_name"],
        "bucket_location": settings["bucket_location"],
        "source_sha256": source_hash,
        "source_bytes": size,
        "generation_calls": 0,
        "synthetic_video_uploaded": True,
        "upload_requests": 1,
        "failed_phase": "count_tokens",
        "http_status": 400,
        "state": "count_tokens_outcome_unknown_no_retry",
        "error_type": "http_error_no_retry",
        "passed": False,
        "research_material_uploaded": False,
        "application_live_enabled": False,
    }
    if (
        not isinstance(prior, dict)
        or any(type(prior.get(k)) is not type(v) or prior[k] != v for k, v in required.items())
        or "reserved_usd" in prior
    ):
        raise ValueError("Only the exact uploaded/no-generation HTTP400 preflight state may continue.")
    prior_hash = hashlib.sha256(prior_bytes).hexdigest()
    with connect(directory) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS preflight_continuation(
            id INTEGER PRIMARY KEY CHECK(id=1), original_report_sha256 TEXT, original_report TEXT,
            state TEXT, report TEXT, claimed_at TEXT)""")
        db.execute("BEGIN IMMEDIATE")
        guard = db.execute("SELECT * FROM pipeline_guard WHERE id=1").fetchone()
        if (
            db.execute("SELECT 1 FROM attempts").fetchone()
            or db.execute("SELECT 1 FROM preflight_continuation").fetchone()
            or guard is None
            or guard["stage"] != STAGE
            or guard["source_sha256"] != source_hash
            or guard["state"] != prior["state"]
            or json.loads(guard["report"] or "null") != prior
            or prior.get("file_uri") != gcs.file_uri(settings, guard["object_name"])
        ):
            raise ValueError("Continuation already claimed or original pipeline/attempt state differs.")
        # The preserved original bytes/hash make the previous failure reviewable after state advances.
        db.execute(
            "INSERT INTO preflight_continuation VALUES(1,?,?,?,?,?)",
            (
                prior_hash,
                prior_bytes.decode("utf-8"),
                "manual_continuation_claimed",
                None,
                stamp(),
            ),
        )
        db.execute("UPDATE pipeline_guard SET state='manual_continuation_claimed' WHERE id=1")
    report = {
        key: value
        for key, value in prior.items()
        if key not in {"failed_phase", "http_status", "error_type", "elapsed_seconds"}
    }
    continued_at = stamp()
    report.update(
        state="manual_continuation_claimed",
        manual_continuation=True,
        continued_at=continued_at,
        original_started_at=prior["started_at"],
        started_at=continued_at,
        prior_report_sha256=prior_hash,
        prior_report_file=prior_path.name,
        upload_reused=True,
        prior_upload_requests=1,
        upload_requests=0,
    )
    return report


def verify_uploaded_object(client, settings, uri, video):
    if gcs.inspect_bucket(client, settings)["state"] != "ready":
        raise gcs.TransportError("private_bucket_not_verified")
    prefix = f"gs://{settings['bucket_name']}/"
    name = uri.removeprefix(prefix)
    if uri != gcs.file_uri(settings, name):
        raise ValueError("Continuation object is outside the persisted private bucket.")
    digest = hashlib.md5(usedforsecurity=False)
    with video.open("rb") as source:
        for block in iter(lambda: source.read(256 * 1024), b""):
            digest.update(block)
    body = gcs.request_json(
        client,
        "GET",
        f"https://storage.googleapis.com/storage/v1/b/{settings['bucket_name']}/o/{quote(name, safe='')}",
        params={"fields": "bucket,name,generation,size,md5Hash"},
    )
    if (
        body.get("bucket") != settings["bucket_name"]
        or body.get("name") != name
        or str(body.get("size")) != str(video.stat().st_size)
        or body.get("md5Hash") != base64.b64encode(digest.digest()).decode("ascii")
        or not re.fullmatch(r"[1-9]\d*", str(body.get("generation", "")))
    ):
        raise gcs.TransportError("existing_object_receipt_unverified_no_retry")
    return str(body["generation"])


def resume_preflight(
    video, truth, directory=OUTPUT, transport=None, *, config_path=CONFIG, acceptance_root=ACCEPTANCE
):
    if datetime.now(timezone.utc).date() > PRICE_EFFECTIVE_THROUGH:
        raise ValueError("Verified Vertex introductory prices expired; reverify before dispatch.")
    settings = gcs.load_config(config_path)
    if settings["project_id"] != AUTHORIZED_PROJECT:
        raise ValueError("The standalone probe is restricted to the explicitly selected Cloud project.")
    video, expected, source_hash = validate_fixture(video, truth, acceptance_root)
    directory = Path(directory)
    report = claim_continuation(directory, settings, source_hash, video.stat().st_size)
    token, phase, started = "", "authentication", time.monotonic()
    try:
        token = access_token(credential_settings(settings))
        save_report(directory, report, token, continuation=True)
        with gcs.create_client(token, transport) as client:
            phase = "object_verification"
            report["reused_object_generation"] = verify_uploaded_object(
                client, settings, report["file_uri"], video
            )
            report["reused_object_verified"] = True
            model_probe(
                client, settings, report["file_uri"], expected, directory, report, token, continuation=True
            )
    except (
        gcs.TransportError,
        OSError,
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        IndexError,
        sqlite3.Error,
        subprocess.TimeoutExpired,
    ) as error:
        record_failure(report, phase, error)
    report["elapsed_seconds"] = round(time.monotonic() - started, 3)
    return save_report(directory, report, token, continuation=True)


def run(video, truth, directory=OUTPUT, transport=None, *, config_path=CONFIG, acceptance_root=ACCEPTANCE):
    if datetime.now(timezone.utc).date() > PRICE_EFFECTIVE_THROUGH:
        raise ValueError("Verified Vertex introductory prices expired; reverify before dispatch.")
    settings = gcs.load_config(config_path)
    if settings["project_id"] != AUTHORIZED_PROJECT:
        raise ValueError("The standalone probe is restricted to the explicitly selected Cloud project.")
    video, expected, source_hash = validate_fixture(video, truth, acceptance_root)
    directory = Path(directory)
    name = gcs.object_name()
    claim(directory, source_hash, name)
    report = {
        "stage": STAGE,
        "started_at": stamp(),
        "provider": "vertex_ai",
        "route": gcs.ROUTE,
        "project_id": settings["project_id"],
        "model": settings["model"],
        "location": "global",
        "bucket_name": settings["bucket_name"],
        "bucket_location": settings["bucket_location"],
        "file_uri": gcs.file_uri(settings, name),
        "source_sha256": source_hash,
        "source_bytes": video.stat().st_size,
        "application_live_enabled": False,
        "research_material_uploaded": False,
        "synthetic_video_uploaded": False,
        "automatic_retries": 0,
        "max_generation_calls": 1,
        "generation_calls": 0,
        "upload_requests": 0,
        "state": "claimed_before_cloud_access",
        "passed": False,
        "price_source": PRICE_SOURCE,
        "price_checked_on": "2026-10-26",
        "price_effective_through": PRICE_EFFECTIVE_THROUGH.isoformat(),
        "input_usd_per_million_tokens": INPUT_RATE * 1_000_000,
        "output_usd_per_million_tokens": OUTPUT_RATE * 1_000_000,
        "app_side_budget_usd": 0.02,
        "cost_is_provider_invoice": False,
        "credit_application_verified": False,
    }
    phase, token, start = "authentication", "", time.monotonic()
    try:
        token = access_token(credential_settings(settings))
        with gcs.create_client(token, transport) as client:
            phase = "upload"
            report["state"] = "upload_preflight"
            save_report(directory, report, token)

            def mark_upload_dispatched(_):
                report.update(state="upload_outcome_unknown_no_retry", upload_requests=1)
                save_report(directory, report, token)

            uri = gcs.upload_file(
                client,
                settings,
                video,
                object_id=name,
                expected_sha256=source_hash,
                before_dispatch=mark_upload_dispatched,
            )
            report.update(synthetic_video_uploaded=True, file_uri=uri)
            model_probe(client, settings, uri, expected, directory, report, token)
    except (
        gcs.TransportError,
        OSError,
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        IndexError,
        sqlite3.Error,
        subprocess.TimeoutExpired,
    ) as error:
        record_failure(report, phase, error)
    report["elapsed_seconds"] = round(time.monotonic() - start, 3)
    return save_report(directory, report, token)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["run", "resume-preflight"])
    parser.add_argument("--video", type=Path, required=True)
    parser.add_argument("--truth", type=Path, required=True)
    args = parser.parse_args()
    try:
        action = resume_preflight if args.action == "resume-preflight" else run
        report = action(args.video, args.truth)
        print(safe_json(report), flush=True)
        return 0 if report["passed"] else 2
    except (OSError, ValueError, sqlite3.Error):
        print(
            "Synthetic GCS probe stopped before dispatch; check its fixed input contract and local ledger. No automatic retry."
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

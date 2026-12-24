"""Plan, read, or explicitly create one private temporary bucket; no inference calls."""

import argparse
import hashlib
import json
import sqlite3
import subprocess
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from mouse_harness import gcs_transport as gcs
from scripts.vertex_cloud import ROOT, access_token, load_settings

CONFIG = ROOT / "data/cloud_storage.json"
LEDGER = ROOT / "data/cloud_storage_setup.sqlite3"
AUTHORIZED_PROJECT = "example-harness-project"


def stamp():
    return datetime.now(timezone.utc).isoformat()


def plan(config_path=CONFIG):
    settings = gcs.prepare_config(AUTHORIZED_PROJECT, config_path)
    return {
        **gcs.read_status(settings),
        "action": "plan",
        "cloud_write_requests": 0,
        "generation_calls": 0,
        "proposed_bucket_body": gcs.bucket_body(settings),
        "local_config_path": str(Path(config_path).resolve()),
        "note": "Lifecycle age=1 is asynchronous eligibility, not an exact 24-hour deletion deadline. Soft delete is disabled for this new temporary synthetic-probe bucket only.",
    }


def credential_settings(settings):
    provider = load_settings()
    if provider["project_id"] != AUTHORIZED_PROJECT or provider["project_id"] != settings["project_id"]:
        raise ValueError("Cloud Storage and isolated Vertex authentication projects differ.")
    return provider


def read_cloud_status(config_path=CONFIG, transport=None):
    settings = gcs.load_config(config_path)
    token = access_token(credential_settings(settings))
    report = {
        **gcs.read_status(settings),
        "action": "read-status",
        "checked_at": stamp(),
        "cloud_write_requests": 0,
        "generation_calls": 0,
    }
    with gcs.create_client(token, transport) as client:
        try:
            report.update(gcs.inspect_bucket(client, settings))
        except gcs.TransportError as error:
            report.update(state=error.state, http_status=error.http_status)
    report["cloud_access_verified"] = report["state"] == "ready"
    return report


@contextmanager
def ledger(path):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=10)
    db.execute("""CREATE TABLE IF NOT EXISTS bucket_creation(
        id INTEGER PRIMARY KEY CHECK(id=1), bucket TEXT, config_sha256 TEXT,
        state TEXT, dispatched_at TEXT, report TEXT)""")
    try:
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def apply(confirm_project, confirm_bucket, *, config_path=CONFIG, ledger_path=LEDGER, transport=None):
    settings = gcs.load_config(config_path)
    if (
        confirm_project != AUTHORIZED_PROJECT
        or confirm_project != settings["project_id"]
        or confirm_bucket != settings["bucket_name"]
    ):
        raise ValueError("Apply requires the exact planned project and bucket names.")
    with ledger(ledger_path) as db:
        if db.execute("SELECT 1 FROM bucket_creation").fetchone():
            raise ValueError(
                "Bucket creation was already dispatched/reserved. Use read-status; no automatic retry."
            )
    token = access_token(credential_settings(settings))
    report = {
        **gcs.read_status(settings),
        "action": "apply",
        "started_at": stamp(),
        "cloud_write_requests": 0,
        "generation_calls": 0,
    }
    with gcs.create_client(token, transport) as client:
        before = gcs.inspect_bucket(client, settings)
        if before["state"] == "ready":
            return {**report, **before, "cloud_access_verified": True, "existing_bucket_unchanged": True}
        if before["state"] != "bucket_missing":
            raise ValueError("Existing bucket configuration differs; no changes were made.")
        fingerprint = hashlib.sha256(json.dumps(settings, sort_keys=True).encode()).hexdigest()
        with ledger(ledger_path) as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM bucket_creation").fetchone():
                raise ValueError("A competing creation was reserved. Use read-status; no automatic retry.")
            # Commit before POST: even a crash or missing response blocks another creation.
            db.execute(
                "INSERT INTO bucket_creation VALUES(1,?,?,?,?,?)",
                (
                    settings["bucket_name"],
                    fingerprint,
                    "create_outcome_unknown_no_retry",
                    stamp(),
                    None,
                ),
            )
        report.update(state="create_outcome_unknown_no_retry", cloud_write_requests=1)
        try:
            gcs.request_json(
                client,
                "POST",
                "https://storage.googleapis.com/storage/v1/b",
                params={"project": settings["project_id"]},
                json_body=gcs.bucket_body(settings),
            )
            report.update(gcs.inspect_bucket(client, settings))
            report["cloud_access_verified"] = report["state"] == "ready"
        except gcs.TransportError as error:
            report.update(error_type=error.state, http_status=error.http_status)
        serialized = json.dumps(report, indent=2).replace(token, "[REDACTED]")
        with ledger(ledger_path) as db:
            db.execute(
                "UPDATE bucket_creation SET state=?,report=? WHERE id=1", (report["state"], serialized)
            )
    return json.loads(serialized)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["plan", "read-status", "apply"])
    parser.add_argument("--confirm-project")
    parser.add_argument("--confirm-bucket")
    args = parser.parse_args()
    try:
        if args.action == "plan":
            report = plan()
        elif args.action == "read-status":
            report = read_cloud_status()
        else:
            report = apply(args.confirm_project, args.confirm_bucket)
        if args.action != "plan":
            directory = ROOT / "artifacts/cloud_storage_setup"
            directory.mkdir(parents=True, exist_ok=True)
            target = directory / (
                datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S_%fZ") + f"_{args.action}.json"
            )
            target.write_text(json.dumps(report, indent=2), encoding="utf-8")
        print(json.dumps(report, indent=2))
        return 0 if args.action == "plan" or report["state"] == "ready" else 2
    except (OSError, ValueError, sqlite3.Error, subprocess.TimeoutExpired):
        # CLI/HTTP exception text can contain credentials or authorization URLs.
        print(
            "Cloud Storage setup stopped; inspect the local sanitized ledger and read-status. No automatic retry."
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

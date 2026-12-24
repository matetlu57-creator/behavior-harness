"""Isolated local ADC setup and read-only Cloud checks; never dispatch inference."""

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import zipfile
from datetime import datetime, timezone
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
SETTINGS = ROOT / "data/vertex_provider.json"
AUTH_DIR = ROOT / "data/private/cloudsdk"
TOOLS = ROOT / "artifacts/tools"
CLI_VERSION = "590.0.1"
ARCHIVE = f"google-cloud-cli-{CLI_VERSION}-windows-x86_64.zip"
ARCHIVE_SHA256 = "1a2891fe481b8e2f9c54db8e5aacfcd6b6d589688ecef0ca5d988631fa0ebcf0"
CLI_DIR = TOOLS / f"gcloud-{CLI_VERSION}"
PROJECT_PATTERN = re.compile(r"[a-z][a-z0-9-]{4,28}[a-z0-9]\Z")


def configure(project_id, path=SETTINGS):
    if not PROJECT_PATTERN.fullmatch(project_id):
        raise ValueError("A Google Cloud project ID is required, not its display name.")
    settings = {
        "provider": "vertex_ai",
        "project_id": project_id,
        "location": "global",
        "model": "gemini-3.8-flash",
        "authentication": "isolated_gcloud_adc",
        "read_timeout_seconds": 120,
        "automatic_retries": 0,
        "streaming": False,
        "live_analysis_enabled": False,
    }
    if path.exists():
        if json.loads(path.read_text(encoding="utf-8")) != settings:
            raise ValueError("Existing configuration differs; review it before replacing it.")
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("x", encoding="utf-8") as file:
            json.dump(settings, file, indent=2)
    return settings


def load_settings():
    settings = json.loads(SETTINGS.read_text(encoding="utf-8"))
    # Revalidate the complete fixed configuration before constructing URLs or commands.
    return configure(settings["project_id"])


def endpoint(settings):
    return (
        "https://aiplatform.googleapis.com/v1/projects/"
        f"{settings['project_id']}/locations/global/publishers/google/models/"
        "gemini-3.8-flash:generateContent"
    )


def cli_environment():
    environment = os.environ.copy()
    # Inherited SDK properties can select another account, credential file or
    # impersonated service account even when CLOUDSDK_CONFIG is isolated.
    for name in list(environment):
        if name.upper().startswith("CLOUDSDK_") or name.upper() in {
            "GOOGLE_APPLICATION_CREDENTIALS",
            "GOOGLE_CLOUD_QUOTA_PROJECT",
        }:
            environment.pop(name)
    environment.update(
        CLOUDSDK_CONFIG=str(AUTH_DIR),
        CLOUDSDK_PYTHON=sys.executable,
        CLOUDSDK_CORE_DISABLE_USAGE_REPORTING="true",
        CLOUDSDK_COMPONENT_MANAGER_DISABLE_UPDATE_CHECK="true",
        CLOUDSDK_CORE_LOG_HTTP="false",
    )
    return environment


def extract_cli(archive, destination):
    if hashlib.sha256(archive.read_bytes()).hexdigest() != ARCHIVE_SHA256:
        raise ValueError("Cloud CLI archive checksum mismatch; nothing extracted.")
    with zipfile.ZipFile(archive) as bundle:
        for item in bundle.infolist():
            # Validate components without 30,000 Windows filesystem resolve calls.
            name = item.orig_filename
            if name.startswith("/") or "\\" in name or ":" in name or ".." in name.split("/"):
                raise ValueError("Unsafe archive member; nothing extracted.")
        for item in bundle.infolist():
            if (item.external_attr >> 16) & 0o170000 == 0o120000:
                # Official Windows archive includes six optional gsutil doc/test links.
                # Skip links entirely instead of recreating them on the host.
                continue
            bundle.extract(item, destination)


def cli_path():
    if os.name != "nt":
        raise ValueError("This isolated login helper currently supports Windows only.")
    cli = CLI_DIR / "google-cloud-sdk/bin/gcloud.cmd"
    if not cli.is_file():
        raise ValueError("Cloud CLI is not prepared. Run the documented local setup first.")
    return cli


def secure_auth_directory():
    result = subprocess.run(
        [
            "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(ROOT / "scripts/protect-cloud-auth.ps1"),
        ],
        capture_output=True,
        timeout=60,
    )
    if result.returncode:
        raise ValueError("Could not secure the local credential directory; authentication stopped.")


def login(settings):
    if (AUTH_DIR / "application_default_credentials.json").exists():
        raise ValueError("Isolated ADC already exists. Run check; existing credentials were preserved.")
    AUTH_DIR.mkdir(parents=True, exist_ok=True)
    secure_auth_directory()
    print("Complete Google's sign-in and consent in your browser. Do not send tokens or keys in chat.")
    return subprocess.call(
        [str(cli_path()), "auth", "application-default", "login", f"--project={settings['project_id']}"],
        env=cli_environment(),
    )


def access_token(settings):
    if not (AUTH_DIR / "application_default_credentials.json").is_file():
        raise ValueError("Google login is required. Double-click vertex-login.cmd.")
    secure_auth_directory()
    result = subprocess.run(
        [
            str(cli_path()),
            "auth",
            "application-default",
            "print-access-token",
            f"--project={settings['project_id']}",
        ],
        env=cli_environment(),
        capture_output=True,
        text=True,
        timeout=60,
    )
    token = result.stdout.strip()
    if result.returncode or not token or any(c.isspace() for c in token):
        # Never forward subprocess output: it can contain credentials or auth URLs.
        raise ValueError("ADC token refresh failed. No token or CLI output was recorded.")
    return token


def check_cloud(settings, token, transport=None):
    report = {
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "project_id": settings["project_id"],
        "configured_model": settings["model"],
        "generation_calls": 0,
        "model_access_verified": False,
        "credit_balance_verified": False,
        "live_analysis_enabled": False,
        "checks": {},
    }
    project_id = settings["project_id"]
    urls = {
        "project": f"https://cloudresourcemanager.googleapis.com/v3/projects/{project_id}",
        "billing": f"https://cloudbilling.googleapis.com/v1/projects/{project_id}/billingInfo",
    }
    with httpx.Client(
        headers={"Authorization": f"Bearer {token}"},
        timeout=httpx.Timeout(30, connect=10),
        follow_redirects=False,
        trust_env=True,
        transport=transport,
    ) as client:
        for name in ("project", "billing", "vertex_api"):
            if name == "vertex_api":
                number = report["checks"]["project"].get("project_number")
                if not number:
                    report["checks"][name] = {"state": "unknown_project_number"}
                    continue
                urls[name] = (
                    f"https://serviceusage.googleapis.com/v1/projects/{number}/services/aiplatform.googleapis.com"
                )
            try:
                response = client.get(urls[name])
                item = {"http_status": response.status_code, "state": "unverified"}
                if response.status_code == 200:
                    body = response.json()
                    if name == "project":
                        match = re.fullmatch(r"projects/(\d+)", body.get("name", ""))
                        if match and body.get("projectId") == project_id:
                            item.update(state=body.get("state"), project_number=match[1])
                    elif name == "billing":
                        item["billing_enabled"] = body.get("billingEnabled") is True
                    else:
                        item["state"] = body.get("state")
                report["checks"][name] = item
            except (httpx.HTTPError, ValueError):
                # Whitelist evidence fields; never serialize headers, tokens or error bodies.
                report["checks"][name] = {"state": "request_failed_no_retry"}
    checks = report["checks"]
    report["infrastructure_ready"] = (
        checks["project"].get("state") == "ACTIVE"
        and checks["billing"].get("billing_enabled") is True
        and checks["vertex_api"].get("state") == "ENABLED"
    )
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["configure", "status", "login", "check"])
    parser.add_argument("--project-id")
    args = parser.parse_args()
    try:
        if args.action == "configure":
            if not args.project_id:
                parser.error("configure requires --project-id")
            settings = configure(args.project_id)
        else:
            settings = load_settings()
        if args.action == "login":
            return login(settings)
        if args.action == "check":
            report = check_cloud(settings, access_token(settings))
            directory = ROOT / "artifacts/vertex_setup"
            directory.mkdir(parents=True, exist_ok=True)
            path = directory / (datetime.now(timezone.utc).strftime("check_%Y%m%dT%H%M%S_%fZ.json"))
            path.write_text(json.dumps(report, indent=2), encoding="utf-8")
            print(json.dumps(report, indent=2))
            return 0 if report["infrastructure_ready"] else 2
        print(
            json.dumps(
                {
                    **settings,
                    "endpoint": endpoint(settings),
                    "cli_prepared": (CLI_DIR / "google-cloud-sdk/bin/gcloud.cmd").is_file(),
                    "adc_file_present": (AUTH_DIR / "application_default_credentials.json").is_file(),
                    "cloud_access_verified": False,
                    "generation_calls": 0,
                },
                indent=2,
            )
        )
        return 0
    except (OSError, ValueError, KeyError, subprocess.TimeoutExpired) as error:
        # Known errors have static messages; OS exceptions may expose only local paths.
        print(f"Setup stopped: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

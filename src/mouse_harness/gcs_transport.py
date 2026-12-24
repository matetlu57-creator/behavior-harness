"""Private, bounded Cloud Storage transport; never dispatches application analysis jobs."""

import base64
import hashlib
import json
import re
import secrets
import time
from pathlib import Path

import httpx

ROUTE = "vertex_gcs_file_uri"
MODEL = "gemini-3.8-flash"
MAX_UPLOAD_BYTES = 100 * 1024 * 1024
PROJECT_PATTERN = re.compile(r"[a-z][a-z0-9-]{4,28}[a-z0-9]\Z")
OBJECT_PATTERN = re.compile(r"synthetic-probes/[a-f0-9]{32}/fixture\.mp4\Z")
CONFIG_KEYS = {
    "schema_version",
    "provider",
    "user_selected_route",
    "project_id",
    "bucket_name",
    "bucket_location",
    "storage_class",
    "vertex_location",
    "model",
    "lifecycle_delete_days",
    "uniform_bucket_level_access",
    "public_access_prevention",
    "soft_delete_seconds",
    "upload_max_bytes",
    "automatic_retries",
    "live_analysis_enabled",
}


class TransportError(ValueError):
    """Static error evidence without request, response body, token or upload URL."""

    def __init__(self, state, http_status=None, *, cause_type=None, request_context=None):
        self.state = state
        self.http_status = http_status
        self.cause_type = cause_type
        self.request_context = request_context
        super().__init__(state)


def validate_config(settings):
    if not isinstance(settings, dict) or set(settings) != CONFIG_KEYS:
        raise ValueError("Invalid Cloud Storage configuration fields.")
    project = settings.get("project_id")
    if not isinstance(project, str) or not PROJECT_PATTERN.fullmatch(project):
        raise ValueError("A project ID is required.")
    expected = {
        "schema_version": 1,
        "provider": "vertex_ai",
        "user_selected_route": ROUTE,
        "bucket_location": "US-CENTRAL1",
        "storage_class": "STANDARD",
        "vertex_location": "global",
        "model": MODEL,
        "lifecycle_delete_days": 1,
        "uniform_bucket_level_access": True,
        "public_access_prevention": "enforced",
        "soft_delete_seconds": 0,
        "upload_max_bytes": MAX_UPLOAD_BYTES,
        "automatic_retries": 0,
        "live_analysis_enabled": False,
    }
    # Exact types reject bool-as-int and values that only compare equal.
    if any(type(settings.get(k)) is not type(v) or settings[k] != v for k, v in expected.items()):
        raise ValueError("Cloud Storage safety configuration differs from the approved route.")
    bucket = settings.get("bucket_name")
    if not isinstance(bucket, str) or not re.fullmatch(
        re.escape(project) + r"-mh-video-[a-f0-9]{12}", bucket
    ):
        raise ValueError("Bucket must use the persisted project-scoped generated name.")
    return dict(settings)


def prepare_config(project_id, path):
    """Persist one random bucket name locally before any cloud request; never replace it."""
    path = Path(path)
    if path.exists():
        settings = load_config(path)
        if settings["project_id"] != project_id:
            raise ValueError("Existing Cloud Storage project differs; nothing replaced.")
        return settings
    settings = {
        "schema_version": 1,
        "provider": "vertex_ai",
        "user_selected_route": ROUTE,
        "project_id": project_id,
        "bucket_name": f"{project_id}-mh-video-{secrets.token_hex(6)}",
        "bucket_location": "US-CENTRAL1",
        "storage_class": "STANDARD",
        "vertex_location": "global",
        "model": MODEL,
        "lifecycle_delete_days": 1,
        "uniform_bucket_level_access": True,
        "public_access_prevention": "enforced",
        "soft_delete_seconds": 0,
        "upload_max_bytes": MAX_UPLOAD_BYTES,
        "automatic_retries": 0,
        "live_analysis_enabled": False,
    }
    validate_config(settings)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with path.open("x", encoding="utf-8") as output:
            json.dump(settings, output, indent=2)
            output.write("\n")
    except FileExistsError:
        # A competing plan won. Reuse only its validated project-scoped name.
        return prepare_config(project_id, path)
    return settings


def load_config(path):
    with Path(path).open(encoding="utf-8") as source:
        return validate_config(json.load(source))


def read_status(config):
    """Local whitelist for the UI; configuration alone never proves cloud readiness."""
    try:
        settings = validate_config(config) if isinstance(config, dict) else load_config(config)
    except FileNotFoundError:
        return {"configured": False, "state": "not_configured", "application_live_enabled": False}
    except (OSError, ValueError, TypeError):
        return {"configured": False, "state": "invalid_configuration", "application_live_enabled": False}
    return {
        "configured": True,
        "state": "configured_cloud_unverified",
        "provider": settings["provider"],
        "route": settings["user_selected_route"],
        "project_id": settings["project_id"],
        "bucket_name": settings["bucket_name"],
        "bucket_location": settings["bucket_location"],
        "vertex_location": settings["vertex_location"],
        "model": settings["model"],
        "lifecycle_delete_days": settings["lifecycle_delete_days"],
        "soft_delete_seconds": settings["soft_delete_seconds"],
        "uniform_bucket_level_access_requested": True,
        "public_access_prevention_requested": "enforced",
        "private_bucket_verified": False,
        "cloud_access_verified": False,
        "application_live_enabled": False,
        "automatic_retries": 0,
        "upload_max_bytes": settings["upload_max_bytes"],
    }


def create_client(token, transport=None):
    if not isinstance(token, str) or not token or any(c.isspace() for c in token):
        raise ValueError("Invalid in-memory access token.")
    return httpx.Client(
        headers={"Authorization": f"Bearer {token}"},
        timeout=httpx.Timeout(connect=10, read=120, write=120, pool=10),
        verify=True,
        follow_redirects=False,
        trust_env=True,
        transport=transport,
    )


def request_json(
    client,
    method,
    url,
    *,
    params=None,
    json_body=None,
    content=None,
    headers=None,
    max_response_seconds=150,
    array_response=False,
):
    """All callers construct fixed official endpoints; redirects never receive credentials."""
    parsed = httpx.URL(url)
    if (
        parsed.scheme != "https"
        or parsed.host
        not in {"storage.googleapis.com", "cloudresourcemanager.googleapis.com", "aiplatform.googleapis.com"}
        or parsed.port not in {None, 443}
        or parsed.userinfo
        or parsed.fragment
    ):
        raise TransportError("unapproved_endpoint")
    metadata_read = method == "GET" and parsed.host in {
        "storage.googleapis.com",
        "cloudresourcemanager.googleapis.com",
    }
    request_context = {
        "method": method,
        "host": parsed.host,
        "operation": "project_metadata"
        if parsed.host == "cloudresourcemanager.googleapis.com"
        else "object_metadata"
        if "/o/" in parsed.path
        else "storage_metadata"
        if metadata_read
        else "google_json_request",
    }
    response_status = None
    started = time.monotonic()
    try:
        with client.stream(
            method,
            url,
            params=params,
            json=json_body,
            content=content,
            headers=headers,
            follow_redirects=False,
        ) as response:
            response_status = response.status_code
            blocks, size = [], 0
            for block in response.iter_bytes():
                size += len(block)
                if (
                    size > (16 if array_response else 1) * 1024 * 1024
                    or max_response_seconds is not None
                    and time.monotonic() - started > max_response_seconds
                ):
                    raise TransportError("response_limit_no_retry", response.status_code)
                blocks.append(block)
            if response.status_code not in {200, 201}:
                raise TransportError("http_error_no_retry", response.status_code)
            body = json.loads(b"".join(blocks))
            if not isinstance(body, list if array_response else dict):
                raise TransportError("invalid_response_no_retry", response.status_code)
            return body
    except TransportError as exc:
        exc.request_context = request_context
        raise
    except (httpx.HTTPError, OSError, ValueError) as exc:
        raise TransportError(
            "metadata_read_failed_no_retry" if metadata_read else "request_outcome_unknown_no_retry",
            response_status,
            cause_type=type(exc).__name__,
            request_context=request_context,
        ) from None


def bucket_body(settings):
    settings = validate_config(settings)
    return {
        "name": settings["bucket_name"],
        "location": settings["bucket_location"],
        "storageClass": "STANDARD",
        "iamConfiguration": {
            "uniformBucketLevelAccess": {"enabled": True},
            "publicAccessPrevention": "enforced",
        },
        "lifecycle": {"rule": [{"action": {"type": "Delete"}, "condition": {"age": 1}}]},
        "softDeletePolicy": {"retentionDurationSeconds": "0"},
        "versioning": {"enabled": False},
    }


def inspect_bucket(client, settings):
    """Read-only project binding and effective private/retention settings."""
    settings = validate_config(settings)
    project = request_json(
        client,
        "GET",
        f"https://cloudresourcemanager.googleapis.com/v3/projects/{settings['project_id']}",
        params={"fields": "name,projectId,state"},
    )
    number = re.fullmatch(r"projects/(\d+)", str(project.get("name", "")))
    if not number or project.get("projectId") != settings["project_id"] or project.get("state") != "ACTIVE":
        raise TransportError("project_binding_unverified")
    try:
        body = request_json(
            client,
            "GET",
            f"https://storage.googleapis.com/storage/v1/b/{settings['bucket_name']}",
            params={
                "fields": "name,projectNumber,location,storageClass,iamConfiguration,lifecycle,softDeletePolicy,versioning,retentionPolicy"
            },
        )
    except TransportError as error:
        if error.http_status == 404:
            return {"state": "bucket_missing", "private_bucket_verified": False}
        raise
    private = body.get("iamConfiguration", {})
    if not isinstance(private, dict):
        raise TransportError("invalid_bucket_response_no_retry")
    uniform = private.get("uniformBucketLevelAccess", {})
    soft_delete = body.get("softDeletePolicy", {})
    versioning = body.get("versioning", {})
    if not all(isinstance(value, dict) for value in (uniform, soft_delete, versioning)):
        raise TransportError("invalid_bucket_response_no_retry")
    matched = (
        body.get("name") == settings["bucket_name"]
        and str(body.get("projectNumber")) == number[1]
        and str(body.get("location", "")).upper() == settings["bucket_location"]
        and body.get("storageClass") == "STANDARD"
        and uniform.get("enabled") is True
        and private.get("publicAccessPrevention") == "enforced"
        and body.get("lifecycle") == bucket_body(settings)["lifecycle"]
        and str(soft_delete.get("retentionDurationSeconds")) == "0"
        and versioning.get("enabled", False) is False
        and not body.get("retentionPolicy")
    )
    return {
        "state": "ready" if matched else "bucket_configuration_mismatch",
        "private_bucket_verified": matched,
        "project_binding_verified": str(body.get("projectNumber")) == number[1],
        "observed_uniform_bucket_level_access": uniform.get("enabled") is True,
        "observed_public_access_prevention_enforced": private.get("publicAccessPrevention") == "enforced",
        "observed_lifecycle_delete_age_one": body.get("lifecycle") == bucket_body(settings)["lifecycle"],
        "observed_soft_delete_disabled": str(soft_delete.get("retentionDurationSeconds")) == "0",
    }


def object_name():
    return f"synthetic-probes/{secrets.token_hex(16)}/fixture.mp4"


def file_uri(settings, name):
    settings = validate_config(settings)
    if not isinstance(name, str) or not OBJECT_PATTERN.fullmatch(name):
        raise ValueError("Only generated synthetic-probe object names are permitted.")
    return f"gs://{settings['bucket_name']}/{name}"


def upload_file(client, settings, path, *, object_id=None, expected_sha256=None, before_dispatch=None):
    """Stream one private object without overwriting; caller records dispatch before entry."""
    settings = validate_config(settings)
    name = object_id or object_name()
    uri = file_uri(settings, name)
    path = Path(path)
    if path.suffix.lower() != ".mp4" or not path.is_file():
        raise ValueError("The standalone transport accepts one MP4 file.")
    if inspect_bucket(client, settings)["state"] != "ready":
        raise TransportError("private_bucket_not_verified")
    with path.open("rb") as source:
        source.seek(0, 2)
        size = source.tell()
        source.seek(0)
        if not 0 < size <= settings["upload_max_bytes"]:
            raise ValueError("Video exceeds the approved upload byte limit.")
        signature = source.read(32)
        source.seek(0)
        if len(signature) < 12 or signature[4:8] != b"ftyp":
            raise ValueError("Input lacks an MP4 file signature.")
        if expected_sha256 is not None:
            approved_digest = hashlib.sha256()
            for block in iter(lambda: source.read(256 * 1024), b""):
                approved_digest.update(block)
            source.seek(0)
            if approved_digest.hexdigest() != expected_sha256:
                raise ValueError("Video differs from the approved synthetic SHA-256.")
        digest = hashlib.md5(usedforsecurity=False)
        uploaded_digest = hashlib.sha256()

        def blocks():
            remaining = size
            while remaining:
                block = source.read(min(256 * 1024, remaining))
                if not block:
                    raise ValueError("Video changed during upload.")
                remaining -= len(block)
                digest.update(block)
                uploaded_digest.update(block)
                yield block
            if source.read(1):
                raise ValueError("Video changed during upload.")

        if before_dispatch is not None:
            # The standalone caller commits its one-shot receipt immediately before POST.
            before_dispatch(uri)
        body = request_json(
            client,
            "POST",
            f"https://storage.googleapis.com/upload/storage/v1/b/{settings['bucket_name']}/o",
            params={
                "uploadType": "media",
                "name": name,
                "ifGenerationMatch": "0",
                "fields": "bucket,name,generation,size,md5Hash",
            },
            headers={"Content-Type": "video/mp4", "Content-Length": str(size)},
            content=blocks(),
        )
    if (
        body.get("bucket") != settings["bucket_name"]
        or body.get("name") != name
        or not re.fullmatch(r"[1-9]\d*", str(body.get("generation", "")))
        or str(body.get("size")) != str(size)
        or body.get("md5Hash") != base64.b64encode(digest.digest()).decode("ascii")
        or (expected_sha256 is not None and uploaded_digest.hexdigest() != expected_sha256)
    ):
        raise TransportError("upload_receipt_unverified_no_retry")
    return uri


def video_payload(settings, uri):
    settings = validate_config(settings)
    prefix = f"gs://{settings['bucket_name']}/"
    if not isinstance(uri, str) or not uri.startswith(prefix):
        raise ValueError("Only this configured private bucket is permitted.")
    file_uri(settings, uri[len(prefix) :])
    return {
        "contents": [
            {
                "role": "user",
                "parts": [
                    {"fileData": {"fileUri": uri, "mimeType": "video/mp4"}},
                    {
                        "text": "Observe the full-screen background colors in this short synthetic video. Return the colors in chronological order, merging adjacent identical colors. Use only lowercase red, green, blue, yellow, black or white. Return only JSON with a color_order array."
                    },
                ],
            }
        ],
        "generationConfig": {
            "temperature": 0,
            "maxOutputTokens": 512,
            "responseMimeType": "application/json",
            "responseSchema": {
                "type": "OBJECT",
                "properties": {"color_order": {"type": "ARRAY", "items": {"type": "STRING"}}},
                "required": ["color_order"],
            },
        },
    }


def vertex_model_base(settings):
    settings = validate_config(settings)
    return f"https://aiplatform.googleapis.com/v1/projects/{settings['project_id']}/locations/global/publishers/google/models/{MODEL}"

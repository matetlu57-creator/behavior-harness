"""One private GCS object sent in byte chunks; never split a video's timeline."""

import base64
import hashlib
import json
import re
from pathlib import Path

import httpx

from .config import data_root
from .domain import DomainError
from .gcs_transport import TransportError, inspect_bucket

MAX_WHOLE_UPLOAD_BYTES = 2 * 1024**3  # Local harness limit, not a Vertex model limit.
CHUNK_BYTES = 8 * 1024**2  # GCS requires multiples of 256 KiB except the last chunk.


def upload_whole(client, settings, path, run_id, attempt_id, before_dispatch, *, progress=None):
    if any(not re.fullmatch(r"[a-f0-9]{32}", v) for v in (run_id, attempt_id)):
        raise DomainError("上传对象编号无效。", "UPLOAD_BINDING_INVALID")
    path = Path(path)
    size = path.stat().st_size
    if path.suffix != ".mp4" or not 0 < size <= MAX_WHOLE_UPLOAD_BYTES:
        raise DomainError("整视频证据超过本机 2 GiB 限额。", "UPLOAD_LIMIT")
    with path.open("rb") as stream:
        if stream.read(8)[4:8] != b"ftyp":
            raise DomainError("证据文件不是 MP4。", "UPLOAD_BINDING_INVALID")
        stream.seek(0)
        sha = hashlib.file_digest(stream, "sha256").hexdigest()
        stream.seek(0)
        md5 = base64.b64encode(hashlib.file_digest(stream, "md5").digest()).decode("ascii")
    if inspect_bucket(client, settings)["state"] != "ready":
        raise DomainError("私有桶及项目核验未通过。", "PRIVATE_BUCKET_UNVERIFIED")
    name = f"conversation-analysis/{run_id}/{attempt_id}.mp4"
    uri = f"gs://{settings['bucket_name']}/{name}"
    # Resumable session URLs authorize writes. Keep them out of receipts and logs.
    secret = data_root() / "private" / "resumable" / run_id / f"{attempt_id}.json"
    binding = {"sha256": sha, "size": size, "bucket": settings["bucket_name"], "name": name}

    def exchange(method, url, **kwargs):
        parsed = httpx.URL(url)
        if (
            parsed.scheme != "https"
            or parsed.host != "storage.googleapis.com"
            or parsed.port not in (None, 443)
            or parsed.userinfo
            or parsed.fragment
            or parsed.path != f"/upload/storage/v1/b/{settings['bucket_name']}/o"
        ):
            raise TransportError("invalid_resumable_endpoint")
        try:
            with client.stream(method, url, follow_redirects=False, **kwargs) as response:
                content = bytearray()
                for block in response.iter_bytes():
                    content.extend(block)
                    if len(content) > 1024**2:
                        raise TransportError("upload_receipt_limit_no_retry", response.status_code)
                if response.status_code not in (200, 201, 308):
                    raise TransportError("upload_http_error_no_retry", response.status_code)
                body = json.loads(content) if content else None
                return response.status_code, response.headers, body
        except TransportError:
            raise
        except (httpx.HTTPError, OSError, ValueError) as exc:
            raise TransportError(
                "upload_interrupted_no_automatic_retry", cause_type=type(exc).__name__
            ) from None

    before_dispatch(uri)
    if secret.exists():
        saved = json.loads(secret.read_text(encoding="utf-8"))
        if saved["binding"] != binding:
            raise DomainError("续传会话与本次证据不一致。", "UPLOAD_BINDING_INVALID")
        session = saved["session"]
        status, headers, body = exchange(
            "PUT", session, headers={"Content-Length": "0", "Content-Range": f"bytes */{size}"}
        )
    else:
        status, headers, body = exchange(
            "POST",
            f"https://storage.googleapis.com/upload/storage/v1/b/{settings['bucket_name']}/o",
            params={"uploadType": "resumable", "name": name, "ifGenerationMatch": "0"},
            headers={"X-Upload-Content-Type": "video/mp4", "X-Upload-Content-Length": str(size)},
            json={"name": name, "contentType": "video/mp4", "md5Hash": md5},
        )
        session = headers.get("location", "")
        parsed = httpx.URL(session)
        if (
            parsed.scheme != "https"
            or parsed.host != "storage.googleapis.com"
            or not parsed.params.get("upload_id")
            or parsed.path != f"/upload/storage/v1/b/{settings['bucket_name']}/o"
            or parsed.port not in (None, 443)
            or parsed.userinfo
            or parsed.fragment
        ):
            raise TransportError("invalid_resumable_endpoint")
        secret.parent.mkdir(parents=True, exist_ok=True)
        with secret.open("x", encoding="utf-8") as out:
            json.dump({"binding": binding, "session": session}, out)
        status, headers, body = 308, {}, None
    if status == 308:
        received = headers.get("range")
        match = re.fullmatch(r"bytes=0-(\d+)", received or "")
        if received and not match:
            raise TransportError("upload_offset_unverified_no_retry")
        offset = int(match[1]) + 1 if match else 0
        if not 0 <= offset < size:
            raise TransportError("upload_offset_unverified_no_retry")
        if progress:
            progress(offset, size)
        with path.open("rb") as stream:
            stream.seek(offset)
            while offset < size:
                block = stream.read(min(CHUNK_BYTES, size - offset))
                if not block:
                    raise TransportError("upload_source_changed")
                end = offset + len(block)
                status, headers, body = exchange(
                    "PUT",
                    session,
                    content=block,
                    headers={
                        "Content-Type": "video/mp4",
                        "Content-Length": str(len(block)),
                        "Content-Range": f"bytes {offset}-{end - 1}/{size}",
                    },
                )
                if (status == 308 and headers.get("range") != f"bytes=0-{end - 1}") or (
                    end < size and status != 308
                ):
                    raise TransportError("upload_offset_unverified_no_retry")
                offset = end
                if progress:
                    progress(offset, size)
    if (
        status not in (200, 201)
        or not isinstance(body, dict)
        or any(
            str(body.get(k)) != str(v)
            for k, v in {
                "bucket": settings["bucket_name"],
                "name": name,
                "size": size,
                "md5Hash": md5,
            }.items()
        )
        or not re.fullmatch(r"[1-9]\d*", str(body.get("generation", "")))
    ):
        raise TransportError("upload_receipt_unverified_no_retry")
    with path.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != sha:
            raise TransportError("upload_source_changed")
    secret.unlink()
    return uri

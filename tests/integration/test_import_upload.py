import asyncio
import hashlib
import io
import json
import threading
from pathlib import Path

import pytest
from fastapi import UploadFile

from mouse_harness import api
from mouse_harness.config import data_root
from mouse_harness.store import connect


def offline_project(client):
    return client.post("/api/v1/projects", json={"name": "Import tests", "mode": "offline"}).json()


def upload_files(video=b"synthetic original bytes"):
    tracks = [{"frame": 0, "pose_detections": []}]
    metadata = {"frame_count": 1, "binding": {"source_video_sha256": hashlib.sha256(video).hexdigest()}}
    return [
        ("files", ("original.MP4", video, "video/mp4")),
        ("files", ("tracks.json", json.dumps(tracks).encode(), "application/json")),
        ("files", ("metadata.json", json.dumps(metadata).encode(), "application/json")),
    ]


def test_original_video_upload_copies_and_checks_binding(client):
    project = offline_project(client)
    response = client.post(f"/api/v1/projects/{project['id']}/upload", files=upload_files())
    assert response.status_code == 200, response.text
    report = response.json()
    assert report["valid"] and report["input_complete"] and report["video_binding_verified"]
    assert not report["media_verified"]
    for file in report["files"]:
        copied = Path(file["path"])
        assert copied.parent.parent == (data_root() / "imports").resolve()
        assert hashlib.sha256(copied.read_bytes()).hexdigest() == file["sha256"]
    with connect() as db:
        assert db.execute("SELECT COUNT(*) FROM inputs").fetchone()[0] == 1


@pytest.mark.parametrize(
    "names",
    [
        ["../tracks.json"],
        ["a\\tracks.json"],
        ["a:tracks.json"],
        ["tracks.json", "tracks.json"],
        ["original.mp4", "ORIGINAL.MP4"],
        ["a.mp4", "b.avi"],
        ["other.json"],
        ["a?.mp4"],
        ["CON.mp4"],
        ["com1.mov"],
    ],
)
def test_invalid_upload_names_rejected_before_creating_copy(client, names):
    project = offline_project(client)
    response = client.post(
        f"/api/v1/projects/{project['id']}/upload",
        files=[("files", (name, b"[]", "application/octet-stream")) for name in names],
    )
    assert response.status_code == 422
    assert not (data_root() / "imports").exists()


@pytest.mark.parametrize("failure", ["malformed", "oversize"])
def test_failed_upload_cleans_only_owned_directory(client, monkeypatch, failure):
    project = offline_project(client)
    unrelated = data_root() / "imports" / "previous-import"
    unrelated.mkdir(parents=True)
    marker = unrelated / "original.mp4"
    marker.write_bytes(b"preserve previous original")
    files = upload_files()
    if failure == "malformed":
        files[1] = ("files", ("tracks.json", b"[{", "application/json"))
    else:
        monkeypatch.setattr(api, "input_size_limit", lambda name: 4)
    response = client.post(f"/api/v1/projects/{project['id']}/upload", files=files)
    assert response.status_code == 422
    assert list(unrelated.parent.iterdir()) == [unrelated]
    assert marker.read_bytes() == b"preserve previous original"
    with connect() as db:
        assert db.execute("SELECT COUNT(*) FROM inputs").fetchone()[0] == 0


def test_cancelled_copy_closes_all_uploads_and_removes_partial_folder(client, monkeypatch):
    project = offline_project(client)
    endpoint = next(r.endpoint for r in client.app.routes if getattr(r, "path", "").endswith("/upload"))
    files = [
        UploadFile(filename=n, file=io.BytesIO(b"synthetic"))
        for n in ("original.mp4", "tracks.json", "metadata.json")
    ]

    async def interrupted_read(size):
        raise asyncio.CancelledError()

    monkeypatch.setattr(files[1], "read", interrupted_read)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(endpoint(project["id"], files))
    assert all(file.file.closed for file in files)
    assert list((data_root() / "imports").iterdir()) == []


def test_cancel_during_registration_keeps_copies_for_late_commit(client, monkeypatch):
    project = offline_project(client)
    endpoint = next(r.endpoint for r in client.app.routes if getattr(r, "path", "").endswith("/upload"))
    files = [UploadFile(filename=name, file=io.BytesIO(content)) for _, (name, content, _) in upload_files()]
    started, release, finished = threading.Event(), threading.Event(), threading.Event()
    errors = []

    async def delayed_threadpool(function, *args):
        def register_after_cancel():
            started.set()
            try:
                assert release.wait(3), "Test must release delayed registration"
                return function(*args)
            except BaseException as exc:
                errors.append(exc)
                raise
            finally:
                finished.set()

        return await asyncio.to_thread(register_after_cancel)

    monkeypatch.setattr(api, "run_in_threadpool", delayed_threadpool)

    async def run_cancelled_request():
        task = asyncio.create_task(endpoint(project["id"], files))
        try:
            assert await asyncio.to_thread(started.wait, 3)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            copied_folders = list((data_root() / "imports").iterdir())
            assert len(copied_folders) == 1
            assert len(list(copied_folders[0].iterdir())) == 3
            assert all(file.file.closed for file in files)
        finally:
            release.set()
        assert await asyncio.to_thread(finished.wait, 3)

    asyncio.run(run_cancelled_request())
    assert errors == []
    report = client.get(f"/api/v1/projects/{project['id']}/inputs/report").json()
    assert report["input_complete"] and report["video_binding_verified"]
    assert all(Path(file["path"]).is_file() for file in report["files"])

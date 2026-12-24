"""Start/stop only children owned by this local supervisor; never kill arbitrary PIDs."""

import argparse
import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
import webbrowser
from pathlib import Path
from uuid import uuid4
from mouse_harness.provider_profile import current_profile
from mouse_harness.graph_definition import SUPPORTED_VERSIONS

ROOT = Path(__file__).resolve().parents[1]
DATA = Path(os.environ.get("MOUSE_HARNESS_DATA", ROOT / "data")).resolve()
PORT = int(os.environ.get("MOUSE_HARNESS_PORT", "8765"))
URL = f"http://127.0.0.1:{PORT}"


def healthy():
    try:
        with urllib.request.urlopen(URL + "/api/v1/health", timeout=1) as response:
            value = json.load(response)
            return (
                value.get("version") == "0.1.0"
                and value.get("worker_alive")
                and value.get("conversation_analysis_ready")
                and value.get("analysis_worker_alive")
                and value.get("conversation_provider_profile") == current_profile()
                and value.get("graph_execution_engine") == "langgraph"
                and value.get("graph_workflow_version") in SUPPORTED_VERSIONS
                and value.get("conversation_workflow_version") == value.get("graph_workflow_version")
            )
    except (OSError, ValueError, urllib.error.URLError):
        return False


def serve():
    DATA.mkdir(parents=True, exist_ok=True)
    logdir = DATA / "logs"
    logdir.mkdir(exist_ok=True)
    lock = (DATA / "supervisor.lock").open("a+b")
    try:
        if os.name == "nt":
            import msvcrt

            lock.seek(0)
            lock.write(b"0")
            lock.flush()
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        lock.close()
        return 0
    children, streams = [], []
    control = DATA / "runtime.json"
    stop_file = DATA / "stop.request"
    token = uuid4().hex
    try:
        # Do not reuse/terminate an unrelated listener or assume a successful spawn owns the port.
        with socket.socket() as check:
            try:
                check.bind(("127.0.0.1", PORT))
            except OSError:
                print(f"Port {PORT} is occupied; no existing process was changed.", flush=True)
                return 1
        if not (ROOT / "frontend/dist/index.html").is_file():
            print("Prebuilt frontend is missing. Run setup first.", flush=True)
            return 1
        control.write_text(json.dumps({"token": token, "pid": os.getpid()}), encoding="utf-8")
        for name, module_args in [
            ("api", ["uvicorn", "mouse_harness.api:app", "--host", "127.0.0.1", "--port", str(PORT)]),
            ("analysis-worker", ["mouse_harness.analysis_worker"]),
        ]:
            stream = (logdir / f"{name}.log").open("a", encoding="utf-8")
            streams.append(stream)
            child = subprocess.Popen(
                [sys.executable, "-m", *module_args],
                cwd=ROOT,
                stdout=stream,
                stderr=subprocess.STDOUT,
                env={**os.environ, "PYTHONIOENCODING": "utf-8", "MOUSE_HARNESS_LEGACY_CLOUD_ALLOWED": "0"},
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
            children.append(child)
        while all(p.poll() is None for p in children):
            if stop_file.exists() and stop_file.read_text(encoding="utf-8").strip() == token:
                break
            time.sleep(0.4)
    except KeyboardInterrupt:
        pass
    finally:
        for child in children:
            if child.poll() is None:
                child.terminate()
                try:
                    child.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait()
        for stream in streams:
            stream.close()
        if control.is_file():
            saved = json.loads(control.read_text(encoding="utf-8"))
            if saved.get("token") == token:
                control.unlink()
        if stop_file.is_file() and stop_file.read_text(encoding="utf-8").strip() == token:
            stop_file.unlink()
        lock.close()
    return 0


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["start", "stop", "status", "serve"])
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()
    if args.action == "serve":
        return serve()
    if args.action == "stop":
        control = DATA / "runtime.json"
        if not control.is_file():
            print("Local supervisor is not running.")
            return 0
        token = json.loads(control.read_text(encoding="utf-8"))["token"]
        (DATA / "stop.request").write_text(token, encoding="utf-8")
        for _ in range(40):
            if not control.exists():
                print("Stopped owned API and worker. Data preserved.")
                return 0
            time.sleep(0.5)
        print("Stop not confirmed. Inspect data/logs; no unrelated process was killed.")
        return 1
    if args.action == "status":
        print("Ready: " + URL if healthy() else "Not ready. Inspect data/logs.")
        return 0 if healthy() else 1
    if not healthy():
        if (DATA / "runtime.json").is_file():
            print(
                "Existing owned service is not fully ready. Use stop.cmd then start.cmd to update it; no active process was interrupted."
            )
            return 1
        DATA.mkdir(parents=True, exist_ok=True)
        with (DATA / "supervisor.log").open("a", encoding="utf-8") as stream:
            subprocess.Popen(
                [sys.executable, str(Path(__file__).resolve()), "serve"],
                cwd=ROOT,
                stdout=stream,
                stderr=subprocess.STDOUT,
                creationflags=(subprocess.CREATE_NO_WINDOW | subprocess.DETACHED_PROCESS)
                if os.name == "nt"
                else 0,
                start_new_session=os.name != "nt",
            )
        for _ in range(60):
            if healthy():
                break
            time.sleep(0.5)
        else:
            print("Startup failed. Inspect data/supervisor.log and data/logs.")
            return 1
    print("Ready: " + URL)
    if not args.no_browser:
        webbrowser.open(URL)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

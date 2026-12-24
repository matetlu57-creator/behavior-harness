import argparse
import json
import os
import signal
import subprocess
import sys
import time
from . import config, graph_definition, graph_store, store
from .domain import DomainError
from .workflow_prompts import digest

MARKER = "cloud_seed_installed"
ALLOWED_KINDS = {"prompt", "behavior", "workflow"}


def validate_seed(seed_data):
    if not isinstance(seed_data, dict):
        raise DomainError("Invalid seed: must be a dict", "INVALID_SEED", 400)
    if "graph_config" not in seed_data or "versions" not in seed_data:
        raise DomainError("Missing graph_config or versions in seed", "INVALID_SEED", 400)
    graph_cfg = graph_definition.validate(seed_data["graph_config"])
    if not isinstance(seed_data["versions"], list):
        raise DomainError("Versions must be a list", "INVALID_SEED", 400)
    validated_versions = []
    for item in seed_data["versions"]:
        if not isinstance(item, dict) or set(item.keys()) != {"kind", "entity_id", "content"}:
            raise DomainError("Invalid version item shape", "INVALID_SEED", 400)
        if item["kind"] not in ALLOWED_KINDS or not isinstance(item["entity_id"], str):
            raise DomainError("Invalid version item fields", "INVALID_SEED", 400)
        if not isinstance(item["content"], (dict, str)):
            raise DomainError("Invalid content type", "INVALID_SEED", 400)
        validated_versions.append(item)
    return graph_cfg, validated_versions


def bootstrap(seed_path, config_path=None):
    data_dir = config.data_root()
    db_path = data_dir / "harness.sqlite3"
    is_fresh = not db_path.exists()
    with open(seed_path, "r", encoding="utf-8") as f:
        raw_seed = json.load(f)
    graph_cfg, versions = validate_seed(raw_seed)

    if config_path:
        dest_cfg = data_dir / "cloud_storage.json"
        if not dest_cfg.exists():
            with open(config_path, "r", encoding="utf-8") as f:
                cfg_obj = json.load(f)
            dest_cfg.write_text(store.encode(cfg_obj), encoding="utf-8")

    store.initialize()
    with store.connect() as db:
        graph_store.initialize(db)
        marker_row = db.execute("SELECT value FROM runtime WHERE key=?", (MARKER,)).fetchone()
        if marker_row:
            return False
        if not is_fresh:
            raise DomainError(
                "Cannot seed existing database without install marker", "EXISTING_DB_NO_MARKER", 409
            )
        for item in versions:
            db.execute("DELETE FROM versions WHERE kind=? AND entity_id=?", (item["kind"], item["entity_id"]))
            db.execute(
                "INSERT INTO versions(kind, entity_id, version, content, created_at) VALUES(?,?,?,?,?)",
                (item["kind"], item["entity_id"], 1, store.encode(item["content"]), store.now()),
            )
        db.execute("DELETE FROM graph_configs")
        db.execute(
            "INSERT INTO graph_configs(revision, content, sha256, created_at) VALUES(?,?,?,?)",
            (1, store.encode(graph_cfg), digest(graph_cfg), store.now()),
        )
        db.execute("INSERT INTO runtime(key, value) VALUES(?,?)", (MARKER, store.now()))
    return True


def serve(host="0.0.0.0", port=8080):
    env = os.environ.copy()
    api_cmd = [sys.executable, "-m", "uvicorn", "mouse_harness.api:app", "--host", host, "--port", str(port)]
    worker_cmd = [sys.executable, "-m", "mouse_harness.analysis_worker"]
    p_api = subprocess.Popen(api_cmd, env=env)
    p_worker = subprocess.Popen(worker_cmd, env=env)
    children = [p_api, p_worker]

    def stop_children():
        for p in children:
            if p.poll() is None:
                p.terminate()
        time.sleep(1)
        for p in children:
            if p.poll() is None:
                p.kill()

    def handle_signal(signum, frame):
        stop_children()
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)
    try:
        while True:
            for p in children:
                ret = p.poll()
                if ret is not None:
                    raise SystemExit(ret if ret != 0 else 1)
            time.sleep(0.5)
    finally:
        stop_children()


def main():
    parser = argparse.ArgumentParser(description="Mouse Harness Cloud Runtime Bootstrap & Serve")
    parser.add_argument("--seed", required=True, help="Path to seed json")
    parser.add_argument("--config", required=False, default=None, help="Path to storage config json")
    parser.add_argument("--host", default="0.0.0.0", help="API host")
    parser.add_argument("--port", type=int, default=8080, help="API port")
    parser.add_argument(
        "command", nargs="?", choices=["serve"], default="serve", help="Runtime command (default: serve)"
    )
    args = parser.parse_args()
    bootstrap(args.seed, args.config)
    if args.command == "serve":
        serve(args.host, args.port)


if __name__ == "__main__":
    main()

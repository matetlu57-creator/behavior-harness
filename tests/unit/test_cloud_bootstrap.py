import json
import sys
import pytest
from mouse_harness import cloud_runtime, graph_definition, store
from mouse_harness.domain import DomainError


def test_cloud_bootstrap_fresh_db(tmp_path, monkeypatch):
    monkeypatch.setenv("MOUSE_HARNESS_DATA", str(tmp_path))
    seed_file = tmp_path / "seed.json"
    cfg_file = tmp_path / "public_config.json"
    seed_content = {
        "graph_config": graph_definition.defaults(),
        "versions": [
            {"kind": "prompt", "entity_id": "custom_prompt", "content": "hello seed world"},
            {"kind": "behavior", "entity_id": "custom_beh", "content": {"threshold": 0.8}},
        ],
    }
    seed_file.write_text(json.dumps(seed_content), encoding="utf-8")
    cfg_file.write_text(json.dumps({"test": "public"}), encoding="utf-8")

    applied = cloud_runtime.bootstrap(str(seed_file), str(cfg_file))
    assert applied is True

    # Verify DB state
    with store.connect() as db:
        projects_count = db.execute("SELECT count(*) as c FROM projects").fetchone()["c"]
        assert projects_count == 0
        marker = db.execute("SELECT value FROM runtime WHERE key='cloud_seed_installed'").fetchone()
        assert marker is not None
        p_row = store.latest(db, "prompt", "custom_prompt")
        assert p_row is not None
        assert p_row["version"] == 1
        assert p_row["content"] == "hello seed world"
        b_row = store.latest(db, "behavior", "custom_beh")
        assert b_row is not None
        assert b_row["version"] == 1
        assert b_row["content"] == {"threshold": 0.8}
        g_row = db.execute("SELECT * FROM graph_configs").fetchall()
        assert len(g_row) == 1
        assert g_row[0]["revision"] == 1

    dest_cfg = tmp_path / "cloud_storage.json"
    assert dest_cfg.exists()
    assert json.loads(dest_cfg.read_text(encoding="utf-8")) == {"test": "public"}

    # Second bootstrap does not overwrite user changes
    with store.connect() as db:
        db.execute(
            "INSERT INTO versions(kind, entity_id, version, content, created_at) VALUES(?,?,?,?,?)",
            ("prompt", "custom_prompt", 2, store.encode("user edited"), store.now()),
        )
    applied2 = cloud_runtime.bootstrap(str(seed_file), str(cfg_file))
    assert applied2 is False
    with store.connect() as db:
        p_row_after = store.latest(db, "prompt", "custom_prompt")
        assert p_row_after["version"] == 2
        assert p_row_after["content"] == "user edited"


def test_cloud_bootstrap_rejects_extra_fields(tmp_path, monkeypatch):
    monkeypatch.setenv("MOUSE_HARNESS_DATA", str(tmp_path))
    seed_file = tmp_path / "invalid_seed.json"
    bad_seed = {
        "graph_config": graph_definition.defaults(),
        "versions": [{"kind": "prompt", "entity_id": "p1", "content": "c", "old_version": 99}],
    }
    seed_file.write_text(json.dumps(bad_seed), encoding="utf-8")
    with pytest.raises(DomainError):
        cloud_runtime.bootstrap(str(seed_file))


def test_cloud_bootstrap_refuses_unmarked_existing_db(tmp_path, monkeypatch):
    monkeypatch.setenv("MOUSE_HARNESS_DATA", str(tmp_path))
    # Pre-create DB without marker
    store.initialize()
    seed_file = tmp_path / "seed.json"
    seed_file.write_text(
        json.dumps({"graph_config": graph_definition.defaults(), "versions": []}), encoding="utf-8"
    )
    with pytest.raises(DomainError) as exc_info:
        cloud_runtime.bootstrap(str(seed_file))
    assert exc_info.value.code == "EXISTING_DB_NO_MARKER"


def test_cloud_runtime_cli_serve_argument(monkeypatch):
    called = {}

    def fake_bootstrap(seed, cfg):
        called["bootstrap"] = (seed, cfg)

    def fake_serve(host, port):
        called["serve"] = (host, port)

    monkeypatch.setattr(cloud_runtime, "bootstrap", fake_bootstrap)
    monkeypatch.setattr(cloud_runtime, "serve", fake_serve)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "cloud_runtime",
            "--seed",
            "deploy/seed.json",
            "--config",
            "deploy/cloud-storage.json",
            "serve",
        ],
    )
    cloud_runtime.main()
    assert called.get("bootstrap") == ("deploy/seed.json", "deploy/cloud-storage.json")
    assert called.get("serve") == ("0.0.0.0", 8080)


def test_cloud_runtime_serve_child_exit_preserves_failure(monkeypatch):
    class FakeChild:
        def __init__(self, initial_poll=None):
            self._poll = initial_poll
            self.terminated = False
            self.killed = False

        def poll(self):
            return self._poll

        def terminate(self):
            self.terminated = True
            self._poll = -15

        def kill(self):
            self.killed = True
            self._poll = -9

    # Child 0 exits immediately with 0; child 1 stays running until stopped
    p0 = FakeChild(initial_poll=0)
    p1 = FakeChild(initial_poll=None)
    children = [p0, p1]

    def fake_popen(*args, **kwargs):
        return children.pop(0)

    monkeypatch.setattr(cloud_runtime.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(cloud_runtime.signal, "signal", lambda *args, **kwargs: None)
    monkeypatch.setattr(cloud_runtime.time, "sleep", lambda *args, **kwargs: None)

    with pytest.raises(SystemExit) as exc_info:
        cloud_runtime.serve()

    # Non-zero exit code preserved even when child exited with 0
    assert exc_info.value.code != 0
    assert p1.terminated is True

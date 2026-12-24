"""Unit tests for deterministic release packaging and exclusions."""

import json
import zipfile
import pytest

from scripts.cloud_package import build_package, validate_seed_data, validate_cloud_config


@pytest.fixture
def sample_seed():
    return {
        "graph_config": {"mode": "deterministic", "concurrency": 1},
        "versions": [
            {"kind": "prompt", "entity_id": "p1", "content": "prompt content"},
            {"kind": "behavior", "entity_id": "b1", "content": "behavior content"},
            {"kind": "workflow", "entity_id": "w1", "content": "workflow content"},
        ],
    }


@pytest.fixture
def sample_cloud_config():
    return {
        "project_id": "example-harness-project",
        "bucket": "mouse-harness-cloud-artifacts",
        "location": "us-central1",
    }


def test_validate_seed_data(sample_seed):
    validate_seed_data(sample_seed)

    # Missing top-level key
    invalid_seed = dict(sample_seed)
    del invalid_seed["versions"]
    with pytest.raises(ValueError, match="exact top-level keys"):
        validate_seed_data(invalid_seed)

    # Extra key (e.g. historical revisions / kinds canary)
    extra_key_seed = dict(sample_seed)
    extra_key_seed["history"] = []
    with pytest.raises(ValueError, match="exact top-level keys"):
        validate_seed_data(extra_key_seed)

    # Invalid version item kind
    invalid_kind_seed = {
        "graph_config": {},
        "versions": [{"kind": "unsupported_kind", "entity_id": "e1", "content": "c"}],
    }
    with pytest.raises(ValueError, match="unsupported kind"):
        validate_seed_data(invalid_kind_seed)


def test_validate_cloud_config(sample_cloud_config):
    validate_cloud_config(sample_cloud_config)
    leaky_config = sample_cloud_config.copy()
    leaky_config["client_secret"] = "secret123"
    with pytest.raises(ValueError, match="disallowed sensitive key"):
        validate_cloud_config(leaky_config)


def test_package_whitelist_and_canary_omission(tmp_path, sample_seed, sample_cloud_config):
    fake_root = tmp_path / "fake_repo"
    fake_root.mkdir()

    # Allowed paths
    src_pkg = fake_root / "src" / "mouse_harness"
    src_pkg.mkdir(parents=True)
    (src_pkg / "__init__.py").write_text("", encoding="utf-8")
    (src_pkg / "api.py").write_text("# API", encoding="utf-8")

    fe_dist = fake_root / "frontend" / "dist"
    fe_dist.mkdir(parents=True)
    (fe_dist / "index.html").write_text("<html></html>", encoding="utf-8")

    scripts_dir = fake_root / "scripts"
    scripts_dir.mkdir(parents=True)
    (scripts_dir / "run_quality.py").write_text("# quality", encoding="utf-8")
    (scripts_dir / "validate_repository.py").write_text("# val", encoding="utf-8")
    (scripts_dir / "cloud_package.py").write_text("# packager", encoding="utf-8")

    tests_dir = fake_root / "tests" / "unit"
    tests_dir.mkdir(parents=True)
    (tests_dir / "test_api.py").write_text("# test", encoding="utf-8")

    ref_prompts = fake_root / "reference" / "mouse_harness_codex_plan_v2" / "prompts"
    ref_prompts.mkdir(parents=True)
    (ref_prompts / "prompt_spec.json").write_text("{}", encoding="utf-8")

    ref_configs = fake_root / "reference" / "mouse_harness_codex_plan_v2" / "configs"
    ref_configs.mkdir(parents=True)
    (ref_configs / "behavior.template.json").write_text("{}", encoding="utf-8")
    (ref_configs / "behavior.example.json").write_text("{}", encoding="utf-8")
    (fake_root / "reference" / "mouse_harness_codex_plan_v2" / "MANIFEST.json").write_text(
        "{}", encoding="utf-8"
    )

    (fake_root / "pyproject.toml").write_text("[project]", encoding="utf-8")
    (fake_root / "requirements.lock.txt").write_text("# lock", encoding="utf-8")

    # INJECT CANARIES (local DBs, caches, research, git, artifacts, ADC)
    canaries = [
        fake_root / "local.sqlite3",
        fake_root / "data" / "workspace.db",
        fake_root / ".git" / "HEAD",
        fake_root / ".venv" / "bin" / "python",
        fake_root / "research" / "notes.md",
        fake_root / "artifacts" / "run.log",
        fake_root / "tests" / "fixtures" / "video.mp4",
        fake_root / "tests" / "unit" / "__pycache__" / "cached.pyc",
        fake_root / "credentials.json",
        fake_root / "reference" / "mouse_harness_codex_plan_v2" / "examples" / "sample.mp4",
    ]
    for canary in canaries:
        canary.parent.mkdir(parents=True, exist_ok=True)
        canary.write_text("CANARY_DATA_DO_NOT_INCLUDE", encoding="utf-8")

    seed_file = tmp_path / "seed.json"
    seed_file.write_text(json.dumps(sample_seed), encoding="utf-8")
    cfg_file = tmp_path / "cloud.json"
    cfg_file.write_text(json.dumps(sample_cloud_config), encoding="utf-8")

    out_dir = tmp_path / "out"
    zip_path = build_package(fake_root, seed_file, cfg_file, out_dir, "rel-20250520")
    assert zip_path.is_file()

    with zipfile.ZipFile(zip_path, "r") as zf:
        names = set(zf.namelist())

        # Assert whitelisted files present
        assert "src/mouse_harness/api.py" in names
        assert "frontend/dist/index.html" in names
        assert "scripts/run_quality.py" in names
        assert "tests/unit/test_api.py" in names
        assert "reference/mouse_harness_codex_plan_v2/prompts/prompt_spec.json" in names
        assert "reference/mouse_harness_codex_plan_v2/configs/behavior.template.json" in names
        assert "reference/mouse_harness_codex_plan_v2/configs/behavior.example.json" not in names
        assert "reference/mouse_harness_codex_plan_v2/MANIFEST.json" not in names
        assert "deploy/seed.json" in names
        assert "deploy/cloud-storage.json" in names
        assert "deploy/gce_deploy.py" not in names  # not present in fake_root, but whitelist handles it
        assert "release-manifest.json" in names

        # Assert canaries omitted
        for canary in canaries:
            rel = canary.relative_to(fake_root).as_posix()
            assert rel not in names, f"Canary {rel} leaked into release ZIP!"

        # Verify manifest contents
        manifest_data = json.loads(zf.read("release-manifest.json").decode("utf-8"))
        assert manifest_data["release_id"] == "rel-20250520"
        assert manifest_data["source_identity"] == "workspace_snapshot_clean_release"
        assert (
            manifest_data["files_count"] == len(names) - 1
        )  # Excluding manifest itself from manifest.files list

    # Assert no-overwrite enforcement
    with pytest.raises(FileExistsError, match="already exists"):
        build_package(fake_root, seed_file, cfg_file, out_dir, "rel-20250520")

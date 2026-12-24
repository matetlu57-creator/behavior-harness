"""Tests for baseline creation, verification, and isolated non-overwriting restore."""

import pytest

from mouse_harness.baseline import (
    collect_baseline_files,
    create_baseline,
    restore_baseline_isolated,
    verify_baseline,
)


def test_collect_baseline_files_includes_sources_and_excludes_venvs_and_media(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "src").mkdir()
    (repo / "src" / "code.py").write_text("print('hello')", encoding="utf-8")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_a.py").write_text("assert True", encoding="utf-8")
    (repo / "scripts").mkdir()
    (repo / "scripts" / "run.py").write_text("# script", encoding="utf-8")
    (repo / "requirements.lock.txt").write_text("package==1.0.0", encoding="utf-8")

    # Excluded files
    (repo / ".venv").mkdir()
    (repo / ".venv" / "bad.py").write_text("bad", encoding="utf-8")
    (repo / "video.mp4").write_text("fake video", encoding="utf-8")
    (repo / "db.sqlite3").write_text("fake db", encoding="utf-8")
    (repo / "src" / "__pycache__").mkdir()
    (repo / "src" / "__pycache__" / "c.pyc").write_text("cache", encoding="utf-8")

    files = collect_baseline_files(repo)
    rel_names = [str(f.relative_to(repo)).replace("\\", "/") for f in files]
    assert "src/code.py" in rel_names
    assert "tests/test_a.py" in rel_names
    assert "scripts/run.py" in rel_names
    assert "requirements.lock.txt" in rel_names
    assert not any(".venv" in n for n in rel_names)
    assert not any(".mp4" in n for n in rel_names)
    assert not any(".sqlite3" in n for n in rel_names)
    assert not any("__pycache__" in n for n in rel_names)


def test_create_verify_and_isolated_restore_consistency(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "src").mkdir()
    (repo / "src" / "main.py").write_text("VALUE = 42\n", encoding="utf-8")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_main.py").write_text(
        "from src.main import VALUE\nassert VALUE == 42\n", encoding="utf-8"
    )
    (repo / "requirements.lock.txt").write_text("pytest==9.1.1\n", encoding="utf-8")

    baseline_dir = tmp_path / "baseline_out"
    manifest = create_baseline(
        repo,
        baseline_dir,
        baseline_id="test_base_001",
        verification_level="protocol_test_passed",
    )

    assert manifest["baseline_id"] == "test_base_001"
    assert manifest["verification_level"] == "protocol_test_passed"
    assert (baseline_dir / "source_bundle.tar.gz").is_file()
    assert (baseline_dir / "baseline_manifest.json").is_file()

    # Verify baseline
    v_res = verify_baseline(baseline_dir)
    assert v_res["verified"] is True
    assert v_res["errors"] == []
    assert v_res["total_files"] == 3

    # Restore to isolated target dir
    restore_dir = tmp_path / "restored_isolated"
    r_res = restore_baseline_isolated(baseline_dir, restore_dir, current_repo_root=repo)
    assert r_res["restored"] is True
    assert r_res["verified_sha256"] is True
    assert (restore_dir / "src" / "main.py").read_text(encoding="utf-8") == "VALUE = 42\n"
    assert (restore_dir / "requirements.lock.txt").read_text(encoding="utf-8") == "pytest==9.1.1\n"

    # Test refusal to overwrite existing non-empty directory
    with pytest.raises(ValueError, match="not empty"):
        restore_baseline_isolated(baseline_dir, restore_dir, current_repo_root=repo)

    # Test refusal to restore over current repo root
    with pytest.raises(ValueError, match="forbidden"):
        restore_baseline_isolated(baseline_dir, repo, current_repo_root=repo)


def test_tampered_archive_fails_verification(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "src").mkdir()
    (repo / "src" / "a.py").write_text("a", encoding="utf-8")
    baseline_dir = tmp_path / "baseline_out"
    create_baseline(repo, baseline_dir)

    # Tamper with archive
    archive = baseline_dir / "source_bundle.tar.gz"
    archive.write_bytes(b"tampered content")

    with pytest.raises(ValueError, match="Archive SHA256 mismatch"):
        verify_baseline(baseline_dir)


def test_real_repo_baseline_creation_and_isolated_restore(tmp_path):
    from pathlib import Path

    repo_root = Path.cwd()
    baseline_dir = tmp_path / "live_baseline"
    manifest = create_baseline(
        repo_root,
        baseline_dir,
        baseline_id="baseline_test_live",
        verification_level="protocol_test_passed",
    )
    assert manifest["total_source_files"] > 50
    assert (baseline_dir / "source_bundle.tar.gz").is_file()
    assert (baseline_dir / "baseline_manifest.json").is_file()

    # Verification
    v_res = verify_baseline(baseline_dir)
    assert v_res["verified"] is True
    assert v_res["errors"] == []

    # Isolated restore to temporary directory
    isolated_dir = tmp_path / "isolated_restore"
    r_res = restore_baseline_isolated(baseline_dir, isolated_dir, current_repo_root=repo_root)
    assert r_res["restored"] is True
    assert r_res["files_restored"] == manifest["total_source_files"]

    # Verify key source bytes
    restored_provider = isolated_dir / "src" / "mouse_harness" / "interactions_provider.py"
    live_provider = repo_root / "src" / "mouse_harness" / "interactions_provider.py"
    assert restored_provider.is_file()
    assert restored_provider.read_bytes() == live_provider.read_bytes()

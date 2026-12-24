from scripts.validate_repository import capability_claim_errors


def test_original_offline_status_valid(tmp_path):
    assert (
        capability_claim_errors(
            {"real_api_tested": False, "real_video_tested": False, "live_enabled": False}, tmp_path
        )
        == []
    )


def test_unscoped_api_claim_rejected(tmp_path):
    assert capability_claim_errors(
        {"real_api_tested": True, "real_video_tested": False, "live_enabled": False}, tmp_path
    )


def test_scoped_api_probe_cannot_enable_jobs_or_claim_video(tmp_path):
    (tmp_path / "evidence.md").write_text("Standalone text and fixture image evidence")
    status = {
        "real_api_tested": True,
        "real_video_tested": False,
        "live_enabled": False,
        "standalone_api_probe": {
            "scope": "text_and_synthetic_image_requests",
            "text_generation": "passed",
            "image_transport": "passed",
            "application_api_integrated": False,
            "evidence_document": "evidence.md",
        },
    }
    assert capability_claim_errors(status, tmp_path) == []
    assert capability_claim_errors({**status, "live_enabled": True}, tmp_path)
    assert capability_claim_errors({**status, "real_video_tested": True}, tmp_path)
    status["standalone_api_probe"]["application_api_integrated"] = True
    assert capability_claim_errors(status, tmp_path)


def test_reference_probe_and_synthetic_exports_do_not_validate_behavior(tmp_path):
    (tmp_path / "media.md").write_text(
        "Reference timing discrepancy and actual synthetic clip encode/decode checks"
    )
    status = {
        "real_api_tested": False,
        "real_video_tested": True,
        "live_enabled": False,
        "media_validation": {
            "scope": "reference_probe_and_synthetic_export_only",
            "reference_video_probe": "metadata_fps_mismatch_detected",
            "synthetic_export": "passed",
            "biological_behavior_validated": False,
            "full_application_video_analysis": False,
            "evidence_document": "media.md",
        },
    }
    assert capability_claim_errors(status, tmp_path) == []
    status["media_validation"]["biological_behavior_validated"] = True
    assert capability_claim_errors(status, tmp_path)

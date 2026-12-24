import pytest

from mouse_harness.video_only import RULES, validate


@pytest.mark.parametrize("behavior", RULES)
def test_duration_without_padding(behavior):
    media = {"frame_count": 200, "fps": 30}
    name, tenths, inclusive = RULES[behavior]
    minimum = tenths * 3 + int(not inclusive)
    assert validate((behavior, 0, minimum, 0, 200), media) == name
    with pytest.raises(ValueError):
        validate((behavior, 0, minimum - 1, 0, 200), media)


def test_invalid_crop():
    with pytest.raises(ValueError):
        validate(("Attack", 0, 16, 1, 16), {"frame_count": 20, "fps": 30})


def test_model_routes(tmp_path, monkeypatch):
    from mouse_harness import video_only as host

    monkeypatch.setattr(host, "preflight", lambda: None)
    monkeypatch.setattr(host, "resolve_media_tools", lambda *_: {"ffprobe": "fake"})
    monkeypatch.setattr(host, "inspect_video", lambda *args, **kwargs: {})
    seen = []

    def capture(video, media, *, model):
        seen.append(model)
        return []

    host.run_video("fixture", tmp_path / "default", capture)
    with pytest.raises(ValueError):
        host.run_video("fixture", tmp_path / "neon", capture, model="gemini-4-neon")
    with pytest.raises(ValueError):
        host.run_video("fixture", tmp_path / "old", capture, model="gemini-4-argon")
    assert seen == ["gemini-helium"]

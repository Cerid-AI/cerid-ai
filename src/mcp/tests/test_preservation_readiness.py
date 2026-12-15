# Copyright (c) 2026 Justin Michaels. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

"""Unit tests for the preservation no-skip plumbing.

Covers the fail-not-skip helper, the Swift helper resolver, the mail
connector's use of it, and the meeting-audio synthesizer. Nothing here
reaches a live stack: ``/health`` is mocked, and the registry-missing and
clip-missing branches run with ``feature_entitled_and_loaded`` patched.
"""
from __future__ import annotations

import shutil
import wave
from unittest.mock import MagicMock

import pytest

from core.utils import swift_helper
from tests.integration import conftest as integ
from tests.integration import meeting_audio


def _health(entitled: bool, loaded: bool, flag: str = "apple_mail_reader") -> MagicMock:
    resp = MagicMock()
    resp.status_code = 200
    resp.json.return_value = {
        "pro_features": {"features": {flag: {"entitled": entitled, "loaded": loaded}}}
    }
    return resp


def _health_entry(flag: str, entry: dict) -> MagicMock:
    resp = MagicMock()
    resp.status_code = 200
    resp.json.return_value = {"pro_features": {"features": {flag: entry}}}
    return resp


def _request() -> MagicMock:
    req = MagicMock()
    req.node.user_properties = []
    return req


def test_entitled_and_loaded_with_missing_helper_fails(monkeypatch):
    import httpx

    monkeypatch.setattr(httpx, "get", lambda *a, **k: _health(True, True))
    with pytest.raises(pytest.fail.Exception, match="apple_mail_reader"):
        integ.require_preservation_ready(
            _request(), "apple_mail_reader", "apple-mail", "ceridmail helper not found"
        )


def test_not_entitled_skips(monkeypatch):
    import httpx

    monkeypatch.setattr(httpx, "get", lambda *a, **k: _health(False, False))
    with pytest.raises(pytest.skip.Exception):
        integ.require_preservation_ready(
            _request(), "apple_mail_reader", "apple-mail", "ceridmail helper not found"
        )


def test_desktop_reminders_entitled_without_loaded_key_fails(monkeypatch):
    """reminders_eventkit is desktop: entitled, no loaded key, must fail."""
    import httpx

    monkeypatch.setattr(
        httpx,
        "get",
        lambda *a, **k: _health_entry(
            "reminders_eventkit",
            {"entitled": True, "implementation": "desktop"},
        ),
    )
    with pytest.raises(pytest.fail.Exception, match="reminders_eventkit"):
        integ.require_preservation_ready(
            _request(),
            "reminders_eventkit",
            "apple-reminders",
            "ceridreminders helper not found",
        )


def test_desktop_reminders_not_entitled_skips(monkeypatch):
    import httpx

    monkeypatch.setattr(
        httpx,
        "get",
        lambda *a, **k: _health_entry(
            "reminders_eventkit",
            {"entitled": False, "implementation": "desktop"},
        ),
    )
    with pytest.raises(pytest.skip.Exception):
        integ.require_preservation_ready(
            _request(),
            "reminders_eventkit",
            "apple-reminders",
            "ceridreminders helper not found",
        )


def test_plugin_flag_loaded_false_skips(monkeypatch):
    import httpx

    monkeypatch.setattr(
        httpx,
        "get",
        lambda *a, **k: _health_entry(
            "apple_mail_reader",
            {"entitled": True, "loaded": False, "implementation": "backend_plugin"},
        ),
    )
    with pytest.raises(pytest.skip.Exception):
        integ.require_preservation_ready(
            _request(), "apple_mail_reader", "apple-mail", "ceridmail helper not found"
        )


def test_missing_apple_mail_connector_fails_when_entitled_and_loaded(monkeypatch):
    """Registry-missing branch fails when apple_mail_reader is live."""
    monkeypatch.setattr(integ, "feature_entitled_and_loaded", lambda flag: True)
    import core.ingest.sources.registry as registry

    monkeypatch.setattr(registry, "get_connector", lambda kind: None)
    from tests.integration import test_apple_connectors_e2e as apple

    with pytest.raises(
        pytest.fail.Exception,
        match=r"apple-connector-registry:apple_mail:.*apple_mail_reader",
    ):
        apple.test_connector_health_checks(_request())


def test_missing_meeting_clip_fails_when_entitled_and_loaded(monkeypatch, tmp_path):
    """Both clip-missing branches fail when meeting_diarization is live."""
    monkeypatch.setattr(integ, "feature_entitled_and_loaded", lambda flag: True)
    from tests.integration import test_meeting_capture_e2e as meeting

    with pytest.raises(
        pytest.fail.Exception,
        match=r"meeting-capture-single-speaker:.*meeting_diarization",
    ):
        meeting.test_single_speaker_short(_request(), tmp_path)
    with pytest.raises(
        pytest.fail.Exception,
        match=r"meeting-capture-multi-speaker:.*meeting_diarization",
    ):
        meeting.test_multi_speaker_calendar_stitch(_request(), tmp_path)


def test_resolver_falls_back_to_helper_dir(monkeypatch, tmp_path):
    helper_dir = tmp_path / "helpers"
    helper_dir.mkdir()
    binary = helper_dir / "ceridfake"
    binary.write_text("#!/bin/sh\n")
    empty_repo = tmp_path / "repo"
    empty_repo.mkdir()
    monkeypatch.setattr(swift_helper.shutil, "which", lambda name: None)
    monkeypatch.setattr(swift_helper, "_repo_root", lambda: str(empty_repo))
    monkeypatch.setenv("CERID_APPLE_HELPER_DIR", str(helper_dir))
    assert swift_helper.resolve_swift_helper("ceridfake") == str(binary)
    monkeypatch.delenv("CERID_APPLE_HELPER_DIR")
    assert swift_helper.resolve_swift_helper("ceridfake") is None


def test_mail_connector_helper_path_uses_resolver(monkeypatch):
    from core.ingest.sources.connectors import apple_mail

    calls: list[tuple] = []

    def fake(name, env_var=None):
        calls.append((name, env_var))
        return "/resolved/ceridmail"

    monkeypatch.setattr(apple_mail, "resolve_swift_helper", fake)
    assert apple_mail._helper_path() == "/resolved/ceridmail"
    assert calls == [("ceridmail", "CERID_HELPER_CERIDMAIL")]


@pytest.mark.skipif(
    shutil.which("say") is None or shutil.which("afconvert") is None,
    reason="macOS say/afconvert not available",
)
def test_meeting_audio_synthesizer_formats(tmp_path):
    voices = meeting_audio.pick_two_voices()
    assert voices[0] != voices[1]
    paths = meeting_audio.synthesize_meeting_audio(tmp_path)
    assert set(paths) == {"single_speaker_30s.wav", "multi_speaker_short.wav"}
    for name, path in paths.items():
        assert path.parent == tmp_path
        with wave.open(str(path), "rb") as w:
            assert w.getframerate() == 16000
            assert w.getnchannels() == 1
            assert w.getsampwidth() == 2
            duration = w.getnframes() / w.getframerate()
        print(f"{name}: voices={voices} duration={duration:.1f}s")
        assert duration >= 15.0

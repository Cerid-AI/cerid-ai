# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

"""Tests for AppleMailDataSource — Phase 4.1.

The ``ceridmail`` Swift helper (an ``.emlx`` walker) isn't built or invoked in
the test env (CI may not be on macOS). All subprocess calls are stubbed; we
verify JSON parsing, configuration, and error handling. CeridMail signals a
Full-Disk-Access TCC denial with exit code **77** (parity with CeridReminders).
"""
from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from plugins.apple_mail import data_source as apple_mail_ds
from plugins.apple_mail.data_source import AppleMailDataSource


@pytest.fixture
def helper_path(tmp_path):
    p = tmp_path / "ceridmail"
    p.write_text("#!/bin/sh\nexit 0\n")
    p.chmod(0o755)
    return str(p)


def _make_proc_mock(stdout_bytes: bytes, returncode: int = 0, stderr_bytes: bytes = b""):
    proc = MagicMock()
    proc.returncode = returncode
    proc.communicate = AsyncMock(return_value=(stdout_bytes, stderr_bytes))
    return AsyncMock(return_value=proc)


_SCAN_OK = json.dumps(
    {
        "ok": True,
        "message_count": 2,
        "messages": [
            {"subject": "Q3 budget review", "sender": "cfo@example.com",
             "date": "2026-06-01T09:00:00Z", "mailbox": "Work"},
            {"subject": "Lunch?", "sender": "friend@example.com",
             "date": "2026-06-02T12:00:00Z", "mailbox": "Personal"},
        ],
    }
).encode("utf-8")


class TestConfiguration:
    def test_is_configured_requires_darwin(self, helper_path):
        with patch("platform.system", return_value="Linux"):
            assert AppleMailDataSource(helper_path=helper_path).is_configured() is False

    def test_is_configured_requires_helper_present(self, unresolvable_swift_helper):
        # helper_path=None resolves through _resolve_helper_path(), whose last
        # fallback is the developer's swift/build/ — see the fixture's docstring.
        unresolvable_swift_helper(apple_mail_ds)
        with patch("platform.system", return_value="Darwin"):
            assert AppleMailDataSource(helper_path=None).is_configured() is False

    def test_is_configured_when_both_present(self, helper_path):
        with patch("platform.system", return_value="Darwin"):
            assert AppleMailDataSource(helper_path=helper_path).is_configured() is True

    def test_off_darwin_the_state_is_runs_on_desktop_not_missing_configuration(
        self, helper_path, unresolvable_swift_helper,
    ):
        unresolvable_swift_helper(apple_mail_ds)
        with patch("platform.system", return_value="Linux"):
            assert AppleMailDataSource(helper_path=helper_path).configured_state() == "runs_on_desktop"
            assert AppleMailDataSource(helper_path=None).configured_state() == "runs_on_desktop"
        with patch("platform.system", return_value="Darwin"):
            assert AppleMailDataSource(helper_path=helper_path).configured_state() == "configured"
            assert AppleMailDataSource(helper_path=None).configured_state() == "not_configured"

    @pytest.mark.asyncio
    async def test_invoke_off_darwin_says_the_bridge_runs_on_the_desktop(self, helper_path):
        with (
            patch("platform.system", return_value="Linux"),
            patch("asyncio.create_subprocess_exec", side_effect=AssertionError("no helper runs here")),
        ):
            code, payload = await AppleMailDataSource(helper_path=helper_path).invoke(["scan"])
        assert code == 74
        assert payload == {"ok": False, "error": "runs_on_desktop"}

    def test_env_var_override_takes_precedence(self, helper_path, monkeypatch):
        from plugins.apple_mail import data_source as mod
        monkeypatch.setenv("CERID_HELPER_CERIDMAIL", helper_path)
        with patch(
            "core.utils.swift_helper.shutil.which",
            side_effect=AssertionError("should not call which"),
        ):
            assert mod._resolve_helper_path() == helper_path


class TestQuery:
    @pytest.mark.asyncio
    async def test_scan_parses_helper_json(self, helper_path):
        ds = AppleMailDataSource(helper_path=helper_path)
        with patch("asyncio.create_subprocess_exec", _make_proc_mock(_SCAN_OK)):
            results = await ds.query("any")
        assert len(results) == 2
        assert all(r.source_name == "Apple Mail" for r in results)
        assert any("Q3 budget review" in r.title for r in results)

    @pytest.mark.asyncio
    async def test_query_result_shape(self, helper_path):
        ds = AppleMailDataSource(helper_path=helper_path)
        with patch("asyncio.create_subprocess_exec", _make_proc_mock(_SCAN_OK)):
            r = (await ds.query("any"))[0]
        assert r.title and r.content and r.source_url and r.source_name
        assert isinstance(r.confidence, float)
        # sender + mailbox surfaced in the content
        assert "cfo@example.com" in r.content

    @pytest.mark.asyncio
    async def test_max_results_caps_output(self, helper_path):
        ds = AppleMailDataSource(helper_path=helper_path)
        with patch("asyncio.create_subprocess_exec", _make_proc_mock(_SCAN_OK)):
            results = await ds.query("any", max_results=1)
        assert len(results) == 1

    @pytest.mark.asyncio
    async def test_tcc_denial_exit_77_returns_empty(self, helper_path):
        ds = AppleMailDataSource(helper_path=helper_path)
        proc = _make_proc_mock(b"", returncode=77, stderr_bytes=b"full disk access denied")
        with patch("asyncio.create_subprocess_exec", proc):
            assert await ds.query("any") == []

    @pytest.mark.asyncio
    async def test_helper_non_zero_exit_returns_empty(self, helper_path):
        ds = AppleMailDataSource(helper_path=helper_path)
        with patch("asyncio.create_subprocess_exec", _make_proc_mock(b"", returncode=1, stderr_bytes=b"crash")):
            assert await ds.query("any") == []

    @pytest.mark.asyncio
    async def test_scan_not_ok_returns_empty(self, helper_path):
        ds = AppleMailDataSource(helper_path=helper_path)
        bad = json.dumps({"ok": False, "error": "no mail store"}).encode("utf-8")
        with patch("asyncio.create_subprocess_exec", _make_proc_mock(bad)):
            assert await ds.query("any") == []

    @pytest.mark.asyncio
    async def test_no_helper_path_returns_empty(self, unresolvable_swift_helper):
        unresolvable_swift_helper(apple_mail_ds)
        assert await AppleMailDataSource(helper_path=None).query("any") == []

    @pytest.mark.asyncio
    async def test_query_reads_since_and_skips_junk_and_trash(self, helper_path):
        payload = json.dumps({
            "ok": True,
            "cursor": "2026-10-03T00:00:00Z",
            "messages": [
                {
                    "id": "<keep@example.com>",
                    "subject": "Hello",
                    "from": "a@example.com",
                    "date": "2026-10-03T12:00:00Z",
                    "mailbox": "INBOX",
                    "body": "See you then",
                    "list_id": "<news.example.com>",
                    "to": "me@example.com",
                    "in_reply_to": "<prev@example.com>",
                    "rfc_message_id": "<keep@example.com>",
                    "flag": "",
                },
                {
                    "id": "<junk@example.com>",
                    "subject": "Pills",
                    "from": "x@spam.test",
                    "mailbox": "Junk",
                    "body": "buy now",
                },
                {
                    "id": "<trash@example.com>",
                    "subject": "Old",
                    "mailbox": "Trash",
                    "body": "gone",
                },
                {
                    "id": "<sorted@example.com>",
                    "subject": "Filed",
                    "from": "a@example.com",
                    "date": "2026-10-03T12:00:00Z",
                    "mailbox": "Cerid/Spam",
                    "body": "already sorted",
                    "flag": "gray",
                },
                {
                    "id": "<unknown@example.com>",
                    "subject": "No flag key",
                    "from": "a@example.com",
                    "mailbox": "INBOX",
                    "body": "flag state unknown",
                },
            ],
        }).encode("utf-8")
        spawn = _make_proc_mock(payload)
        ds = AppleMailDataSource(helper_path=helper_path)
        with patch("asyncio.create_subprocess_exec", spawn):
            results = await ds.query("is:unread newer_than:1d")
        assert spawn.await_args.args[1] == "since"
        assert len(results) == 3
        assert "See you then" in results[0].content
        assert results[1].metadata["mailbox"] == "Cerid/Spam"
        # A cleared flag is an observation; a missing key is unknown.
        assert results[0].metadata["flag"] == ""
        assert results[1].metadata["flag"] == "gray"
        assert "flag" not in results[2].metadata
        assert results[0].metadata["provider_message_id"] == "<keep@example.com>"
        assert results[0].metadata["mailbox"] == "INBOX"
        assert results[0].metadata["list_id"] == "<news.example.com>"
        assert results[0].metadata["to"] == "me@example.com"
        assert results[0].metadata["date"] == "2026-10-03T12:00:00Z"
        assert results[0].metadata["in_reply_to"] == "<prev@example.com>"
        assert results[0].metadata["rfc_message_id"] == "<keep@example.com>"
        assert results[0].metadata["provider_message_id"] == "<keep@example.com>"

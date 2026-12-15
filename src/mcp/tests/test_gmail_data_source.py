# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

"""Tests for GmailDataSource (Phase F Day 3).

**Rewritten 2026-08-09.** The previous version stubbed ``_call_mcp`` with
fabricated structured data — ``[{"id": "m1", "snippet": "snip1"}]`` — a shape
the google-workspace-mcp server has never emitted. It returns prose. So these
tests passed for the life of the connector while every real query returned
zero results, and they are the reason the defect survived: the fake encoded an
API that did not exist, and the suite then defended it.

Every stub below is the server's real output. Reply-format parsing is covered
separately in ``test_gmail_datasource_parsing.py``; this file covers the
query orchestration on top of it.
"""
from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, patch

import pytest

from plugins.gmail.data_source import GmailDataSource


def _search_reply(*ids: str) -> str:
    """The real ``search_gmail_messages`` reply shape."""
    blocks = "\n\n".join(
        f"  {i}. Message ID: {mid}\n"
        f"     Web Link: https://mail.google.com/mail/u/0/#all/{mid}\n"
        f"     Thread ID: {mid}\n"
        f"     Thread Link: https://mail.google.com/mail/u/0/#all/{mid}"
        for i, mid in enumerate(ids, start=1)
    )
    return f"Found {len(ids)} messages matching 'hello':\n\n📧 MESSAGES:\n{blocks}"


def _detail_reply(mid: str) -> str:
    """The real ``get_gmail_message_content`` reply shape."""
    return (
        f"Subject: Subject {mid}\n"
        f"From: sender-{mid}@example.com\n"
        f"Date: Mon, 10 Aug 2026 01:02:35 GMT\n"
        f"To: me@example.com\n"
        f"List-Id: <notes.example.com>\n"
        f"\n--- BODY ---\n"
        f"Body of {mid}"
    )


class TestGmailDataSource:
    def test_is_configured_requires_bearer_client_id_and_account(self, monkeypatch):
        ds = GmailDataSource()
        monkeypatch.delenv("CERID_CONNECTORS_BEARER", raising=False)
        monkeypatch.delenv("GOOGLE_OAUTH_CLIENT_ID", raising=False)
        monkeypatch.delenv("USER_GOOGLE_EMAIL", raising=False)
        assert ds.is_configured() is False
        monkeypatch.setenv("CERID_CONNECTORS_BEARER", "tok")
        monkeypatch.setenv("GOOGLE_OAUTH_CLIENT_ID", "id")
        # Bearer + client id are not sufficient: every sibling tool requires
        # user_google_email, and without it the server rejects each call as a
        # validation error that this class surfaces as an empty result set.
        # Reporting "configured" there is what made the outage look like an
        # empty mailbox for as long as it did.
        assert ds.is_configured() is False
        monkeypatch.setenv("USER_GOOGLE_EMAIL", "someone@example.com")
        assert ds.is_configured() is True

    @pytest.mark.asyncio
    async def test_query_search_then_hydrate(self, monkeypatch):
        ds = GmailDataSource()
        monkeypatch.setenv("GMAIL_MAX_FULL_FETCH", "2")

        async def _stub(tool, args):
            if tool == "search_gmail_messages":
                return _search_reply("m1", "m2", "m3")
            if tool == "get_gmail_message_content":
                return _detail_reply(args["message_id"])
            return None

        with patch.object(ds, "_call_mcp", AsyncMock(side_effect=_stub)):
            results = await ds.query("hello")

        # Top 2 hydrated, m3 cited by id only
        assert len(results) == 3
        assert results[0].title == "Subject m1"
        assert "Body of m1" in results[0].content
        assert "sender-m1@example.com" in results[0].content
        assert results[0].confidence == 0.75
        assert results[2].confidence == 0.55
        assert "m3" in results[2].title
        assert results[0].metadata["provider_message_id"] == "m1"
        assert results[0].metadata["provider_thread_id"] == "m1"
        assert results[0].metadata["list_id"] == "<notes.example.com>"
        assert results[2].metadata["provider_message_id"] == "m3"

    def test_metadata_keeps_the_api_id_apart_from_the_rfc_id(self):
        from plugins.gmail.data_source import _gmail_metadata

        meta = _gmail_metadata(
            {"id": "api-1", "thread_id": "thr-1"},
            {
                "message-id": "<rfc@example.com>",
                "to": "me@example.com",
                "date": "Tue, 1 Oct 2026 00:00:00 +0000",
                "in-reply-to": "<prev@example.com>",
                "references": "<prev@example.com>",
            },
        )
        assert meta["provider_message_id"] == "api-1"
        assert meta["rfc_message_id"] == "<rfc@example.com>"
        assert meta["to"] == "me@example.com"
        assert meta["date"] == "Tue, 1 Oct 2026 00:00:00 +0000"
        assert meta["in_reply_to"] == "<prev@example.com>"
        assert meta["references"] == "<prev@example.com>"
        blank = _gmail_metadata({"id": "api-1"}, {"in-reply-to": "  "})
        assert "in_reply_to" not in blank

    @pytest.mark.asyncio
    async def test_query_sends_page_size_not_max_results(self, monkeypatch):
        """The server rejects unknown keywords via pydantic and returns the
        error as a RESULT, so a wrong name is silent. Pin the name."""
        ds = GmailDataSource()
        seen: dict[str, dict] = {}

        async def _stub(tool, args):
            seen[tool] = args
            return _search_reply("m1") if tool == "search_gmail_messages" else _detail_reply("m1")

        with patch.object(ds, "_call_mcp", AsyncMock(side_effect=_stub)):
            await ds.query("hello", max_results=7)

        assert seen["search_gmail_messages"]["page_size"] == 7
        assert "max_results" not in seen["search_gmail_messages"]

    @pytest.mark.asyncio
    async def test_query_returns_empty_on_search_failure(self):
        ds = GmailDataSource()
        with patch.object(ds, "_call_mcp", AsyncMock(side_effect=RuntimeError("breaker"))):
            results = await ds.query("hello")
        assert results == []

    @pytest.mark.asyncio
    async def test_a_validation_error_returned_as_a_result_yields_nothing(self):
        """How #12 hid: an argument error arrives as a normal tool result whose
        content is the error text, so `except` never fires. It must produce no
        results rather than a bogus one."""
        ds = GmailDataSource()
        err = (
            "1 validation error for call[search_gmail_messages]\n"
            "max_results\n  Unexpected keyword argument"
        )
        with patch.object(ds, "_call_mcp", AsyncMock(return_value=err)):
            assert await ds.query("hello") == []

    @pytest.mark.asyncio
    async def test_query_skips_failed_content_fetches(self, monkeypatch):
        ds = GmailDataSource()
        monkeypatch.setenv("GMAIL_MAX_FULL_FETCH", "2")
        call_count = {"n": 0}

        async def _stub(tool, args):
            if tool == "search_gmail_messages":
                return _search_reply("m1", "m2")
            call_count["n"] += 1
            if call_count["n"] == 1:
                raise RuntimeError("content fetch failed")
            return _detail_reply("m2")

        with patch.object(ds, "_call_mcp", AsyncMock(side_effect=_stub)):
            results = await ds.query("hello")

        # First content fetch failed → skipped; second succeeded
        assert len(results) == 1
        assert results[0].title == "Subject m2"


class TestAccountArgument:
    """``user_google_email`` rides on every sibling call.

    The live tools/list schema (probed 2026-08-27) declares it REQUIRED on
    every google-workspace tool except ``start_google_auth``. Cerid sent it on
    none, so the server answered "1 validation error … Missing required
    argument" as a tool RESULT — not an exception — and the connector logged
    "returned 0 results" on every query for the life of the integration.

    These assert on ``_call_mcp`` rather than through ``query()`` on purpose:
    the injection lives there, so a test that stubs ``_call_mcp`` (as the rest
    of this file does) would step straight over the thing being pinned.
    """

    @pytest.mark.asyncio
    async def test_call_mcp_injects_account(self, monkeypatch):
        monkeypatch.setenv("USER_GOOGLE_EMAIL", "someone@example.com")
        ds = GmailDataSource()
        pool = AsyncMock()
        pool.call_tool = AsyncMock(return_value="ok")
        with patch("core.mcp_clients.client_pool.get_pool", return_value=pool):
            await ds._call_mcp("search_gmail_messages", {"query": "hi"})
        sent = pool.call_tool.await_args.args[2]
        assert sent["user_google_email"] == "someone@example.com"
        assert sent["query"] == "hi"

    @pytest.mark.asyncio
    async def test_call_mcp_does_not_override_explicit_account(self, monkeypatch):
        monkeypatch.setenv("USER_GOOGLE_EMAIL", "default@example.com")
        ds = GmailDataSource()
        pool = AsyncMock()
        pool.call_tool = AsyncMock(return_value="ok")
        with patch("core.mcp_clients.client_pool.get_pool", return_value=pool):
            await ds._call_mcp(
                "search_gmail_messages",
                {"query": "hi", "user_google_email": "explicit@example.com"},
            )
        assert (
            pool.call_tool.await_args.args[2]["user_google_email"]
            == "explicit@example.com"
        )


class TestAdaptQuery:
    """Gmail searches message CONTENT, so the inherited keyword-join default
    sent words describing the request rather than the mail. A live call went out
    as `Query: 'summarize recent email'` and correctly returned 0 messages."""

    def test_operator_syntax_passes_through_untouched(self):
        ds = GmailDataSource()
        for q in ("from:alice@example.com", "in:inbox newer_than:7d", "has:attachment"):
            assert ds.adapt_query(q, ["ignored"]) == q

    def test_content_terms_survive(self):
        ds = GmailDataSource()
        out = ds.adapt_query("find the invoice from acme", ["find", "invoice", "acme"])
        assert "invoice" in out and "acme" in out
        assert "find" not in out.split()

    def test_meta_only_question_falls_back_to_recency(self):
        """The failing live case. "summarize my recent email" describes the ask,
        not the mail — searching bodies for it is correct and useless."""
        ds = GmailDataSource()
        out = ds.adapt_query("summarize my recent email", ["summarize", "recent", "email"])
        assert out == "in:inbox newer_than:30d"

    def test_fallback_is_bounded(self):
        """A chat question must never walk the whole mailbox."""
        ds = GmailDataSource()
        out = ds.adapt_query("show me my inbox", ["show", "inbox"])
        assert "newer_than:" in out


class TestHydrationDegradesGracefully:
    """A found message the user never sees is the same silent-zero failure this
    connector spent its life in. Search hits must survive hydration problems."""

    @pytest.mark.asyncio
    async def test_hydration_timeout_still_returns_citations(self, monkeypatch):
        monkeypatch.setenv("USER_GOOGLE_EMAIL", "a@example.com")
        ds = GmailDataSource()

        async def _slow(tool, args):
            if tool == "search_gmail_messages":
                return _search_reply("m1", "m2", "m3")
            await asyncio.sleep(5)  # never finishes inside the budget

        monkeypatch.setattr(
            "plugins.gmail.data_source._HYDRATE_BUDGET_S", 0.05, raising=False,
        )
        with patch.object(ds, "_call_mcp", _slow):
            out = await ds.query("in:inbox")
        assert out, "search hits must survive a hydration timeout"
        assert all(r.source_name == "Gmail" for r in out)

    @pytest.mark.asyncio
    async def test_per_message_failure_does_not_lose_the_others(self, monkeypatch):
        monkeypatch.setenv("USER_GOOGLE_EMAIL", "a@example.com")
        ds = GmailDataSource()
        calls = {"n": 0}

        async def _flaky(tool, args):
            if tool == "search_gmail_messages":
                return _search_reply("m1", "m2", "m3")
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("one bad message")
            return _detail_reply(args["message_id"])

        with patch.object(ds, "_call_mcp", _flaky):
            out = await ds.query("in:inbox")
        # The failed one is skipped (a tested decision, unchanged); the others
        # still come back.
        assert out, "one unreadable message must not lose the rest"


class TestGmailRelevance:
    def test_mail_words_and_operators_are_relevant(self):
        ds = GmailDataSource()
        for query in (
            "check my email",
            "any e-mail from today",
            "open gmail",
            "what's in the inbox",
            "mailbox status",
            "message from the meeting",
            "who is the sender",
            "any reply in that thread",
            "open the attachment",
            "from:alice@example.com",
            "subject:invoice",
            "label:trips",
            "filename:receipt.pdf",
        ):
            assert ds.is_relevant(query, []) is True, query

    def test_person_oriented_questions_are_relevant(self):
        ds = GmailDataSource()
        for query in (
            "from Sarah",
            "from sarah",
            "did Sarah write",
            "Did Alex write me back",
        ):
            assert ds.is_relevant(query, []) is True, query

    def test_an_ordinary_question_is_not_a_mailbox_query(self):
        ds = GmailDataSource()
        for query in (
            "what is the capital of France",
            "from the docs, how does auth work",
            "from a friend",
            "Who wrote Moby Dick?",
            "What is the boiling point of ethanol?",
            "",
        ):
            assert ds.is_relevant(query, ["email"]) is False, query

# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

"""A deleted Source must not have its queued webhook payloads ingested.

Deleting the source removes ``cerid:webhook_inbox:{id}``. The drain drops a
leftover key when Neo4j confirms the node is gone, and leaves the list in
place when that lookup is unavailable.
"""
from __future__ import annotations

import json
from unittest.mock import patch

import pytest

_ENTRY = json.dumps({"normalized": [{"content": "queued payload", "title": "t"}]})
_KEY = "cerid:webhook_inbox:src-1"
_SOURCE = {"id": "src-1", "kind": "webhook", "config": {"domain": "inbox"}, "status": "connected"}


class _InboxRedis:
    def __init__(self, entries: list[str] | None = None):
        self.store: dict[str, list[str]] = {}
        if entries is not None:
            self.store[_KEY] = list(entries)
        self.deleted: list[str] = []

    def delete(self, key):
        self.deleted.append(key)
        self.store.pop(key, None)
        return 1

    def scan_iter(self, match=None, count=None):
        yield from list(self.store)

    def lpop(self, key):
        lst = self.store.get(key)
        if not lst:
            return None
        return lst.pop(0)

    def rpush(self, key, val):
        self.store.setdefault(key, []).append(val)


class _BoomRedis(_InboxRedis):
    def delete(self, key):
        raise ConnectionError("redis down")


async def _delete_source(redis):
    from app.routers.sources import delete_source

    with (
        patch("app.routers.sources.get_neo4j", return_value=object()),
        patch("app.routers.sources.srcdb.get_source", return_value=_SOURCE),
        patch("app.routers.sources.srcdb.delete_source") as removed,
        patch("app.routers.sources.sync_cursor.clear_cursor"),
        patch("app.routers.sources.get_redis", return_value=redis),
    ):
        await delete_source("src-1")
    return removed


async def _drain(redis, *, driver, get_source):
    from app.scheduler import _run_webhook_drain

    ingest = patch("app.services.ingestion.ingest_content")
    with (
        patch("app.scheduler.get_redis", return_value=redis),
        patch("app.scheduler.get_neo4j", return_value=driver),
        patch("app.db.neo4j.sources.get_source", side_effect=get_source),
        ingest as spy,
    ):
        await _run_webhook_drain()
    return spy


@pytest.mark.asyncio
async def test_deleting_a_source_drops_its_inbox_before_the_drain():
    """A queued payload is deleted with the source, then the drain ingests nothing."""
    redis = _InboxRedis([_ENTRY])
    removed = await _delete_source(redis)

    removed.assert_called_once()
    assert _KEY not in redis.store
    assert redis.deleted == [_KEY]

    spy = await _drain(redis, driver=object(), get_source=lambda _d, _sid: None)
    spy.assert_not_called()
    assert _KEY not in redis.store


@pytest.mark.asyncio
async def test_redis_failure_does_not_fail_source_delete():
    from app.routers.sources import delete_source

    redis = _BoomRedis([_ENTRY])
    with (
        patch("app.routers.sources.get_neo4j", return_value=object()),
        patch("app.routers.sources.srcdb.get_source", return_value=_SOURCE),
        patch("app.routers.sources.srcdb.delete_source") as removed,
        patch("app.routers.sources.sync_cursor.clear_cursor"),
        patch("app.routers.sources.get_redis", return_value=redis),
        patch("app.routers.sources.log_swallowed_error") as swallowed,
    ):
        await delete_source("src-1")

    removed.assert_called_once()
    assert _KEY in redis.store
    assert swallowed.call_args.args[0] == "sources.delete_source.webhook_inbox"
    assert isinstance(swallowed.call_args.args[1], ConnectionError)


@pytest.mark.asyncio
async def test_drain_discards_an_inbox_with_no_source():
    redis = _InboxRedis([_ENTRY])
    spy = await _drain(redis, driver=object(), get_source=lambda _d, _sid: None)
    spy.assert_not_called()
    assert _KEY not in redis.store
    assert redis.deleted == [_KEY]


@pytest.mark.asyncio
async def test_drain_leaves_the_inbox_when_neo4j_is_unavailable():
    redis = _InboxRedis([_ENTRY])
    spy = await _drain(redis, driver=None, get_source=lambda _d, _sid: None)
    spy.assert_not_called()
    assert redis.store[_KEY] == [_ENTRY]
    assert redis.deleted == []


@pytest.mark.asyncio
async def test_drain_leaves_the_inbox_when_the_lookup_raises():
    redis = _InboxRedis([_ENTRY])

    def _down(_driver, _source_id):
        raise RuntimeError("neo4j down")

    spy = await _drain(redis, driver=object(), get_source=_down)
    spy.assert_not_called()
    assert redis.store[_KEY] == [_ENTRY]
    assert redis.deleted == []

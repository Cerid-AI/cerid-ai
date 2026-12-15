# Copyright (c) 2026 Justin Michaels. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

"""Private Mode is per user in multi-user mode, one server level otherwise.

One Redis key used to hold the level for every user, tab and API caller, so one
user's toggle changed it for everyone. In multi-user mode the level now lives
under ``cerid:private_mode:user:<user_id>``, resolved from the per-request user
contextvar; single-user mode keeps ``cerid:private_mode:global``.
"""
from __future__ import annotations

import asyncio
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import app.services.private_mode as pm
from app.routers.settings import router
from core.context.identity import user_id_var


class _FakeRedis:
    def __init__(self) -> None:
        self.kv: dict[str, str] = {}
        self.zsets: dict[str, dict[str, float]] = {}
        self.down = False

    def _check(self) -> None:
        if self.down:
            raise ConnectionError("redis down")

    def get(self, key):
        self._check()
        return self.kv.get(key)

    def set(self, key, value):
        self._check()
        self.kv[key] = value

    def delete(self, *keys):
        for k in keys:
            self.kv.pop(k, None)
            self.zsets.pop(k, None)

    def zadd(self, key, mapping):
        self.zsets.setdefault(key, {}).update(mapping)

    def zrem(self, key, member):
        self.zsets.get(key, {}).pop(member, None)

    def zremrangebyscore(self, key, lo, hi):
        z = self.zsets.get(key, {})
        for m in [m for m, s in z.items() if s <= hi]:
            del z[m]

    def zcard(self, key):
        return len(self.zsets.get(key, {}))


@pytest.fixture
def redis():
    fake = _FakeRedis()
    pm._last_known_level = 0
    pm._last_known_user_levels.clear()
    with patch.object(pm, "get_redis", return_value=fake), \
            patch("app.routers.settings.get_redis", return_value=fake):
        yield fake
    pm._last_known_level = 0
    pm._last_known_user_levels.clear()


@pytest.fixture
def client(redis):
    app = FastAPI()

    @app.middleware("http")
    async def _as_user(request, call_next):
        # Stands in for TenantContextMiddleware: the user comes from the
        # (test) auth header, never from the body or query.
        token = user_id_var.set(request.headers.get("x-test-user") or None)
        try:
            return await call_next(request)
        finally:
            user_id_var.reset(token)

    app.include_router(router)
    return TestClient(app)


def _as(user: str) -> dict[str, str]:
    return {"x-test-user": user}


def test_user_a_enabling_private_mode_does_not_change_user_b(client, redis):
    assert client.post("/settings/private-mode", json={"level": 2}, headers=_as("alice")).json() == {"level": 2}

    assert client.get("/settings/private-mode", headers=_as("alice")).json() == {"level": 2}
    assert client.get("/settings/private-mode", headers=_as("bob")).json() == {"level": 0}
    assert redis.kv == {"cerid:private_mode:user:alice": "2"}


def test_user_a_level_blocks_a_writes_not_b(redis):
    redis.kv["cerid:private_mode:user:alice"] = "1"

    token = user_id_var.set("alice")
    try:
        assert pm.saves_blocked() is True
    finally:
        user_id_var.reset(token)

    token = user_id_var.set("bob")
    try:
        assert pm.saves_blocked() is False
    finally:
        user_id_var.reset(token)


def test_strip_injected_context_follows_the_callers_level(redis):
    redis.kv["cerid:private_mode:user:alice"] = "2"
    msgs = [{"role": "system", "content": "<!--cerid:kb-context--> secret"}, {"role": "user", "content": "hi"}]

    token = user_id_var.set("alice")
    try:
        assert len(pm.strip_injected_context(msgs)) == 1
    finally:
        user_id_var.reset(token)
    token = user_id_var.set("bob")
    try:
        assert len(pm.strip_injected_context(msgs)) == 2
    finally:
        user_id_var.reset(token)


def test_user_reset_clears_only_their_level(client, redis):
    client.post("/settings/private-mode", json={"level": 3}, headers=_as("alice"))
    client.post("/settings/private-mode", json={"level": 1}, headers=_as("bob"))

    assert client.delete("/settings/private-mode", headers=_as("alice")).json() == {"level": 0}

    assert client.get("/settings/private-mode", headers=_as("alice")).json() == {"level": 0}
    assert client.get("/settings/private-mode", headers=_as("bob")).json() == {"level": 1}


def test_l4_session_registries_are_per_user(client, redis):
    body = {"level": 4, "session_id": "tab-1"}
    client.post("/settings/private-mode", json=body, headers=_as("alice"))
    client.post("/settings/private-mode", json={"level": 4, "session_id": "tab-2"}, headers=_as("bob"))

    # Alice's last L4 tab closing drops her level; Bob's L4 hold is untouched.
    r = client.post("/settings/private-mode/session-wipe", json={"session_id": "tab-1"}, headers=_as("alice"))
    assert r.json()["level_after"] == 0
    assert client.get("/settings/private-mode", headers=_as("bob")).json() == {"level": 4}


def test_operator_floor_applies_to_every_user(redis):
    redis.kv[pm.PRIVATE_MODE_KEY] = "1"
    redis.kv["cerid:private_mode:user:alice"] = "0"

    token = user_id_var.set("alice")
    try:
        assert pm.get_private_mode_level() == 1
    finally:
        user_id_var.reset(token)


def test_post_level_0_under_an_operator_floor_returns_the_effective_level(client, redis):
    """The toggle's reply is what the gates enforce, and names the floor."""
    redis.kv[pm.PRIVATE_MODE_KEY] = "2"

    off = client.post("/settings/private-mode", json={"level": 0}, headers=_as("alice"))
    assert off.json() == {"level": 2, "operator_floor": 2}

    # What GET and the gates report is the same level.
    assert client.get("/settings/private-mode", headers=_as("alice")).json() == {"level": 2, "operator_floor": 2}
    token = user_id_var.set("alice")
    try:
        assert pm.get_private_mode_level() == 2
    finally:
        user_id_var.reset(token)

    # A request above the floor is the user's own level; no floor is named.
    assert client.post("/settings/private-mode", json={"level": 3}, headers=_as("alice")).json() == {"level": 3}


def test_delete_under_an_operator_floor_returns_the_effective_level(client, redis):
    redis.kv[pm.PRIVATE_MODE_KEY] = "1"

    assert client.delete("/settings/private-mode", headers=_as("alice")).json() == {"level": 1, "operator_floor": 1}


def test_no_context_reads_the_global_key_not_zero(redis):
    """Background work with no request context fails safe to the server level."""
    redis.kv[pm.PRIVATE_MODE_KEY] = "2"
    redis.kv["cerid:private_mode:user:alice"] = "4"

    assert user_id_var.get() is None
    assert pm.get_private_mode_level() == 2
    assert pm.saves_blocked() is True


def test_background_task_started_in_a_request_keeps_the_callers_level(redis):
    redis.kv["cerid:private_mode:user:alice"] = "1"

    async def scenario() -> tuple[bool, bool]:
        token = user_id_var.set("alice")
        try:
            in_task = asyncio.create_task(asyncio.to_thread(pm.saves_blocked))
        finally:
            user_id_var.reset(token)
        return await in_task, pm.saves_blocked()

    in_task, outside = asyncio.run(scenario())
    assert in_task is True
    assert outside is False


def test_redis_failure_holds_each_users_last_known_level(redis):
    redis.kv["cerid:private_mode:user:alice"] = "3"
    token = user_id_var.set("alice")
    try:
        assert pm.get_private_mode_level() == 3
        redis.down = True
        assert pm.get_private_mode_level() == 3
        token_b = user_id_var.set("bob")
        try:
            assert pm.get_private_mode_level() == 0  # never observed: cold start
        finally:
            user_id_var.reset(token_b)
    finally:
        user_id_var.reset(token)


def test_single_user_mode_is_unchanged(client, redis):
    """No user context: the one global key, shared as before."""
    assert client.post("/settings/private-mode", json={"level": 2}).json() == {"level": 2}

    assert redis.kv == {pm.PRIVATE_MODE_KEY: "2"}
    assert client.get("/settings/private-mode").json() == {"level": 2}
    assert pm.level_key() == pm.PRIVATE_MODE_KEY
    assert pm.l4_sessions_key() == "cerid:private_mode:l4_sessions"
    client.delete("/settings/private-mode")
    assert redis.kv == {pm.PRIVATE_MODE_KEY: "0"}

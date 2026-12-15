# Copyright (c) 2026 Justin Michaels. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

"""
In-memory sliding window rate limiter with per-client isolation.

Each ``X-Client-ID`` value gets its own independent rate bucket so that
one consumer (e.g. the GUI) cannot starve another (e.g. cli-ingest).

Limits are configured in ``config.settings.CLIENT_RATE_LIMITS``.
Supports X-Forwarded-For behind trusted proxies (TRUSTED_PROXIES env var).
Adds IETF RateLimit-* response headers on rate-limited paths.
"""
from __future__ import annotations

import asyncio
import ipaddress
import math
import os
import time
from collections import defaultdict

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse

# Trusted proxy networks — when direct peer is trusted, use X-Forwarded-For.
# Comma-separated CIDRs or IPs, e.g. "172.17.0.0/16,10.0.0.1"
_trusted_raw = os.getenv("TRUSTED_PROXIES", "")  # env-capture-allowed: rate-limit allowlist — read once at middleware init
TRUSTED_PROXIES: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
for _cidr in _trusted_raw.split(","):
    _cidr = _cidr.strip()
    if _cidr:
        try:
            TRUSTED_PROXIES.append(ipaddress.ip_network(_cidr, strict=False))
        except ValueError:
            pass


def get_client_ip(request: Request) -> str:
    """Resolve client IP, respecting X-Forwarded-For behind trusted proxies."""
    direct = request.client.host if request.client else "unknown"
    if not TRUSTED_PROXIES or direct == "unknown":
        return direct
    try:
        addr = ipaddress.ip_address(direct)
        if any(addr in net for net in TRUSTED_PROXIES):
            forwarded = request.headers.get("X-Forwarded-For", "")
            if forwarded:
                # Walk from right to left; return first IP not in trusted proxies
                for ip_str in reversed(forwarded.split(",")):
                    ip_str = ip_str.strip()
                    try:
                        ip = ipaddress.ip_address(ip_str)
                        if not any(ip in net for net in TRUSTED_PROXIES):
                            return ip_str
                    except ValueError:
                        continue
                # All IPs in chain are trusted — use leftmost as best guess
                return forwarded.split(",")[0].strip()
    except ValueError:
        pass
    return direct


class RateLimitMiddleware(BaseHTTPMiddleware):
    def __init__(self, app):
        super().__init__(app)
        self._hits: dict[str, list[float]] = defaultdict(list)
        # Per-key locks to avoid blocking unrelated endpoints
        self._locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._last_sweep: float = 0.0

    # Prefixes whose GETs must still be rate-limited (polling / admin surfaces).
    # Anything outside these prefixes keeps the read-only GET exemption.
    _GET_LIMITED_PREFIXES: tuple[str, ...] = ("/admin/", "/observability/")

    # Idle-bucket reclamation. Without this, every distinct rate-limit key
    # lingers forever — a slow memory leak. We prune timestamps older than the
    # largest sane window and drop now-empty, unlocked buckets.
    _SWEEP_INTERVAL: float = 60.0
    _MAX_WINDOW: float = 3600.0

    def _sweep_idle_buckets(self, now: float) -> None:
        stale: list[str] = []
        for key, hits in list(self._hits.items()):
            fresh = [t for t in hits if now - t < self._MAX_WINDOW]
            if fresh:
                self._hits[key] = fresh
                continue
            lock = self._locks.get(key)
            if lock is None or not lock.locked():
                stale.append(key)
        for key in stale:
            self._hits.pop(key, None)
            self._locks.pop(key, None)

    async def dispatch(self, request: Request, call_next):
        from config.settings import CLIENT_RATE_LIMITS

        path = request.url.path
        method = request.method

        # GET requests are read-only lookups — generally exempt from rate limiting
        # to avoid exhausting the budget with report fetches, health checks, etc.
        # Exception: GETs on /admin/* and /observability/* are polling surfaces
        # whose cost is non-trivial and whose abuse vector is real (audit C-11).
        if method == "GET" and not path.startswith(self._GET_LIMITED_PREFIXES):
            return await call_next(request)

        # MCP SSE transport and health paths are internal — exempt.
        # Note: /setup/* was previously exempt, which allowed unthrottled bursts
        # against state-mutating /setup/configure, /setup/validate-key, etc.
        # (audit C-11). It is now rate-limited like any other router.
        if path.startswith(("/mcp/", "/health")):
            return await call_next(request)

        # Opportunistic reclamation of idle buckets (bounds memory growth).
        now_sweep = time.time()
        if now_sweep - self._last_sweep > self._SWEEP_INTERVAL:
            self._sweep_idle_buckets(now_sweep)
            self._last_sweep = now_sweep

        # Per-client isolation via X-Client-ID (set by RequestIDMiddleware).
        # Only KNOWN clients get their own budget; unknown / attacker-supplied
        # ids all collapse onto the shared "_default" bucket so rotating the
        # header cannot spawn unbounded per-key state. The resolved client IP
        # is folded into the key so header rotation cannot bypass the limit.
        # The bucket key is the client id plus the client IP. X-Client-Key is
        # a credential: it is not read, logged, or used as a metric label.
        client_id = request.headers.get("x-client-id", "gui")
        if client_id in CLIENT_RATE_LIMITS:
            client_limits = CLIENT_RATE_LIMITS[client_id]
            key_id = client_id
        else:
            client_limits = CLIENT_RATE_LIMITS.get("_default", {})
            key_id = "_default"
        client_ip = get_client_ip(request)

        for prefix, (max_req, window) in client_limits.items():
            if path.startswith(prefix):
                key = f"client:{key_id}:ip:{client_ip}:{prefix}"
                async with self._locks[key]:
                    now = time.time()
                    self._hits[key] = [t for t in self._hits[key] if now - t < window]
                    current = len(self._hits[key])

                    if current >= max_req:
                        reset = int(max(1, math.ceil(window - (now - self._hits[key][0]))))
                        return JSONResponse(
                            status_code=429,
                            content={
                                "detail": f"Rate limit exceeded. Max {max_req} requests per {window}s.",
                                "retry_after": reset,
                            },
                            headers={
                                "RateLimit-Limit": str(max_req),
                                "RateLimit-Remaining": "0",
                                "RateLimit-Reset": str(reset),
                                "Retry-After": str(reset),
                            },
                        )

                    self._hits[key].append(now)
                    remaining = max_req - current - 1
                    reset = math.ceil(window - (now - self._hits[key][0]))

                response = await call_next(request)
                response.headers["RateLimit-Limit"] = str(max_req)
                response.headers["RateLimit-Remaining"] = str(remaining)
                response.headers["RateLimit-Reset"] = str(reset)
                return response

        return await call_next(request)

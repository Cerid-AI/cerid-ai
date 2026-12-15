# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2
"""Read-only allowlist for /ops/logs and /ops/metrics, and the order Caddy runs.

POST is allowed only on the query endpoints the built-in pages call. Every
other method is 405, and that refusal stays the first handler in the route.

Sibling handle blocks are reordered per site, so the allowlist and the
refusals sit inside each route. The order assertion runs on adapted JSON:
`caddy adapt` when a binary is on CADDY_BIN or PATH, a committed fixture
whose recorded sha256 matches the Caddyfile, or a skip that names the
regeneration script. Hand-built samples exercise the assertion without a
binary.
"""
from __future__ import annotations

import hashlib
import json
import os
import shlex
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
CADDY = REPO / "stacks" / "gateway" / "Caddyfile"
FIXTURE = REPO / "scripts" / "tests" / "fixtures" / "gateway-caddy.adapt.json"
FIXTURE_SHA = REPO / "scripts" / "tests" / "fixtures" / "gateway-caddy.adapt.sha256"
REGEN = "scripts/gateway-adapt-fixture.sh"

DENIED = (
    "/api/v1/admin",
    "/snapshot",
    "/insert",
    "/api/v1/import",
    "/internal",
    "/-/",
    "/debug",
)


def _code(text: str) -> str:
    return "\n".join(line.split("#", 1)[0] for line in text.splitlines())


def _block(text: str, header: str) -> str:
    start = text.find(header)
    assert start != -1, header
    i = text.find("{", start)
    depth = 0
    for j in range(i, len(text)):
        if text[j] == "{":
            depth += 1
        elif text[j] == "}":
            depth -= 1
            if depth == 0:
                return text[start : j + 1]
    raise AssertionError(f"unclosed {header}")


def _snippet(text: str) -> str:
    code = _code(text)
    _head, marker, tail = code.partition("(suite_routes)")
    if not marker:
        pytest.skip("this tree's Caddyfile has no suite routes (the public tree keeps its own)")
    return tail.split(":443", 1)[0]


LOG_ALLOW = (
    "/ops/logs/select/vmui",
    "/ops/logs/select/vmui/*",
    "/ops/logs/select/logsql/*",
)

METRICS_ALLOW = (
    "/ops/metrics/vmui",
    "/ops/metrics/vmui/*",
    "/ops/metrics/api/v1/query*",
    "/ops/metrics/api/v1/label*",
    "/ops/metrics/api/v1/series*",
    "/ops/metrics/api/v1/export*",
    "/ops/metrics/api/v1/status/tsdb*",
    "/ops/metrics/api/v1/status/active_queries*",
    "/ops/metrics/api/v1/status/top_queries*",
    "/ops/metrics/api/v1/status/metric_names_stats*",
    "/ops/metrics/prometheus/api/v1/query*",
    "/ops/metrics/prometheus/api/v1/label*",
    "/ops/metrics/prometheus/api/v1/series*",
    "/ops/metrics/prometheus/api/v1/export*",
    "/ops/metrics/prometheus/api/v1/status/tsdb*",
    "/ops/metrics/prometheus/api/v1/status/active_queries*",
    "/ops/metrics/prometheus/api/v1/status/top_queries*",
    "/ops/metrics/prometheus/api/v1/status/metric_names_stats*",
)

# POST the pages issue. Same four families under both metrics prefixes.
LOG_POST = ("/ops/logs/select/logsql/*",)
METRICS_POST = (
    "/ops/metrics/api/v1/query*",
    "/ops/metrics/api/v1/series*",
    "/ops/metrics/api/v1/label*",
    "/ops/metrics/api/v1/export*",
    "/ops/metrics/prometheus/api/v1/query*",
    "/ops/metrics/prometheus/api/v1/series*",
    "/ops/metrics/prometheus/api/v1/label*",
    "/ops/metrics/prometheus/api/v1/export*",
)

_METRIC_CALLS = (
    "api/v1/query",
    "api/v1/query_range",
    "api/v1/labels",
    "api/v1/label/__name__/values",
    "api/v1/series",
    "api/v1/export",
    "api/v1/export/csv",
    "api/v1/status/tsdb",
    "api/v1/status/active_queries",
    "api/v1/status/top_queries",
    "api/v1/status/metric_names_stats",
)


def _code_lines(text: str) -> list[str]:
    return [line.split("#", 1)[0].strip() for line in text.splitlines()]


def _closing_brace(lines: list[str], index: int) -> int:
    depth = 0
    while index < len(lines):
        depth += lines[index].count("{") - lines[index].count("}")
        if depth == 0:
            return index
        index += 1
    raise AssertionError("unclosed block")


def _matcher_body(lines: list[str], start: int, end: int) -> list:
    """Conditions in lines[start:end]. A nested `not { }` is `("not", inner)`."""
    body: list = []
    index = start
    while index < end:
        line = lines[index]
        if line.endswith("{"):
            close = _closing_brace(lines, index)
            body.append((line[:-1].strip(), _matcher_body(lines, index + 1, close)))
            index = close + 1
            continue
        if line:
            body.append(line)
        index += 1
    return body


def _named_matchers(route: str) -> dict[str, list]:
    lines = _code_lines(route)
    found: dict[str, list] = {}
    index = 0
    while index < len(lines):
        line = lines[index]
        if line.startswith("@") and line.endswith("{"):
            name = line.split()[0]
            close = _closing_brace(lines, index)
            found[name] = _matcher_body(lines, index + 1, close)
            index = close + 1
            continue
        if line.startswith("@") and " " in line:
            name, _, rest = line.partition(" ")
            found[name] = [rest.strip()]
        index += 1
    return found


def _path_matches(path: str, pattern: str) -> bool:
    """Caddy path match: a trailing * is a prefix, anything else is exact."""
    if pattern.endswith("*"):
        return path.startswith(pattern[:-1])
    return path == pattern


def _condition_matches(condition: str, method: str, path: str) -> bool:
    parts = condition.split()
    negated = bool(parts) and parts[0] == "not"
    if negated:
        parts = parts[1:]
    if not parts:
        raise AssertionError(condition)
    kind, args = parts[0], parts[1:]
    if kind == "method":
        matched = method in args
    elif kind == "path":
        matched = any(_path_matches(path, pattern) for pattern in args)
    else:
        raise AssertionError(condition)
    return not matched if negated else matched


def _eval_condition(condition: str | tuple, method: str, path: str) -> bool:
    if isinstance(condition, tuple):
        kind, inner = condition
        if kind != "not":
            raise AssertionError(condition)
        # `not { a; b }` negates the AND of the inner matchers.
        return not all(_eval_condition(item, method, path) for item in inner)
    return _condition_matches(condition, method, path)


def _matcher_matches(matchers: dict[str, list], name: str, method: str, path: str) -> bool:
    return all(_eval_condition(condition, method, path) for condition in matchers[name])


def _matcher_paths(matchers: dict[str, list], name: str) -> list[str]:
    paths: list[str] = []

    def walk(conditions: list) -> None:
        for condition in conditions:
            if isinstance(condition, tuple):
                walk(condition[1])
                continue
            parts = condition.split()
            if parts and parts[0] == "not":
                parts = parts[1:]
            if parts and parts[0] == "path":
                paths.extend(parts[1:])

    walk(matchers[name])
    return paths


def _path_args(conditions: list) -> list[str]:
    found: list[str] = []
    for condition in conditions:
        if isinstance(condition, tuple):
            continue
        parts = condition.split()
        if parts and parts[0] == "path":
            found.extend(parts[1:])
    return found


def _read_post_for(prefix: str) -> tuple[str, ...]:
    if prefix == "/ops/logs":
        return LOG_POST
    if prefix == "/ops/metrics":
        return METRICS_POST
    raise AssertionError(prefix)


def _explicit_patterns(route: str) -> list[str]:
    patterns = []
    for line in _code_lines(route):
        if line.startswith("respond /"):
            patterns.append(shlex.split(line)[1])
    return patterns


def _outcome(route: str, path: str, method: str = "GET") -> int:
    """Status the route block would write, walking directives in source order."""
    matchers = _named_matchers(route)
    lines = [line for line in _code_lines(route) if line]
    index = 0
    while index < len(lines):
        line = lines[index]
        if line.startswith("@") and line.endswith("{"):
            index = _closing_brace(lines, index) + 1
            continue
        if line.startswith("@"):
            index += 1
            continue
        if line.startswith("respond "):
            tokens = shlex.split(line)
            target, code = tokens[1], int(tokens[-1])
            matched = (
                _matcher_matches(matchers, target, method, path)
                if target.startswith("@")
                else _path_matches(path, target)
            )
            if matched:
                return code
        elif line.startswith("redir "):
            tokens = shlex.split(line)
            code = int(tokens[-1])
            if tokens[1].startswith("@"):
                matched = _matcher_matches(matchers, tokens[1], method, path)
            else:
                matched = path == tokens[1]
            if matched:
                return code
        elif line.startswith("reverse_proxy"):
            return 200
        index += 1
    raise AssertionError(f"no outcome for {method} {path}")


def test_query_pages_are_read_only():
    """Prefix routes are read-only behind forward_auth. Host routes are gone.

    GET stays on the page allowlist. POST is allowed only on the query
    endpoints the pages call. PUT and DELETE are 405 everywhere.
    """
    raw = CADDY.read_text(encoding="utf-8")
    snippet = _snippet(raw)
    auth_at = snippet.find("forward_auth @needs_auth")
    assert auth_at != -1
    needs = next(line for line in _code(raw).splitlines() if "@needs_auth" in line and "not path" in line)
    assert "/ops/logs" not in needs
    assert "/ops/metrics" not in needs
    assert raw.count("import suite_routes ") == 2
    assert "logs.localhost" not in raw
    assert "metrics.localhost" not in raw
    assert "@ops_logs_host" not in raw
    assert "@ops_metrics_host" not in raw

    pages = (
        ("logs", "/ops/logs", "9428", LOG_ALLOW, "/ops/logs/select/vmui/", True),
        ("metrics", "/ops/metrics", "8428", METRICS_ALLOW, "/ops/metrics/vmui/", False),
    )
    routes: dict[str, str] = {}
    for name, prefix, port, allow, target, flush in pages:
        header = f"handle @ops_{name} {{"
        block = _block(snippet, header)
        assert auth_at < snippet.find(header)
        assert [line.strip() for line in block.splitlines() if line.strip()][1] == "route {"
        route = _block(block, "route {")
        routes[name] = route
        body = [line for line in _code_lines(route) if line]
        not_get = next(i for i, line in enumerate(body) if line == "not method GET")
        handlers = [
            i
            for i, line in enumerate(body)
            if line.startswith(("respond ", "redir ", "uri ", "reverse_proxy"))
        ]
        explicit = [i for i, line in enumerate(body) if line.startswith("respond /")]
        off = next(i for i, line in enumerate(body) if line.startswith("respond @") and "off_allowlist" in line)
        redir_at = next(i for i, line in enumerate(body) if line.startswith("redir "))
        strip_at = next(i for i, line in enumerate(body) if line.startswith("uri "))
        proxy_at = next(i for i, line in enumerate(body) if line.startswith("reverse_proxy"))
        assert body[handlers[0]] == f'respond @ops_{name}_not_get "Method Not Allowed" 405'
        assert not_get < handlers[0] < explicit[0] < explicit[-1] < off < redir_at < strip_at < proxy_at
        assert f"host.docker.internal:{port}" in body[proxy_at]
        assert body[strip_at] == f"uri @ops_{name}_allow strip_prefix {prefix}"
        assert body[redir_at] == f"redir @ops_{name}_entry {target} 308"
        for fragment in DENIED:
            assert any(f"{prefix}{fragment}" in line for line in body[:off]), (name, fragment)
            if name == "metrics":
                needle = f"{prefix}/prometheus{fragment}"
                assert any(needle in line for line in body[:off]), needle
        if flush:
            assert "flush_interval -1" in route
        else:
            assert "flush_interval" not in route
        matchers = _named_matchers(route)
        post = list(_read_post_for(prefix))
        post_read = matchers[f"@ops_{name}_post_read"]
        gate = matchers[f"@ops_{name}_not_get"]
        assert post_read == ["method POST", f"path {' '.join(post)}"]
        assert gate[0] == "not method GET"
        assert gate[1] == ("not", ["method POST", f"path {' '.join(post)}"])
        assert set(_matcher_paths(matchers, f"@ops_{name}_allow")) == set(allow)
        assert set(_matcher_paths(matchers, f"@ops_{name}_off_allowlist")) == set(allow) | {prefix, f"{prefix}/"}
        assert _outcome(route, prefix) == 308
        assert _outcome(route, prefix + "/") == 308
        assert _outcome(route, target, "POST") == 405
        if name == "logs":
            query = "/ops/logs/select/logsql/query"
        else:
            query = "/ops/metrics/prometheus/api/v1/query_range"
        assert _matcher_matches(matchers, f"@ops_{name}_post_read", "POST", query)
        assert not _matcher_matches(matchers, f"@ops_{name}_not_get", "POST", query)

    for path in (
        "/ops/logs/select/vmui/",
        "/ops/logs/select/vmui/manifest.json",
        "/ops/logs/select/vmui/assets/app.js",
        "/ops/logs/select/logsql/query",
        "/ops/logs/select/logsql/hits",
        "/ops/logs/select/logsql/field_names",
        "/ops/logs/select/logsql/field_values",
        "/ops/logs/select/logsql/stream_field_names",
        "/ops/logs/select/logsql/stream_field_values",
        "/ops/logs/select/logsql/stats_query_range",
        "/ops/logs/select/logsql/query_time_range",
        "/ops/logs/select/logsql/tail",
    ):
        assert _outcome(routes["logs"], path) == 200, path

    metrics_gets = [
        "/ops/metrics/vmui/",
        "/ops/metrics/vmui/config.json",
        "/ops/metrics/vmui/manifest.json",
        "/ops/metrics/vmui/assets/app.js",
    ]
    for call in _METRIC_CALLS:
        metrics_gets.append(f"/ops/metrics/{call}")
        metrics_gets.append(f"/ops/metrics/prometheus/{call}")
    for path in metrics_gets:
        assert _outcome(routes["metrics"], path) == 200, path

    refused = (
        "/ops/metrics/prometheus/api/v1/admin/tsdb/delete_series",
        "/ops/metrics/snapshot/create",
        "/ops/logs/insert/jsonline",
        "/ops/logs/internal/x",
        "/ops/logs/delete/run",
        "/ops/metrics/prometheus/vmui/",
    )
    unlisted = ("/ops/logs/delete/run", "/ops/metrics/prometheus/vmui/")
    for path in refused:
        route = routes["logs"] if path.startswith("/ops/logs") else routes["metrics"]
        assert _outcome(route, path) == 403, path
    for path in unlisted:
        route = routes["logs"] if path.startswith("/ops/logs") else routes["metrics"]
        assert not any(_path_matches(path, pattern) for pattern in _explicit_patterns(route)), path

    log_posts = (
        "/ops/logs/select/logsql/query",
        "/ops/logs/select/logsql/hits",
        "/ops/logs/select/logsql/field_names",
        "/ops/logs/select/logsql/field_values",
        "/ops/logs/select/logsql/stream_field_names",
        "/ops/logs/select/logsql/stream_field_values",
        "/ops/logs/select/logsql/stats_query_range",
        "/ops/logs/select/logsql/query_time_range",
        "/ops/logs/select/logsql/tail",
    )
    for path in log_posts:
        assert _outcome(routes["logs"], path, "POST") == 200, path

    metric_posts = []
    for call in (
        "api/v1/query",
        "api/v1/query_range",
        "api/v1/series",
        "api/v1/labels",
        "api/v1/label/__name__/values",
        "api/v1/export",
        "api/v1/export/csv",
    ):
        metric_posts.append(f"/ops/metrics/{call}")
        metric_posts.append(f"/ops/metrics/prometheus/{call}")
    for path in metric_posts:
        assert _outcome(routes["metrics"], path, "POST") == 200, path

    # Writes, assets, and the entry paths stay refused. The method gate is first, so these are 405.
    refused_methods = (
        "/ops/logs/insert/jsonline",
        "/ops/metrics/api/v1/import",
        "/ops/metrics/prometheus/api/v1/admin/tsdb/delete_series",
        "/ops/metrics/vmui/",
        "/ops/logs/",
    )
    for path in refused_methods:
        route = routes["logs"] if path.startswith("/ops/logs") else routes["metrics"]
        for verb in ("POST", "PUT", "DELETE"):
            assert _outcome(route, path, verb) == 405, (verb, path)

    anywhere = [
        *log_posts,
        *metric_posts,
        *refused_methods,
        "/ops/logs",
        "/ops/logs/select/vmui/",
        "/ops/logs/select/vmui/assets/app.js",
        "/ops/metrics",
        "/ops/metrics/",
        "/ops/metrics/vmui/assets/app.js",
        "/ops/metrics/api/v1/status/tsdb",
        "/ops/metrics/prometheus/api/v1/status/tsdb",
        "/ops/logs/delete/run",
        "/ops/metrics/prometheus/vmui/",
        "/ops/metrics/snapshot/create",
    ]
    for path in anywhere:
        route = routes["logs"] if path.startswith("/ops/logs") else routes["metrics"]
        for verb in ("PUT", "DELETE"):
            assert _outcome(route, path, verb) == 405, (verb, path)

    post_blocked = (
        "/ops/logs",
        "/ops/logs/select/vmui/",
        "/ops/logs/select/vmui/assets/app.js",
        "/ops/metrics",
        "/ops/metrics/vmui/assets/app.js",
        "/ops/metrics/api/v1/status/tsdb",
        "/ops/metrics/prometheus/api/v1/status/active_queries",
        "/ops/metrics/prometheus/api/v1/status/top_queries",
        "/ops/metrics/prometheus/api/v1/status/metric_names_stats",
    )
    for path in post_blocked:
        route = routes["logs"] if path.startswith("/ops/logs") else routes["metrics"]
        assert _outcome(route, path, "POST") == 405, path


def _ports(server: dict) -> set[int]:
    found: set[int] = set()
    for item in server.get("listen") or []:
        text = str(item)
        if text.endswith(":443"):
            found.add(443)
        if text.endswith(":8443"):
            found.add(8443)
    return found


def _positive_paths(route: dict) -> list[str]:
    paths: list[str] = []
    for match in route.get("match") or []:
        if not isinstance(match, dict):
            continue
        raw = match.get("path") or []
        if isinstance(raw, str):
            raw = [raw]
        paths.extend(str(path) for path in raw)
    return paths


def _is_ops_route(route: dict, prefix: str) -> bool:
    for path in _positive_paths(route):
        if path == prefix or path.startswith(prefix + "/") or path.startswith(prefix + "*"):
            return True
    return False


def _is_forward_auth(handler: dict) -> bool:
    if handler.get("handler") == "authentication":
        return True
    if handler.get("handler") != "reverse_proxy":
        return False
    dials = " ".join(str((up or {}).get("dial") or "") for up in handler.get("upstreams") or [])
    rewrite = handler.get("rewrite") or {}
    uri = " ".join(str(rewrite.get(key) or "") for key in ("uri", "path"))
    return "cerid-sso" in dials or "__auth/verify" in uri


def _is_store_proxy(handler: dict, dial_port: str) -> bool:
    if handler.get("handler") != "reverse_proxy" or _is_forward_auth(handler):
        return False
    dials = " ".join(str((up or {}).get("dial") or "") for up in handler.get("upstreams") or [])
    return dial_port in dials


def _not_items(match: dict) -> list[dict]:
    neg = match.get("not")
    if isinstance(neg, dict):
        return [neg]
    if isinstance(neg, list):
        return [item for item in neg if isinstance(item, dict)]
    return []


def _excludes_prefix(route: dict, prefix: str) -> bool:
    for match in route.get("match") or []:
        if not isinstance(match, dict):
            continue
        for item in _not_items(match):
            raw = item.get("path") or []
            if isinstance(raw, str):
                raw = [raw]
            for path in raw:
                base = str(path).rstrip("*")
                if base and (prefix.startswith(base) or base.startswith(prefix)):
                    return True
    return False


def _refuses_non_get(route: dict) -> bool:
    for match in route.get("match") or []:
        if not isinstance(match, dict):
            continue
        for item in _not_items(match):
            methods = [str(method) for method in (item.get("method") or [])]
            if "GET" in methods:
                return True
    return False


def _exempted_post_paths(route: dict) -> list[str]:
    """Paths in a not-set that is POST and a path. That set is the read exemption."""
    found: list[str] = []
    for match in route.get("match") or []:
        if not isinstance(match, dict):
            continue
        for item in _not_items(match):
            methods = [str(method).upper() for method in (item.get("method") or [])]
            if "POST" not in methods:
                continue
            raw = item.get("path") or []
            if isinstance(raw, str):
                raw = [raw]
            found.extend(str(path) for path in raw)
    return found


def _not_paths(route: dict) -> list[str]:
    found: list[str] = []
    for match in route.get("match") or []:
        if not isinstance(match, dict):
            continue
        for item in _not_items(match):
            raw = item.get("path") or []
            if isinstance(raw, str):
                raw = [raw]
            found.extend(str(path) for path in raw)
    return found


def _is_allowlist_refusal(route: dict) -> bool:
    """A 403 whose matcher is the negation of the page allowlist (a vmui star)."""
    if not isinstance(route, dict):
        return False
    forbidden = any(
        isinstance(handler, dict)
        and handler.get("handler") == "static_response"
        and handler.get("status_code") == 403
        for handler in (route.get("handle") or [])
    )
    if not forbidden:
        return False
    return any("vmui" in path and path.endswith("*") for path in _not_paths(route))


def _find_ops_routes(server: dict, prefix: str) -> list[dict]:
    found: list[dict] = []

    def walk(routes: list) -> None:
        for route in routes or []:
            if not isinstance(route, dict):
                continue
            if _is_ops_route(route, prefix):
                found.append(route)
            for handler in route.get("handle") or []:
                if isinstance(handler, dict) and handler.get("handler") == "subroute":
                    walk(handler.get("routes") or [])

    walk(server.get("routes") or [])
    return found


def _route_contains_store_proxy(route: dict, dial_port: str) -> bool:
    """The page route owns the store proxy. A nested denial matcher does not."""
    for handler in route.get("handle") or []:
        if not isinstance(handler, dict):
            continue
        if _is_store_proxy(handler, dial_port):
            return True
        if handler.get("handler") == "subroute":
            for sub in handler.get("routes") or []:
                if isinstance(sub, dict) and _route_contains_store_proxy(sub, dial_port):
                    return True
    return False


def _inner_routes(route: dict, dial_port: str) -> list:
    """The route list that holds the store proxy directly.

    Real adapt output nests handle @m { route { ... } } as a subroute inside a
    subroute, so this descends until a level's own handlers include the proxy.
    """
    for handler in route.get("handle") or []:
        if not isinstance(handler, dict) or handler.get("handler") != "subroute":
            continue
        routes = handler.get("routes") or []
        if any(
            _is_store_proxy(inner, dial_port)
            for sub in routes
            if isinstance(sub, dict)
            for inner in (sub.get("handle") or [])
            if isinstance(inner, dict)
        ):
            return routes
        for sub in routes:
            if isinstance(sub, dict) and _route_contains_store_proxy(sub, dial_port):
                return _inner_routes(sub, dial_port)
    return [route]


def _assert_refusal_order(routes: list, dial_port: str, prefix: str) -> None:
    events: list[dict] = []
    for i, route in enumerate(routes):
        if not isinstance(route, dict):
            continue
        static = any(
            isinstance(handler, dict) and handler.get("handler") == "static_response"
            for handler in (route.get("handle") or [])
        )
        for j, handler in enumerate(route.get("handle") or []):
            if not isinstance(handler, dict):
                continue
            if static and handler.get("handler") == "static_response":
                events.append(
                    {
                        "kind": "refusal",
                        "at": (i, j),
                        "method": _refuses_non_get(route),
                        "paths": " ".join(_positive_paths(route)),
                        "allowlist": _is_allowlist_refusal(route),
                    }
                )
            if _is_store_proxy(handler, dial_port):
                events.append({"kind": "proxy", "at": (i, j)})
    proxies = [event for event in events if event["kind"] == "proxy"]
    if not proxies:
        raise AssertionError(f"{prefix} has no reverse_proxy to :{dial_port}")
    proxy_at = min(event["at"] for event in proxies)
    refusals = [event for event in events if event["kind"] == "refusal"]
    late = [event for event in refusals if event["at"] >= proxy_at]
    if late:
        raise AssertionError(f"{prefix} refusal handler is after reverse_proxy")
    before = [event for event in refusals if event["at"] < proxy_at]
    if not any(event["method"] for event in before):
        raise AssertionError(f"{prefix} non-GET refusal is after reverse_proxy")
    method_at = min(event["at"] for event in before if event["method"])
    if method_at[0] != 0:
        raise AssertionError(f"{prefix} method refusal is not the first handler")
    exempt = set(_exempted_post_paths(routes[method_at[0]]))
    if exempt != set(_read_post_for(prefix)):
        raise AssertionError(f"{prefix} read POST exemption is {sorted(exempt)}")
    required = list(DENIED)
    if prefix == "/ops/metrics":
        required.extend(f"/prometheus{fragment}" for fragment in DENIED)
    covered = " ".join(event["paths"] for event in before)
    missing = [fragment for fragment in required if fragment not in covered]
    if missing:
        raise AssertionError(f"{prefix} explicit refusal missing {missing}")
    if not any(event["allowlist"] for event in before):
        raise AssertionError(f"{prefix} allowlist 403 is missing or after reverse_proxy")


def _contains(routes: list, target: dict) -> bool:
    for route in routes or []:
        if route is target:
            return True
        for handler in route.get("handle") or []:
            if isinstance(handler, dict) and handler.get("handler") == "subroute":
                if _contains(handler.get("routes") or [], target):
                    return True
    return False


def _locate(routes: list, target: dict, trail: list) -> list | None:
    for index, route in enumerate(routes or []):
        if not isinstance(route, dict):
            continue
        if route is target:
            return trail + [(routes, index)]
        for handler in route.get("handle") or []:
            if isinstance(handler, dict) and handler.get("handler") == "subroute":
                found = _locate(handler.get("routes") or [], target, trail + [(routes, index)])
                if found:
                    return found
    return None


def _assert_forward_auth(server: dict, target: dict, prefix: str) -> None:
    path = _locate(server.get("routes") or [], target, [])
    if not path:
        raise AssertionError(f"forward_auth does not apply to {prefix}")
    routes, index = path[-1]
    for earlier in routes[:index]:
        if not isinstance(earlier, dict) or earlier.get("terminal"):
            continue
        authed = any(
            isinstance(handler, dict) and _is_forward_auth(handler) for handler in (earlier.get("handle") or [])
        )
        if authed and not _excludes_prefix(earlier, prefix):
            return
    for owners, owner_index in path[:-1]:
        route = owners[owner_index]
        if _excludes_prefix(route, prefix):
            continue
        saw_auth = False
        for handler in route.get("handle") or []:
            if not isinstance(handler, dict):
                continue
            if _is_forward_auth(handler):
                saw_auth = True
            if handler.get("handler") == "subroute" and _contains(handler.get("routes") or [], target) and saw_auth:
                return
    raise AssertionError(f"forward_auth does not apply to {prefix}")


def assert_ops_routes_ordered(adapted: dict) -> None:
    """The method refusal is first, and the allowlist 403 precedes reverse_proxy.

    The method matcher exempts POST on the read query paths. forward_auth
    applies. Checked on :443 and :8443 for /ops/logs and /ops/metrics.
    """
    servers = ((adapted.get("apps") or {}).get("http") or {}).get("servers") or {}
    seen: set[int] = set()
    for server in servers.values():
        if not isinstance(server, dict):
            continue
        ports = _ports(server) & {443, 8443}
        if not ports:
            continue
        seen |= ports
        for label, prefix, dial in (
            ("/ops/logs", "/ops/logs", "9428"),
            ("/ops/metrics", "/ops/metrics", "8428"),
        ):
            found = [
                route
                for route in _find_ops_routes(server, prefix)
                if _route_contains_store_proxy(route, dial)
            ]
            if not found:
                raise AssertionError(f"listener {sorted(ports)} has no {label} route")
            for route in found:
                _assert_refusal_order(_inner_routes(route, dial), dial, label)
                _assert_forward_auth(server, route, prefix)
    if seen != {443, 8443}:
        raise AssertionError(f"expected listeners 443 and 8443, found {sorted(seen)}")


def _ops_route(prefix: str, dial: str, *, proxy_first: bool) -> dict:
    method = {
        "match": [
            {
                "not": [
                    {"method": ["GET"]},
                    {"method": ["POST"], "path": list(_read_post_for(prefix))},
                ]
            }
        ],
        "handle": [{"handler": "static_response", "status_code": 405}],
    }
    paths = [f"{prefix}{fragment}" for fragment in DENIED]
    paths += [f"{prefix}{fragment}*" for fragment in DENIED]
    if prefix == "/ops/metrics":
        paths += [f"{prefix}/prometheus{fragment}*" for fragment in DENIED]
    denied = {
        "match": [{"path": paths}],
        "handle": [{"handler": "static_response", "status_code": 403}],
    }
    if prefix == "/ops/logs":
        allow = [f"{prefix}/select/vmui/*", f"{prefix}/select/logsql/*"]
    else:
        allow = [f"{prefix}/vmui/*", f"{prefix}/api/v1/query*", f"{prefix}/prometheus/api/v1/query*"]
    catchall = {
        "match": [{"not": [{"path": [prefix, f"{prefix}/", *allow]}]}],
        "handle": [{"handler": "static_response", "status_code": 403, "body": "Forbidden"}],
    }
    proxy = {
        "handle": [
            {
                "handler": "reverse_proxy",
                "upstreams": [{"dial": f"host.docker.internal:{dial}"}],
            }
        ]
    }
    routes = [proxy, method, denied, catchall] if proxy_first else [method, denied, catchall, proxy]
    return {
        "match": [{"path": [prefix, f"{prefix}/*"]}],
        "terminal": True,
        "handle": [{"handler": "subroute", "routes": routes}],
    }


def _adapted_sample(*, proxy_first: bool) -> dict:
    auth = {
        "match": [{"not": [{"path": ["/__auth/*"]}]}],
        "handle": [
            {
                "handler": "reverse_proxy",
                "upstreams": [{"dial": "cerid-sso:8080"}],
                "rewrite": {"uri": "/__auth/verify"},
            }
        ],
    }
    routes = [
        auth,
        _ops_route("/ops/logs", "9428", proxy_first=proxy_first),
        _ops_route("/ops/metrics", "8428", proxy_first=proxy_first),
    ]
    site = {
        "terminal": True,
        "handle": [{"handler": "subroute", "routes": routes}],
    }

    def server(listen: str) -> dict:
        return {"listen": [listen], "routes": [json.loads(json.dumps(site))]}

    return {"apps": {"http": {"servers": {"srv0": server(":443"), "srv1": server(":8443")}}}}


def _nested_like_adapt(sample: dict) -> dict:
    """caddy adapt renders handle @m { route { ... } } as a subroute in a subroute."""
    for server in sample["apps"]["http"]["servers"].values():
        for route in server["routes"][0]["handle"][0]["routes"]:
            if _is_ops_route(route, "/ops/logs") or _is_ops_route(route, "/ops/metrics"):
                inner = route["handle"][0]
                route["handle"] = [{"handler": "subroute", "routes": [{"handle": [inner]}]}]
    return sample


def test_adapt_order_accepts_refusals_before_proxy():
    assert_ops_routes_ordered(_adapted_sample(proxy_first=False))


def test_adapt_order_reads_the_route_block_nesting():
    assert_ops_routes_ordered(_nested_like_adapt(_adapted_sample(proxy_first=False)))
    with pytest.raises(AssertionError):
        assert_ops_routes_ordered(_nested_like_adapt(_adapted_sample(proxy_first=True)))


def test_adapt_order_rejects_missing_catchall_403():
    """Explicit denies are not a substitute for the allowlist 403."""
    sample = _adapted_sample(proxy_first=False)
    for server in sample["apps"]["http"]["servers"].values():
        inner = server["routes"][0]["handle"][0]["routes"]
        for route in inner:
            if not (_is_ops_route(route, "/ops/logs") or _is_ops_route(route, "/ops/metrics")):
                continue
            sub = route["handle"][0]
            sub["routes"] = [item for item in sub["routes"] if not _is_allowlist_refusal(item)]
    with pytest.raises(AssertionError, match="allowlist 403"):
        assert_ops_routes_ordered(sample)


def test_adapt_order_rejects_proxy_before_refusal():
    with pytest.raises(AssertionError, match="after reverse_proxy"):
        assert_ops_routes_ordered(_adapted_sample(proxy_first=True))


def _load_caddy_adapt() -> dict:
    binary = os.environ.get("CADDY_BIN") or shutil.which("caddy")
    if binary:
        proc = subprocess.run(
            [binary, "adapt", "--adapter", "caddyfile", "--config", str(CADDY)],
            check=False,
            capture_output=True,
            text=True,
        )
        if proc.returncode != 0:
            raise AssertionError(proc.stderr[-2000:])
        return json.loads(proc.stdout)
    digest = hashlib.sha256(CADDY.read_bytes()).hexdigest()
    if FIXTURE.is_file() and FIXTURE_SHA.is_file():
        recorded = FIXTURE_SHA.read_text(encoding="utf-8").strip().split()[0]
        if recorded == digest:
            return json.loads(FIXTURE.read_text(encoding="utf-8"))
    pytest.skip(f"no caddy binary and no matching adapt fixture; regenerate with {REGEN}")


def test_ops_routes_match_adapted_handler_order():
    assert_ops_routes_ordered(_load_caddy_adapt())

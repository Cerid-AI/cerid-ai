import hashlib
import hmac
import http.client
import importlib
import json
import os
import re
import secrets
import sys
import threading
import time
import urllib.parse
from datetime import datetime, timezone
from http.server import ThreadingHTTPServer

import pytest

# Import sso.py with SSO ENABLED so _authorize's enabled-path is exercised.
os.environ["CERID_PORTAL_PASSWORD"] = "test-pw"  # pragma: allowlist secret
os.environ["CERID_API_KEY"] = "test-api-key"  # pragma: allowlist secret
sys.path.insert(0, os.path.dirname(__file__))
sso = importlib.import_module("sso")


def A(**kw):
    base = dict(enabled=True, api_key_env="test-api-key",  # pragma: allowlist secret
               x_api_key="", ts_user="", cookie_token=None)
    base.update(kw)
    return sso._authorize(**base)


def test_disabled_allows_everything():
    assert A(enabled=False) is True

def test_blocks_when_no_credentials():
    assert A() is False

def test_valid_api_key_bypass():
    assert A(x_api_key="test-api-key") is True  # pragma: allowlist secret

def test_wrong_api_key_blocked():
    assert A(x_api_key="nope") is False  # pragma: allowlist secret

def test_tailscale_identity_bypass():
    assert A(ts_user="someone@example") is True

def test_empty_tailscale_identity_blocked():
    assert A(ts_user="") is False


# ── Port 3000: the web container's proxy asks /__auth/check ─────────────────
# Driven over a real socket: what matters is the status line and the cookie
# attributes a browser would see.

PASSWORD = "test-pw"  # pragma: allowlist secret
LOCAL_EDGE = {"X-Cerid-Edge": "local"}


@pytest.fixture(scope="module")
def server():
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), sso.Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield httpd.server_address
    httpd.shutdown()


def call(server, method, path, headers=None, body=None):
    conn = http.client.HTTPConnection(*server, timeout=5)
    conn.request(method, path, body=body, headers=headers or {})
    resp = conn.getresponse()
    resp.text = resp.read().decode()
    conn.close()
    return resp


def login(server, headers=None):
    resp = call(
        server, "POST", "/__auth/login",
        headers={"Content-Type": "application/x-www-form-urlencoded", **(headers or {})},
        body=f"password={PASSWORD}&next=/",
    )
    assert resp.status == 303
    return resp.getheader("Set-Cookie")


def pair(set_cookie):
    return set_cookie.split(";", 1)[0]


def attributes(set_cookie):
    return [a.strip().lower() for a in set_cookie.split(";")[1:]]


def test_check_answers_401_not_a_redirect(server):
    resp = call(server, "GET", "/__auth/check")
    assert resp.status == 401
    assert resp.getheader("Location") is None


def test_check_accepts_the_api_key(server):
    resp = call(server, "GET", "/__auth/check", {"X-API-Key": "test-api-key"})  # pragma: allowlist secret
    assert resp.status == 200


def test_check_refuses_a_wrong_api_key(server):
    assert call(server, "GET", "/__auth/check", {"X-API-Key": "nope"}).status == 401  # pragma: allowlist secret


def test_check_ignores_a_tailscale_identity(server):
    resp = call(server, "GET", "/__auth/check", {"Tailscale-User-Login": "someone@example"})
    assert resp.status == 401


def test_check_says_sign_in_is_enforced(server):
    resp = call(server, "GET", "/__auth/check", {"X-API-Key": "test-api-key"})  # pragma: allowlist secret
    assert resp.getheader("X-Cerid-Port-Access") == "signed-in"





def test_gateway_login_keeps_the_secure_cookie(server):
    cookie = login(server)
    assert pair(cookie).startswith("cerid_portal=")
    assert "secure" in attributes(cookie)
    assert "httponly" in attributes(cookie)


def test_plain_http_login_sets_a_cookie_the_browser_will_keep(server):
    cookie = login(server, LOCAL_EDGE)
    assert pair(cookie).startswith("cerid_portal_local=")
    assert "secure" not in attributes(cookie)
    assert "httponly" in attributes(cookie)
    assert "samesite=lax" in attributes(cookie)


def test_check_accepts_either_cookie(server):
    for cookie in (login(server), login(server, LOCAL_EDGE)):
        assert call(server, "GET", "/__auth/check", {"Cookie": pair(cookie)}).status == 200


@pytest.mark.parametrize("path", ["/__auth/verify", "/__auth/verify-tailnet"])
def test_the_gateway_does_not_accept_the_plain_http_cookie(server, path):
    local = pair(login(server, LOCAL_EDGE))
    assert call(server, "GET", path, {"Cookie": local}).status == 302


@pytest.mark.parametrize("path", ["/__auth/verify", "/__auth/verify-tailnet", "/__auth/check"])
def test_a_plain_http_token_is_not_valid_under_the_gateway_cookie_name(server, path):
    token = pair(login(server, LOCAL_EDGE)).split("=", 1)[1]
    resp = call(server, "GET", path, {"Cookie": f"cerid_portal={token}"})
    assert resp.status in (302, 401)


def test_a_gateway_token_is_not_valid_under_the_plain_http_cookie_name(server):
    token = pair(login(server)).split("=", 1)[1]
    resp = call(server, "GET", "/__auth/check", {"Cookie": f"cerid_portal_local={token}"})
    assert resp.status == 401


def test_wrong_password_sets_no_cookie(server):
    resp = call(
        server, "POST", "/__auth/login",
        headers={"Content-Type": "application/x-www-form-urlencoded", **LOCAL_EDGE},
        body="password=wrong&next=/",
    )
    assert resp.status == 200
    assert resp.getheader("Set-Cookie") is None


def test_logout_clears_both_cookies(server):
    resp = call(server, "GET", "/__auth/logout", LOCAL_EDGE)
    cleared = resp.headers.get_all("Set-Cookie")
    assert sorted(pair(c) for c in cleared) == ["cerid_portal=", "cerid_portal_local="]
    by_name = {pair(c): attributes(c) for c in cleared}
    assert "secure" in by_name["cerid_portal="]
    assert "secure" not in by_name["cerid_portal_local="]


def test_the_sign_in_page_names_no_product_by_default(server):
    page = call(server, "GET", "/__auth/login").text
    assert "<title>Cerid — Sign in</title>" in page
    assert "<h1>Cerid</h1>" in page
    assert "suite" not in page.lower()


def test_the_sign_in_page_takes_its_name_from_the_environment(server, monkeypatch):
    monkeypatch.setattr(sso, "TITLE", "Example Name")
    page = call(server, "GET", "/__auth/login").text
    assert "<title>Example Name — Sign in</title>" in page
    assert "<h1>Example Name</h1>" in page


def test_a_configured_name_cannot_inject_markup(server, monkeypatch):
    monkeypatch.setattr(sso, "TITLE", "<script>alert(1)</script>")
    page = call(server, "GET", "/__auth/login").text
    assert "<script>alert(1)</script>" not in page
    assert "&lt;script&gt;" in page


# ── Wrong-password limiting ──────────────────────────────────────────────────


@pytest.fixture
def few_attempts(monkeypatch):
    monkeypatch.setattr(sso, "_FAIL_LIMIT", 3)
    monkeypatch.setattr(sso, "_FAIL_DELAY_S", 0)
    sso._clear_failures()
    yield
    sso._clear_failures()


def wrong(server):
    return call(
        server, "POST", "/__auth/login",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        body="password=nope&next=/",
    )


def test_wrong_passwords_lock_the_form(server, few_attempts):
    assert [wrong(server).status for _ in range(3)] == [200, 200, 200]
    locked = wrong(server)
    assert locked.status == 429
    assert int(locked.getheader("Retry-After")) > 0


def test_the_right_password_is_refused_while_locked(server, few_attempts):
    for _ in range(3):
        wrong(server)
    resp = call(
        server, "POST", "/__auth/login",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        body=f"password={PASSWORD}&next=/",
    )
    assert resp.status == 429


def test_a_success_clears_the_count(server, few_attempts):
    wrong(server)
    wrong(server)
    login(server)
    assert [wrong(server).status for _ in range(3)] == [200, 200, 200]


def test_old_failures_age_out(few_attempts, monkeypatch):
    for t in (0.0, 1.0, 2.0):
        sso._record_failure(t)
    assert sso._locked_for(3.0) > 0
    assert sso._locked_for(float(sso._FAIL_WINDOW_S) + 0.5) == 0


# ── No password: the plain-HTTP port still requires a session ───────────────
# The gateway's verify path stays open. /__auth/check does not.

API_URIS = ("/api/mcp/memories", "/api/mcp/settings")
_EMPTY_PASSWORD_KEY = hashlib.sha256(b"cerid-portal-kdf:" + b"").digest()


@pytest.fixture
def open_mode(monkeypatch):
    """The process as it starts when no password and no secret are set."""
    monkeypatch.setattr(sso, "ENABLED", False)
    monkeypatch.setattr(sso, "PASSWORD", "")
    monkeypatch.setattr(sso, "_SIGNING_KEY", sso._load_signing_key("", ""))


def browser(host, site="same-origin", origin=None):
    headers = {"Host": host, "Sec-Fetch-Site": site}
    if origin is not None:
        headers["Origin"] = origin
    return headers


def issue(server, path="/__auth/login?next=/", headers=None):
    return call(server, "GET", path, headers or browser("localhost:3000", origin="http://localhost:3000"))


def forged_local_token(key: bytes) -> str:
    exp = int(time.time()) + 3600
    sig = hmac.new(key, f"local:{exp}".encode(), hashlib.sha256).hexdigest()
    return f"{exp}.{sig}"


def test_open_mode_signing_key_is_not_derived_from_an_empty_password():
    first = sso._load_signing_key("", "")
    second = sso._load_signing_key("", "")
    assert first != _EMPTY_PASSWORD_KEY
    assert second != _EMPTY_PASSWORD_KEY
    assert first != second


def test_an_explicit_secret_is_the_signing_key_with_or_without_a_password():
    secret = secrets.token_urlsafe(32)
    password = secrets.token_urlsafe(16)
    assert sso._load_signing_key("", secret) == secret.encode()
    assert sso._load_signing_key(password, secret) == secret.encode()


def test_a_password_still_derives_the_key_when_no_secret_is_set():
    password = secrets.token_urlsafe(16)
    expected = hashlib.sha256(b"cerid-portal-kdf:" + password.encode()).digest()
    assert sso._load_signing_key(password, "") == expected


@pytest.mark.parametrize("uri", API_URIS)
def test_check_without_a_credential_is_401_when_a_password_is_set(server, uri):
    resp = call(server, "GET", "/__auth/check", {"X-Original-URI": uri})
    assert resp.status == 401
    assert resp.getheader("X-Cerid-Port-Access") == "signed-in"


@pytest.mark.parametrize("uri", API_URIS)
def test_check_accepts_a_gateway_session_when_a_password_is_set(server, uri):
    resp = call(server, "GET", "/__auth/check", {
        "X-Original-URI": uri,
        "Cookie": pair(login(server)),
    })
    assert resp.status == 200
    assert resp.getheader("X-Cerid-Port-Access") == "signed-in"


def test_password_mode_does_not_hand_out_a_session_on_get(server):
    resp = issue(server)
    assert resp.status == 200
    assert resp.getheader("Set-Cookie") is None
    assert call(server, "GET", "/__auth/session", browser("localhost")).status == 404


@pytest.mark.parametrize("uri", API_URIS)
def test_check_without_a_credential_is_401_when_no_password_is_set(server, open_mode, uri):
    resp = call(server, "GET", "/__auth/check", {"X-Original-URI": uri})
    assert resp.status == 401
    assert resp.getheader("X-Cerid-Port-Access") == "local-session"


@pytest.mark.parametrize("uri", API_URIS)
def test_check_accepts_a_session_issued_in_open_mode(server, open_mode, uri):
    issued = issue(server)
    assert issued.status == 302
    assert issued.getheader("Location") == "/"
    cookie = issued.getheader("Set-Cookie")
    assert pair(cookie).startswith("cerid_portal_local=")
    attrs = attributes(cookie)
    assert "httponly" in attrs
    assert "path=/" in attrs
    assert "samesite=lax" in attrs
    assert "secure" not in attrs
    resp = call(server, "GET", "/__auth/check", {
        "X-Original-URI": uri,
        "Cookie": pair(cookie),
    })
    assert resp.status == 200
    assert resp.getheader("X-Cerid-Port-Access") == "local-session"


def test_the_session_endpoint_issues_the_same_cookie_without_a_redirect(server, open_mode):
    issued = issue(server, "/__auth/session", browser("127.0.0.1:3000", site="none"))
    assert issued.status == 204
    assert issued.getheader("Location") is None
    cookie = pair(issued.getheader("Set-Cookie"))
    assert cookie.startswith("cerid_portal_local=")
    resp = call(server, "GET", "/__auth/check", {
        "X-Original-URI": "/api/mcp/memories",
        "Cookie": cookie,
    })
    assert resp.status == 200


def test_open_mode_check_accepts_the_api_key(server, open_mode):
    resp = call(server, "GET", "/__auth/check", {
        "X-API-Key": sso.API_KEY,
        "X-Original-URI": "/api/mcp/settings",
    })
    assert resp.status == 200
    assert resp.getheader("X-Cerid-Port-Access") == "local-session"


def test_open_mode_rejects_a_token_signed_with_the_empty_password_key(server, open_mode):
    token = forged_local_token(_EMPTY_PASSWORD_KEY)
    resp = call(server, "GET", "/__auth/check", {
        "Cookie": f"cerid_portal_local={token}",
        "X-Original-URI": "/api/mcp/memories",
    })
    assert resp.status == 401


def test_open_mode_ignores_a_gateway_cookie(server, open_mode):
    token = sso._make_token()
    resp = call(server, "GET", "/__auth/check", {
        "Cookie": f"cerid_portal={token}",
        "X-Original-URI": "/api/mcp/settings",
    })
    assert resp.status == 401


def test_gateway_verify_stays_open_when_no_password_is_set(server, open_mode):
    assert call(server, "GET", "/__auth/verify").status == 200


@pytest.mark.parametrize(
    "host",
    ["localhost", "localhost:3000", "127.0.0.1", "127.0.0.1:3000", "[::1]", "[::1]:3000"],
)
def test_open_mode_issues_a_session_for_a_loopback_navigation(server, open_mode, host):
    resp = issue(server, headers=browser(host, site="none"))
    assert resp.status == 302
    assert pair(resp.getheader("Set-Cookie")).startswith("cerid_portal_local=")


def test_open_mode_issues_for_a_same_origin_navigation_without_an_origin_header(server, open_mode):
    """The GUI's redirect to /__auth/login is a GET navigation: same-origin, and
    browsers often send no Origin on one."""
    resp = issue(server, headers=browser("localhost:3000", site="same-origin"))
    assert resp.status == 302
    assert pair(resp.getheader("Set-Cookie")).startswith("cerid_portal_local=")


def test_open_mode_does_not_issue_a_session_without_fetch_metadata(server, open_mode):
    resp = call(server, "GET", "/__auth/login", {"Host": "localhost"})
    assert resp.status == 403
    assert resp.getheader("Set-Cookie") is None


def test_open_mode_refuses_a_cross_site_request(server, open_mode):
    resp = issue(server, headers=browser(
        "localhost:3000", site="cross-site", origin="http://evil.example",
    ))
    assert resp.status == 403
    assert resp.getheader("Set-Cookie") is None
    assert "this browser" in resp.text


def test_open_mode_refuses_a_mismatched_origin(server, open_mode):
    resp = issue(server, headers=browser(
        "localhost:3000", site="same-origin", origin="http://evil.example",
    ))
    assert resp.status == 403
    assert resp.getheader("Set-Cookie") is None


def test_open_mode_refuses_a_non_loopback_host(server, open_mode):
    resp = issue(server, headers=browser(
        "192.0.2.10:3000", site="same-origin", origin="http://192.0.2.10:3000",
    ))
    assert resp.status == 403
    assert resp.getheader("Set-Cookie") is None
    assert "CERID_PORTAL_PASSWORD" in resp.text


def test_open_mode_rejects_an_expired_local_token(server, open_mode):
    exp = int(time.time()) - 30
    sig = hmac.new(sso._SIGNING_KEY, f"local:{exp}".encode(), hashlib.sha256).hexdigest()
    resp = call(server, "GET", "/__auth/check", {"Cookie": f"cerid_portal_local={exp}.{sig}"})
    assert resp.status == 401
    assert resp.getheader("Set-Cookie") is None


def test_open_mode_rejects_a_local_token_signed_for_another_scope(server, open_mode):
    token = sso._make_token("other:")
    resp = call(server, "GET", "/__auth/check", {"Cookie": f"cerid_portal_local={token}"})
    assert resp.status == 401


def test_open_mode_rejects_a_tampered_local_token(server, open_mode):
    token = sso._make_token(sso._LOCAL_SCOPE)
    exp, sig = token.split(".", 1)
    flipped = ("0" if sig[0] != "0" else "1") + sig[1:]
    resp = call(server, "GET", "/__auth/check", {"Cookie": f"cerid_portal_local={exp}.{flipped}"})
    assert resp.status == 401


def test_password_mode_rejects_an_expired_gateway_token(server):
    exp = int(time.time()) - 30
    sig = hmac.new(sso._SIGNING_KEY, f"{exp}".encode(), hashlib.sha256).hexdigest()
    resp = call(server, "GET", "/__auth/check", {"Cookie": f"cerid_portal={exp}.{sig}"})
    assert resp.status == 401


def test_password_mode_rejects_a_token_signed_with_the_empty_password_key(server):
    token = forged_local_token(_EMPTY_PASSWORD_KEY)
    resp = call(server, "GET", "/__auth/check", {"Cookie": f"cerid_portal_local={token}"})
    assert resp.status == 401
    gateway = call(server, "GET", "/__auth/verify", {"Cookie": f"cerid_portal={token}"})
    assert gateway.status == 302


@pytest.mark.parametrize("path", ["/__auth/login", "/__auth/session"])
def test_open_mode_refuses_an_opaque_origin(server, open_mode, path):
    resp = call(server, "GET", path, browser("localhost:3000", site="none", origin="null"))
    assert resp.status == 403
    assert resp.getheader("Set-Cookie") is None


@pytest.mark.parametrize("path", ["/__auth/login", "/__auth/session"])
def test_open_mode_refuses_same_site(server, open_mode, path):
    """same-site is a different origin (or scheme) on the same site. A browser
    sends it for that case; it is not a same-origin navigation."""
    resp = call(server, "GET", path, browser(
        "localhost:3000", site="same-site", origin="http://127.0.0.1:3000",
    ))
    assert resp.status == 403
    assert resp.getheader("Set-Cookie") is None


def test_open_mode_refuses_fetch_metadata_none_with_a_foreign_origin(server, open_mode):
    resp = issue(server, headers=browser(
        "localhost:3000", site="none", origin="http://evil.example",
    ))
    assert resp.status == 403
    assert resp.getheader("Set-Cookie") is None


@pytest.mark.parametrize("host", [
    "localhost.evil",
    "localhost.evil:3000",
    "evil.localhost",
    "127.0.0.1.nip.io",
    "127.0.0.2:3000",
    "0.0.0.0",
    "[::]",
    "localhost.",
])
def test_open_mode_refuses_a_host_that_only_looks_like_loopback(server, open_mode, host):
    origin_host = host if host.startswith("[") else host
    resp = issue(server, headers=browser(
        host, site="same-origin", origin=f"http://{origin_host}",
    ))
    assert resp.status == 403
    assert resp.getheader("Set-Cookie") is None


def test_open_mode_does_not_issue_a_session_on_a_posted_login(server, open_mode):
    resp = call(
        server, "POST", "/__auth/login",
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            **browser("localhost:3000", origin="http://localhost:3000"),
        },
        body="next=/",
    )
    assert resp.status == 302
    assert resp.getheader("Set-Cookie") is None
    assert resp.getheader("Location") == "/"


# ── Failed sign-ins, lockouts, and the health check ─────────────────────
# One JSON line per failure and per 429. Sentinels are generated at runtime
# so a line can be checked without a literal credential in the test.

_SIGNIN_KEYS = {"time", "level", "msg", "service", "event", "client"}
_TIME = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$")


def _capture(capsys):
    captured = capsys.readouterr()
    return captured.out, captured.err


def _records(out):
    lines = [ln for ln in out.splitlines() if ln.strip()]
    return lines, [json.loads(ln) for ln in lines]


def _assert_time(value):
    assert _TIME.fullmatch(value)
    parsed = datetime.strptime(value, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc)
    assert abs((datetime.now(timezone.utc) - parsed).total_seconds()) < 60


def _login_post(server, fields, headers=None):
    merged = {"Content-Type": "application/x-www-form-urlencoded"}
    if headers:
        merged.update(headers)
    return call(server, "POST", "/__auth/login", merged, urllib.parse.urlencode(fields))


def test_each_failed_sign_in_writes_one_json_record(server, few_attempts, capsys):
    for _ in range(2):
        assert wrong(server).status == 200
        out, err = _capture(capsys)
        lines, records = _records(out)
        assert err.strip() == ""
        assert len(lines) == 1
        rec = records[0]
        assert set(rec) == _SIGNIN_KEYS
        assert rec["level"] == "warn"
        assert rec["msg"] == "sign-in failed"
        assert rec["service"] == "cerid-sso"
        assert rec["event"] == "signin.failed"
        assert rec["client"] == "127.0.0.1"
        _assert_time(rec["time"])
        assert all(v not in ("", None) for v in rec.values())


def test_each_lockout_writes_one_json_record(server, few_attempts, capsys):
    assert [wrong(server).status for _ in range(3)] == [200, 200, 200]
    _capture(capsys)
    locked = wrong(server)
    assert locked.status == 429
    out, err = _capture(capsys)
    lines, records = _records(out)
    assert err.strip() == ""
    assert len(lines) == 1
    rec = records[0]
    assert set(rec) == _SIGNIN_KEYS | {"retry_after"}
    assert rec["level"] == "warn"
    assert rec["msg"] == "sign-in locked"
    assert rec["service"] == "cerid-sso"
    assert rec["event"] == "signin.locked"
    assert rec["client"] == "127.0.0.1"
    assert rec["retry_after"] == int(locked.getheader("Retry-After"))
    assert isinstance(rec["retry_after"], int) and rec["retry_after"] > 0
    _assert_time(rec["time"])


def test_sign_in_records_leave_out_the_password_cookie_and_token(server, few_attempts, capsys):
    sentinel_pw = secrets.token_urlsafe(16)
    sentinel_cookie = secrets.token_urlsafe(16)
    sentinel_bearer = secrets.token_urlsafe(24)
    safe_id = secrets.token_hex(8)
    resp = _login_post(
        server,
        {"password": sentinel_pw, "username": "ada", "next": "/"},
        {
            "X-Request-ID": safe_id,
            "Cookie": "cerid_portal=" + sentinel_cookie,
            "Authorization": "Bearer " + sentinel_bearer,
        },
    )
    assert resp.status == 200
    out, err = _capture(capsys)
    blob = out + err
    assert sentinel_pw not in blob
    assert sentinel_cookie not in blob
    assert sentinel_bearer not in blob
    _, records = _records(out)
    assert len(records) == 1
    assert records[0]["username"] == "ada"
    assert records[0]["request_id"] == safe_id
    assert set(records[0]) <= _SIGNIN_KEYS | {"username", "request_id"}

    leaked = _login_post(
        server,
        {"password": sentinel_pw, "username": sentinel_pw, "next": "/"},
        {
            "X-Request-ID": sentinel_cookie,
            "Cookie": "cerid_portal=" + sentinel_cookie,
            "Authorization": "Bearer " + sentinel_bearer,
        },
    )
    assert leaked.status == 200
    out, err = _capture(capsys)
    blob = out + err
    assert sentinel_pw not in blob
    assert sentinel_cookie not in blob
    assert sentinel_bearer not in blob
    _, records = _records(out)
    assert len(records) == 1
    assert "username" not in records[0]
    assert "request_id" not in records[0]


def test_username_and_request_id_follow_the_record_rules(server, few_attempts, monkeypatch, capsys):
    monkeypatch.setattr(sso, "_FAIL_LIMIT", 8)
    safe_id = "-".join((
        secrets.token_hex(4),
        secrets.token_hex(2),
        secrets.token_hex(2),
        secrets.token_hex(2),
        secrets.token_hex(6),
    ))
    wide = "a" * 64
    too_wide = "b" * 65
    phone = "555-010-0199"
    email = "ada@example.com"
    cases = (
        ("ada", safe_id, "ada", safe_id),
        (email, too_wide, None, None),
        (phone, "req 1", None, None),
        ("   ", "abc=defghijk", None, None),
        ("user_1", "not.a.uuid", "user_1", None),
        ("ada", wide, "ada", wide),
        ("ada", "req/123456", "ada", None),
    )
    hidden = (email, phone, too_wide)
    for posted_name, request_id, want_name, want_id in cases:
        sentinel_pw = secrets.token_urlsafe(16)
        resp = _login_post(
            server,
            {"password": sentinel_pw, "username": posted_name, "next": "/"},
            {"X-Request-ID": request_id},
        )
        assert resp.status == 200
        out, err = _capture(capsys)
        blob = out + err
        assert sentinel_pw not in blob
        for held in hidden:
            assert held not in blob
        _, records = _records(out)
        assert len(records) == 1
        rec = records[0]
        if want_name is None:
            assert "username" not in rec
        else:
            assert rec["username"] == want_name
        if want_id is None:
            assert "request_id" not in rec
        else:
            assert rec["request_id"] == want_id


def test_a_successful_sign_in_writes_no_record(server, few_attempts, capsys):
    login(server)
    out, err = _capture(capsys)
    assert out.strip() == ""
    assert err.strip() == ""


def test_healthz_returns_200_without_a_credential(server):
    resp = call(server, "GET", "/healthz")
    assert resp.status == 200
    assert resp.getheader("Set-Cookie") is None
    assert resp.getheader("Location") is None
    body = json.loads(resp.text)
    assert body["service"] == "cerid-sso"
    assert body["status"] == "ok"

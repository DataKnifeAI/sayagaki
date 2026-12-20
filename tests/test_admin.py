import json
import threading
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path

from sayagaki.config import Settings
from sayagaki.server import AuthConfig, _handler
from sso_jwt import JWT_HMAC, hs256_jwt


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        api_key="",
        base_url="http://example.invalid/v1",
        scout_a="scout-a",
        scout_b="scout-b",
        adjudicator="judge",
        effort="low",
        timeout_s=5,
        max_diff_chars=4000,
        max_rounds=2,
        repo=tmp_path,
        state_dir=tmp_path,
    )


def _auth(tmp_path: Path) -> AuthConfig:
    return AuthConfig(
        "root-token", "admin", "admin-secret", tmp_path, True, "sayagaki-admin", JWT_HMAC
    )


def _start(tmp_path: Path) -> tuple[ThreadingHTTPServer, HTTPConnection]:
    handler = _handler(_settings(tmp_path), tmp_path, _auth(tmp_path))
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address
    return server, HTTPConnection(host, port, timeout=5)


def _read(
    conn: HTTPConnection,
    method: str,
    path: str,
    *,
    headers: dict | None = None,
    body: dict | None = None,
) -> tuple[int, str, str]:
    payload = json.dumps(body).encode("utf-8") if body is not None else None
    hdrs = dict(headers or {})
    if body is not None:
        hdrs["Content-Type"] = "application/json"
    conn.request(method, path, body=payload, headers=hdrs)
    response = conn.getresponse()
    raw = response.read().decode("utf-8")
    return response.status, response.getheader("Content-Type") or "", raw


def test_admin_page_is_public_html(tmp_path: Path) -> None:
    server, conn = _start(tmp_path)
    try:
        for path in ("/", "/admin"):
            status, content_type, body = _read(conn, "GET", path)
            assert status == 200
            assert "text/html" in content_type
            assert "Sign in" in body
            assert "Sign in with Authentik" in body
            assert "id=\"tokens\"" in body
            assert "/v1/tokens" in body
            assert "family=Sora" in body
            assert "family=Source+Sans+3" in body
            assert 'class="hero"' in body
            assert 'class="trail"' in body
            assert 'role="tablist"' in body
            assert "--ember" in body
            assert "login-sso" in body
    finally:
        conn.close()
        server.shutdown()
        server.server_close()


def test_status_includes_models_and_auth_methods(tmp_path: Path) -> None:
    server, conn = _start(tmp_path)
    try:
        status, content_type, raw = _read(conn, "GET", "/v1/status")
        assert status == 200
        assert "json" in content_type
        payload = json.loads(raw)
        assert payload["models"]["scout_a"] == "scout-a"
        assert payload["models"]["adjudicator"] == "judge"
        assert "basic" in payload["methods"]
        assert "authentik" in payload["methods"]
    finally:
        conn.close()
        server.shutdown()
        server.server_close()


def test_admin_html_hides_login_when_session_token_exists(tmp_path: Path) -> None:
    server, conn = _start(tmp_path)
    try:
        status, _, body = _read(conn, "GET", "/admin")
        assert status == 200
        assert 'localStorage.getItem("sayagaki.token")' in body
        assert 'document.documentElement.classList.add("authed")' in body
        assert "html.authed .login-overlay" in body
        assert "res.status === 401" in body
        assert "res.status === 403" not in body
        assert "function dropSession" in body
        assert 'classList.remove("authed")' in body
    finally:
        conn.close()
        server.shutdown()
        server.server_close()


def test_admin_html_uses_washi_slip_hero(tmp_path: Path) -> None:
    server, conn = _start(tmp_path)
    try:
        status, _, body = _read(conn, "GET", "/admin")
        assert status == 200
        assert 'class="hero__art"' in body
        assert 'id="washi"' in body
        assert 'id="fiber"' in body
        assert "#9a2f1c" in body
        assert "trail__user" in body
        assert 'aria-label="Log out"' in body
        assert 'aria-label="Sign in with Authentik"' in body
        assert "hero__sub" not in body
        assert "Review console" not in body
        assert "class=\"wave\"" not in body
    finally:
        conn.close()
        server.shutdown()
        server.server_close()


def test_sso_html_callback_stores_session(tmp_path: Path) -> None:
    server, conn = _start(tmp_path)
    try:
        status, content_type, body = _read(
            conn,
            "GET",
            "/v1/auth/sso",
            headers={
                "Accept": "text/html",
                "X-authentik-username": "lee",
                "X-authentik-groups": "sayagaki-admin",
                "X-authentik-jwt": hs256_jwt("lee"),
            },
        )
        assert status == 200
        assert "text/html" in content_type
        assert "sayagaki.token" in body
        assert "sgs." in body
        assert "/admin" in body
    finally:
        conn.close()
        server.shutdown()
        server.server_close()


def test_sso_html_does_not_embed_raw_username_markup(tmp_path: Path) -> None:
    server, conn = _start(tmp_path)
    try:
        status, content_type, body = _read(
            conn,
            "GET",
            "/v1/auth/sso",
            headers={
                "Accept": "text/html",
                "X-authentik-username": "</script><img src=x>",
                "X-authentik-groups": "sayagaki-admin",
                "X-authentik-jwt": hs256_jwt("</script><img src=x>"),
            },
        )
        assert status == 200
        assert "text/html" in content_type
        assert "</script><img" not in body.lower()
        assert "\\u003c" in body
    finally:
        conn.close()
        server.shutdown()
        server.server_close()

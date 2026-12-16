import base64
import json
import threading
from datetime import datetime, timedelta
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path

from sayagaki.config import Settings
from sayagaki.server import AuthConfig, _handler
from sayagaki.tokens import authenticate, create_token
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


def _auth(
    tmp_path: Path,
    *,
    bootstrap: str = "root-token",
    password: str = "admin-secret",
    authentik: bool = True,
    authentik_group: str = "sayagaki-admin",
) -> AuthConfig:
    return AuthConfig(
        bootstrap, "admin", password, tmp_path, authentik, authentik_group, JWT_HMAC
    )


def _start(
    tmp_path: Path, auth: AuthConfig | None = None
) -> tuple[ThreadingHTTPServer, HTTPConnection]:
    handler = _handler(_settings(tmp_path), tmp_path, auth or _auth(tmp_path))
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address
    return server, HTTPConnection(host, port, timeout=5)


def _json(
    conn: HTTPConnection,
    method: str,
    path: str,
    *,
    body: dict | None = None,
    headers: dict | None = None,
):
    payload = json.dumps(body).encode("utf-8") if body is not None else None
    hdrs = {"Content-Type": "application/json"}
    if headers:
        hdrs.update(headers)
    conn.request(method, path, body=payload, headers=hdrs)
    response = conn.getresponse()
    raw = response.read()
    parsed = json.loads(raw.decode("utf-8")) if raw else {}
    return response.status, parsed


def _review_body() -> dict:
    return {
        "repository": "DataKnifeAI/sayagaki",
        "branch": "topic",
        "base_ref": "origin/main",
        "head_sha": "abc123",
        "gates_only": True,
        "diff": "diff --git a/app.py b/app.py\n",
    }


def test_review_token_can_review_but_cannot_mint(tmp_path: Path) -> None:
    _, plaintext = create_token(tmp_path, name="github-org", channel="github")
    server, conn = _start(tmp_path)
    try:
        status, payload = _json(
            conn,
            "POST",
            "/v1/review",
            body=_review_body(),
            headers={"Authorization": f"Bearer {plaintext}"},
        )
        assert status == 200
        assert payload["verdict"]
        status, denied = _json(
            conn,
            "POST",
            "/v1/tokens",
            body={"name": "other"},
            headers={"Authorization": f"Bearer {plaintext}"},
        )
        assert status == 403
        assert "admin" in denied["error"]
        status, minted = _json(
            conn,
            "POST",
            "/v1/tokens",
            body={"name": "ci-runner", "channel": "github", "ttl_days": 30},
            headers={"Authorization": "Bearer root-token"},
        )
        assert status == 201
        created_at = datetime.fromisoformat(minted["created"])
        expires = datetime.fromisoformat(minted["expires"])
        assert (expires - created_at) == timedelta(days=30)
        status, bad = _json(
            conn,
            "POST",
            "/v1/tokens",
            body={"name": "too-long", "ttl_days": 400},
            headers={"Authorization": "Bearer root-token"},
        )
        assert status == 400
        assert "365" in bad["error"]
    finally:
        conn.close()
        server.shutdown()
        server.server_close()


def test_bootstrap_cannot_review_after_a_review_token_exists(tmp_path: Path) -> None:
    create_token(tmp_path, name="github-org")
    server, conn = _start(tmp_path)
    try:
        status, payload = _json(
            conn,
            "POST",
            "/v1/review",
            body=_review_body(),
            headers={"Authorization": "Bearer root-token"},
        )
        assert status == 403
        assert "review token" in payload["error"]
        status, minted = _json(
            conn,
            "POST",
            "/v1/tokens",
            body={"name": "laptop-mcp", "channel": "mcp"},
            headers={"Authorization": "Bearer root-token"},
        )
        assert status == 201
        assert minted["token"].startswith("sgk_")
        listed = _json(conn, "GET", "/v1/tokens", headers={"Authorization": "Bearer root-token"})
        assert listed[0] == 200
        assert {item["name"] for item in listed[1]} >= {"github-org", "laptop-mcp"}
        assert all("hash" not in item and "token" not in item for item in listed[1])
    finally:
        conn.close()
        server.shutdown()
        server.server_close()


def test_basic_auth_admin_can_login_and_mint(tmp_path: Path) -> None:
    server, conn = _start(tmp_path)
    try:
        status, login = _json(
            conn,
            "POST",
            "/v1/auth/login",
            body={"username": "admin", "password": "admin-secret"},
        )
        assert status == 200
        assert login["username"] == "admin"
        assert login["role"] == "admin"
        session = login["token"]
        principal = authenticate(session, path=tmp_path, bootstrap="root-token")
        assert principal is not None
        assert principal.kind == "session"
        assert principal.can_admin is True
        assert principal.can_review is False
        stored = tmp_path / "tokens.json"
        assert not stored.exists() or json.loads(stored.read_text(encoding="utf-8"))["tokens"] == []
        encoded = base64.b64encode(b"admin:admin-secret").decode("ascii")
        status, minted = _json(
            conn,
            "POST",
            "/v1/tokens",
            body={"name": "from-basic"},
            headers={"Authorization": f"Basic {encoded}"},
        )
        assert status == 201
        assert minted["name"] == "from-basic"
        status, denied = _json(
            conn,
            "POST",
            "/v1/auth/login",
            body={"username": "admin", "password": "wrong"},
        )
        assert status == 401
    finally:
        conn.close()
        server.shutdown()
        server.server_close()


def test_forged_authentik_headers_do_not_mint_admin(tmp_path: Path) -> None:
    server, conn = _start(tmp_path)
    try:
        status, payload = _json(
            conn,
            "GET",
            "/v1/auth/sso",
            headers={
                "X-authentik-username": "lee",
                "X-authentik-name": "Lee",
                "X-authentik-groups": "sayagaki-admin",
                "X-authentik-jwt": "header.payload.signature",
            },
        )
        assert status == 401
        assert "jwt" in payload["error"].lower()
    finally:
        conn.close()
        server.shutdown()
        server.server_close()


def test_authentik_sso_mints_an_admin_session(tmp_path: Path) -> None:
    server, conn = _start(tmp_path)
    try:
        status, missing = _json(conn, "GET", "/v1/auth/sso")
        assert status == 401
        assert "Authentik" in missing["error"]
        status, sso = _json(
            conn,
            "GET",
            "/v1/auth/sso",
            headers={
                "X-authentik-username": "lee",
                "X-authentik-name": "Lee",
                "X-authentik-groups": "sayagaki-admin",
                "X-authentik-jwt": hs256_jwt("lee"),
            },
        )
        assert status == 200
        assert sso["username"] == "lee"
        assert sso["display_name"] == "Lee"
        assert sso["role"] == "admin"
        principal = authenticate(sso["token"], path=tmp_path, bootstrap="root-token")
        assert principal is not None
        assert principal.kind == "session"
        assert principal.can_admin is True
        assert principal.can_review is False
        status, public = _json(conn, "GET", "/v1/auth/status")
        assert status == 200
        assert public["auth_required"] is True
        assert "bearer" in public["methods"]
        assert "basic" in public["methods"]
        assert "authentik" in public["methods"]
    finally:
        conn.close()
        server.shutdown()
        server.server_close()


def test_revoked_token_is_unauthorized(tmp_path: Path) -> None:
    record, plaintext = create_token(tmp_path, name="old")
    server, conn = _start(tmp_path)
    try:
        status, _ = _json(
            conn,
            "DELETE",
            f"/v1/tokens/{record['id']}",
            headers={"Authorization": "Bearer root-token"},
        )
        assert status == 200
        status, denied = _json(
            conn,
            "POST",
            "/v1/review",
            body=_review_body(),
            headers={"Authorization": f"Bearer {plaintext}"},
        )
        assert status == 401
    finally:
        conn.close()
        server.shutdown()
        server.server_close()


def test_authentik_sso_is_off_until_enabled(tmp_path: Path) -> None:
    server, conn = _start(tmp_path, _auth(tmp_path, authentik=False))
    try:
        status, payload = _json(
            conn,
            "GET",
            "/v1/auth/sso",
            headers={"X-authentik-username": "lee"},
        )
        assert status == 401
        assert "not enabled" in payload["error"]
        status, public = _json(conn, "GET", "/v1/auth/status")
        assert "authentik" not in public["methods"]
    finally:
        conn.close()
        server.shutdown()
        server.server_close()


def test_authentik_sso_requires_configured_group(tmp_path: Path) -> None:
    server, conn = _start(
        tmp_path, _auth(tmp_path, authentik=True, authentik_group="sayagaki-admin")
    )
    try:
        status, missing = _json(
            conn,
            "GET",
            "/v1/auth/sso",
            headers={
                "X-authentik-username": "lee",
                "X-authentik-groups": "users",
                "X-authentik-jwt": hs256_jwt("lee", "users"),
            },
        )
        assert status == 401
        assert "group" in missing["error"].lower()
        status, sso = _json(
            conn,
            "GET",
            "/v1/auth/sso",
            headers={
                "X-authentik-username": "lee",
                "X-authentik-groups": "users|sayagaki-admin",
                "X-authentik-jwt": hs256_jwt("lee", ["users", "sayagaki-admin"]),
            },
        )
        assert status == 200
        assert sso["username"] == "lee"
    finally:
        conn.close()
        server.shutdown()
        server.server_close()


def test_authentik_sso_requires_jwt_and_group_config(tmp_path: Path) -> None:
    server, conn = _start(tmp_path, _auth(tmp_path, authentik=True, authentik_group=""))
    try:
        status, payload = _json(
            conn,
            "GET",
            "/v1/auth/sso",
            headers={
                "X-authentik-username": "lee",
                "X-authentik-groups": "sayagaki-admin",
                "X-authentik-jwt": hs256_jwt("lee"),
            },
        )
        assert status == 401
        assert "group" in payload["error"].lower()
    finally:
        conn.close()
        server.shutdown()
        server.server_close()
    server, conn = _start(tmp_path)
    try:
        status, missing = _json(
            conn,
            "GET",
            "/v1/auth/sso",
            headers={
                "X-authentik-username": "lee",
                "X-authentik-groups": "sayagaki-admin",
            },
        )
        assert status == 401
        assert "jwt" in missing["error"].lower()
    finally:
        conn.close()
        server.shutdown()
        server.server_close()


def test_sso_username_must_match_jwt(tmp_path: Path) -> None:
    server, conn = _start(tmp_path)
    try:
        status, payload = _json(
            conn,
            "GET",
            "/v1/auth/sso",
            headers={
                "X-authentik-username": "attacker",
                "X-authentik-groups": "sayagaki-admin",
                "X-authentik-jwt": hs256_jwt("lee"),
            },
        )
        assert status == 401
        assert "jwt" in payload["error"].lower()
    finally:
        conn.close()
        server.shutdown()
        server.server_close()


def test_sso_mints_session_without_bootstrap(tmp_path: Path) -> None:
    server, conn = _start(
        tmp_path,
        AuthConfig("", "admin", "", tmp_path, True, "sayagaki-admin", JWT_HMAC),
    )
    try:
        status, sso = _json(
            conn,
            "GET",
            "/v1/auth/sso",
            headers={
                "X-authentik-username": "lee",
                "X-authentik-groups": "sayagaki-admin",
                "X-authentik-jwt": hs256_jwt("lee"),
            },
        )
        assert status == 200
        assert (tmp_path / "session.key").is_file()
        principal = authenticate(sso["token"], path=tmp_path, bootstrap="")
        assert principal is None
        status, listed = _json(
            conn,
            "GET",
            "/v1/tokens",
            headers={"Authorization": f"Bearer {sso['token']}"},
        )
        assert status == 200
        assert listed == []
    finally:
        conn.close()
        server.shutdown()
        server.server_close()


def test_non_ascii_authorization_is_unauthorized(tmp_path: Path) -> None:
    server, conn = _start(tmp_path)
    try:
        status, payload = _json(
            conn,
            "POST",
            "/v1/review",
            body=_review_body(),
            headers={"Authorization": "Bearer sgs.caf\xe9.deadbeef"},
        )
        assert status == 401
        assert "error" in payload
    finally:
        conn.close()
        server.shutdown()
        server.server_close()


def test_minted_token_reviews_without_bootstrap_env(tmp_path: Path) -> None:
    _, plaintext = create_token(tmp_path, name="github-org")
    server, conn = _start(
        tmp_path,
        AuthConfig("", "admin", "", tmp_path),
    )
    try:
        status, payload = _json(
            conn,
            "POST",
            "/v1/review",
            body=_review_body(),
            headers={"Authorization": f"Bearer {plaintext}"},
        )
        assert status == 200
        assert payload["verdict"]
        status, denied = _json(
            conn,
            "POST",
            "/v1/review",
            body=_review_body(),
            headers={"Authorization": "Bearer not-a-token"},
        )
        assert status == 401
    finally:
        conn.close()
        server.shutdown()
        server.server_close()

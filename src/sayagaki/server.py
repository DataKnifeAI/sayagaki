"""HTTP review service for cluster hosting and GitHub runners."""

from __future__ import annotations

import json
import os
import re
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from sayagaki.config import Settings, load_settings
from sayagaki.console import (
    list_reviews,
    metrics,
    patch_overlay,
    public_config,
    runtime_settings,
)
from sayagaki.diff import diff_from_text
from sayagaki.llm import HttpChatClient
from sayagaki.report import render_json, render_markdown
from sayagaki.review import RoundLimit, replay_stored_review, run_review
from sayagaki.spend import SpendLimit
from sayagaki.store import (
    dismiss_findings,
    load_state,
    prior_review,
    record_revision,
    review_key,
    save_review_record,
)
from sayagaki.tokens import (
    AuthConfig,
    Principal,
    auth_status,
    authenticate_http,
    create_token,
    has_stored_tokens,
    jwt_claim_groups,
    jwt_matches_user,
    list_tokens,
    login_password,
    login_sso,
    revoke_token,
    verify_authentik_jwt,
)

MAX_BODY = 1_000_000
_SLUG = re.compile(r"[^A-Za-z0-9._-]+")
_ADMIN_HTML = Path(__file__).resolve().parent / "static" / "admin.html"


def serve(host: str, port: int) -> int:
    state_root = Path(os.environ.get("SAYAGAKI_STATE_DIR", "/data")).expanduser()
    state_root.mkdir(parents=True, exist_ok=True)
    settings = load_settings(state_root)
    auth = _auth_config(state_root)
    server = ThreadingHTTPServer((host, port), _handler(settings, state_root, auth))
    print(f"sayagaki serve http://{host}:{port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        return 0
    return 0


def _admin_page() -> str:
    return _ADMIN_HTML.read_text(encoding="utf-8")


def _sso_html(session: dict[str, Any]) -> str:
    payload = (
        json.dumps(
            {"token": session.get("token"), "username": session.get("username") or ""}
        )
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
    )
    return (
        "<!DOCTYPE html><meta charset=\"utf-8\"><title>Sayagaki</title>"
        f"<script>const session={payload};"
        "localStorage.setItem('sayagaki.token', session.token);"
        "localStorage.setItem('sayagaki.username', session.username);"
        "location.replace('/admin');</script>"
    )


def _public_status(settings: Settings, auth: AuthConfig) -> dict[str, Any]:
    payload = auth_status(auth)
    payload["models"] = {
        "scout_a": settings.scout_a,
        "scout_b": settings.scout_b,
        "adjudicator": settings.adjudicator,
    }
    payload["replicas"] = os.environ.get("SAYAGAKI_REPLICAS", "").strip()
    return payload


def _auth_config(state_root: Path) -> AuthConfig:
    flag = os.environ.get("SAYAGAKI_AUTHENTIK", "").strip().lower()
    return AuthConfig(
        bootstrap_token=os.environ.get("SAYAGAKI_API_TOKEN", "").strip(),
        admin_user=os.environ.get("SAYAGAKI_ADMIN_USER", "admin").strip() or "admin",
        admin_password=os.environ.get("SAYAGAKI_ADMIN_PASSWORD", "").strip(),
        tokens_root=state_root,
        authentik=flag in {"1", "true", "yes", "on"},
        authentik_group=os.environ.get("SAYAGAKI_AUTHENTIK_GROUP", "").strip(),
        authentik_jwt_secret=os.environ.get("SAYAGAKI_AUTHENTIK_JWT_SECRET", "").strip(),
        authentik_jwks=os.environ.get("SAYAGAKI_AUTHENTIK_JWKS", "").strip(),
        authentik_issuer=os.environ.get("SAYAGAKI_AUTHENTIK_ISSUER", "").strip(),
    )


def _handler(settings: Settings, state_root: Path, auth: AuthConfig | str):
    if isinstance(auth, str):
        auth = AuthConfig(
            bootstrap_token=auth,
            admin_user="admin",
            admin_password="",
            tokens_root=state_root,
        )

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            print(f"sayagaki: {self.address_string()} {fmt % args}", flush=True)

        def do_GET(self) -> None:  # noqa: N802
            path = urlparse(self.path).path
            if path in {"/", "/admin"}:
                self._send_raw(200, _admin_page(), "text/html; charset=utf-8")
                return
            if path in {"/healthz", "/readyz"}:
                self._send(200, {"ok": True})
                return
            if path in {"/v1/auth/status", "/v1/status"}:
                self._send(200, _public_status(self._runtime(), auth))
                return
            if path == "/v1/reviews":
                if self._require_admin() is None:
                    return
                self._send(200, list_reviews(state_root))
                return
            if path == "/v1/metrics":
                if self._require_admin() is None:
                    return
                self._send(200, metrics(state_root, self._runtime()))
                return
            if path == "/v1/config":
                if self._require_admin() is None:
                    return
                self._send(200, public_config(self._runtime()))
                return
            if path == "/v1/auth/sso":
                if not auth.authentik:
                    self._send(401, {"error": "Authentik is not enabled"})
                    return
                username = (self.headers.get("X-authentik-username") or "").strip()
                display = (self.headers.get("X-authentik-name") or "").strip()
                groups = self.headers.get("X-authentik-groups") or ""
                jwt = (self.headers.get("X-authentik-jwt") or "").strip()
                if not username:
                    self._send(
                        401,
                        {
                            "error": (
                                "Authentik session missing — use Sign in with Authentik "
                                "from the login page"
                            )
                        },
                    )
                    return
                claims = verify_authentik_jwt(jwt, auth)
                if claims is None or not jwt_matches_user(claims, username):
                    self._send(401, {"error": "Authentik jwt is not verified"})
                    return
                claim_groups = jwt_claim_groups(claims)
                if claim_groups is not None:
                    groups = claim_groups
                if not auth.authentik_group.strip():
                    self._send(401, {"error": "Authentik group is not configured"})
                    return
                session = login_sso(auth, username, display, groups)
                if session is None:
                    self._send(401, {"error": "Authentik group is not allowed"})
                    return
                if "text/html" in (self.headers.get("Accept") or ""):
                    self._send_raw(200, _sso_html(session), "text/html; charset=utf-8")
                    return
                self._send(200, session)
                return
            if path == "/v1/tokens":
                if self._require_admin() is None:
                    return
                self._send(200, list_tokens(auth.tokens_root))
                return
            if path == "/v1/review":
                if self._require_review() is None:
                    return
                raw_query = parse_qs(urlparse(self.path).query)
                params = {key: values[0] for key, values in raw_query.items() if values}
                status, body, content_type = replay_request(self._runtime(), state_root, params)
                self._send_raw(status, body, content_type)
                return
            self._send(404, {"error": "not found"})

        def do_POST(self) -> None:  # noqa: N802
            path = urlparse(self.path).path
            if path == "/v1/auth/login":
                payload = self._read_json()
                if payload is None:
                    return
                session = login_password(
                    auth,
                    str(payload.get("username") or ""),
                    str(payload.get("password") or ""),
                )
                if session is None:
                    self._send(401, {"error": "unauthorized"}, challenge=True)
                    return
                self._send(200, session)
                return
            if path == "/v1/tokens":
                if self._require_admin() is None:
                    return
                payload = self._read_json()
                if payload is None:
                    return
                name = str(payload.get("name") or "").strip()
                if not name:
                    self._send(400, {"error": "token name is required"})
                    return
                role = str(payload.get("role") or "review").strip() or "review"
                channel = str(payload.get("channel") or "mcp").strip() or "mcp"
                ttl_raw = payload.get("ttl_days", 90)
                try:
                    record, plaintext = create_token(
                        auth.tokens_root,
                        name=name,
                        role=role,
                        channel=channel,
                        ttl_days=ttl_raw,
                    )
                except ValueError as exc:
                    self._send(400, {"error": str(exc)})
                    return
                body = dict(record)
                body["token"] = plaintext
                self._send(201, body)
                return
            if path == "/v1/command":
                if self._require_review() is None:
                    return
                payload = self._read_json()
                if payload is None:
                    return
                status, body, content_type = command_request(
                    self._runtime(), state_root, payload
                )
                self._send_raw(status, body, content_type)
                return
            if path != "/v1/review":
                self._send(404, {"error": "not found"})
                return
            if self._require_review() is None:
                return
            payload = self._read_json()
            if payload is None:
                return
            status, body, content_type = review_request(self._runtime(), state_root, payload)
            self._send_raw(status, body, content_type)

        def do_PATCH(self) -> None:  # noqa: N802
            path = urlparse(self.path).path
            if path != "/v1/config":
                self._send(404, {"error": "not found"})
                return
            if self._require_admin() is None:
                return
            payload = self._read_json()
            if payload is None:
                return
            try:
                patch_overlay(state_root, payload)
            except ValueError as exc:
                self._send(400, {"error": str(exc)})
                return
            self._send(200, public_config(self._runtime()))

        def do_DELETE(self) -> None:  # noqa: N802
            path = urlparse(self.path).path
            prefix = "/v1/tokens/"
            if not path.startswith(prefix) or path == prefix:
                self._send(404, {"error": "not found"})
                return
            if self._require_admin() is None:
                return
            token_id = unquote(path[len(prefix) :])
            if not revoke_token(auth.tokens_root, token_id):
                self._send(404, {"error": "token not found"})
                return
            self._send(200, {"id": token_id, "revoked": True})

        def _runtime(self) -> Settings:
            return runtime_settings(settings, state_root)

        def _principal(self) -> Principal | None:
            return authenticate_http(self.headers.get("Authorization", ""), config=auth)

        def _unauthenticated(self) -> None:
            if (
                not auth.bootstrap_token
                and not auth.admin_password
                and not has_stored_tokens(auth.tokens_root)
            ):
                self._send(503, {"error": "SAYAGAKI_API_TOKEN is not configured"})
                return
            self._send(401, {"error": "unauthorized"}, challenge=True)

        def _require_review(self) -> Principal | None:
            principal = self._principal()
            if principal is None:
                self._unauthenticated()
                return None
            if not principal.can_review:
                self._send(
                    403,
                    {
                        "error": (
                            "bootstrap and admin logins cannot review "
                            "after a review token exists"
                        )
                    },
                )
                return None
            return principal

        def _require_admin(self) -> Principal | None:
            principal = self._principal()
            if principal is None:
                self._unauthenticated()
                return None
            if not principal.can_admin:
                self._send(403, {"error": "admin credentials are required"})
                return None
            return principal

        def _read_json(self) -> dict | None:
            length = int(self.headers.get("Content-Length") or "0")
            if length <= 0 or length > MAX_BODY:
                self._send(400, {"error": "request body is missing or too large"})
                return None
            raw = self.rfile.read(length)
            try:
                payload = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._send(400, {"error": "body must be JSON"})
                return None
            if not isinstance(payload, dict):
                self._send(400, {"error": "body must be a JSON object"})
                return None
            return payload

        def _send(self, status: int, payload: dict | list, *, challenge: bool = False) -> None:
            data = (json.dumps(payload) + "\n").encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            if challenge:
                self.send_header("WWW-Authenticate", 'Bearer, Basic realm="sayagaki"')
            self.end_headers()
            self.wfile.write(data)

        def _send_raw(self, status: int, body: str, content_type: str) -> None:
            data = body.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    return Handler


def command_request(
    settings: Settings, state_root: Path, payload: dict
) -> tuple[int, str, str]:
    """Dismiss operator-accepted fingerprints and replay the stored appraisal."""
    repository = str(payload.get("repository") or "local").strip() or "local"
    branch = str(payload.get("branch") or "HEAD").strip() or "HEAD"
    base_ref = str(payload.get("base_ref") or "origin/main").strip() or "origin/main"
    head_sha = str(payload.get("head_sha") or "unknown").strip() or "unknown"
    slug = _repo_slug(repository)
    if slug is None:
        body = json.dumps({"error": "repository identity is not allowed"}) + "\n"
        return 400, body, "application/json"
    repo_state = (state_root / slug).resolve()
    root = state_root.resolve()
    if root not in repo_state.parents:
        body = json.dumps({"error": "repository identity is not allowed"}) + "\n"
        return 400, body, "application/json"
    scoped = replace(settings, repo=repo_state, state_dir=repo_state)
    key = review_key(branch, base_ref)
    previous = prior_review(load_state(scoped.state_path), key)
    if str(previous.get("last_head") or "") != head_sha:
        body = json.dumps({"error": "no stored appraisal for this head"}) + "\n"
        return 404, body, "application/json"
    fingerprints = {
        str(item).strip()
        for item in (payload.get("fingerprints") or [])
        if str(item).strip()
    }
    if payload.get("dismiss_all"):
        fingerprints = {
            str(item.get("fingerprint") or "").strip()
            for item in previous.get("findings") or []
            if isinstance(item, dict) and str(item.get("fingerprint") or "").strip()
        }
    if fingerprints:
        stored = dismiss_findings(previous, fingerprints)
        if not save_review_record(
            scoped.state_path,
            key,
            stored,
            expect_last_head=str(previous.get("last_head") or ""),
            expect_rounds=int(previous.get("rounds") or 0),
            expect_revision=record_revision(previous),
        ):
            body = json.dumps({"error": "review state changed; retry the command"}) + "\n"
            return 409, body, "application/json"
    replay_payload = dict(payload)
    replay_payload["diff"] = ""
    replay_payload["replay"] = True
    replay_payload["json"] = True
    return review_request(settings, state_root, replay_payload)


def replay_request(
    settings: Settings, state_root: Path, params: dict[str, str]
) -> tuple[int, str, str]:

    payload = {
        "repository": params.get("repository", "local"),
        "branch": params.get("branch", "HEAD"),
        "base_ref": params.get("base_ref", "origin/main"),
        "head_sha": params.get("head_sha", "unknown"),
        "diff": "",
        "replay": True,
        "json": True,
    }
    return review_request(settings, state_root, payload)


def _repo_slug(repository: str) -> str | None:
    slug = _SLUG.sub("-", repository).strip("-") or "local"
    if slug in {".", ".."}:
        return None
    return slug


def _reviewed_chars(value: object) -> tuple[int, str | None]:
    if value is None or value == "":
        return 0, None
    if isinstance(value, bool) or not isinstance(value, int):
        return 0, "reviewed_chars must be a non-negative integer"
    if value < 0:
        return 0, "reviewed_chars must be a non-negative integer"
    return value, None


def review_request(
    settings: Settings, state_root: Path, payload: dict
) -> tuple[int, str, str]:
    diff_text = str(payload.get("diff") or "")
    repository = str(payload.get("repository") or "local").strip() or "local"
    branch = str(payload.get("branch") or "HEAD").strip() or "HEAD"
    base_ref = str(payload.get("base_ref") or "origin/main").strip() or "origin/main"
    head_sha = str(payload.get("head_sha") or "unknown").strip() or "unknown"
    gates_only = bool(payload.get("gates_only"))
    again = bool(payload.get("again"))
    recovery = bool(payload.get("recovery"))
    reason = str(payload.get("reason") or "").strip()
    replay = bool(payload.get("replay"))
    as_json = bool(payload.get("json", True))

    slug = _repo_slug(repository)
    if slug is None:
        body = json.dumps({"error": "repository identity is not allowed"}) + "\n"
        return 400, body, "application/json"
    advisory = bool(payload.get("advisory"))
    if advisory:
        repo_state = (state_root / "__advisory__" / slug).resolve()
    else:
        repo_state = (state_root / slug).resolve()
    root = state_root.resolve()
    if root not in repo_state.parents:
        body = json.dumps({"error": "repository identity is not allowed"}) + "\n"
        return 400, body, "application/json"
    repo_state.mkdir(parents=True, exist_ok=True)
    spend_channel = "advisory" if advisory else "github"
    pull_request = str(payload.get("pull_request") or "").strip()
    spend_pr = f"pr:{pull_request}" if pull_request.isdigit() else f"branch:{branch}"
    scoped = replace(
        settings,
        repo=repo_state,
        state_dir=repo_state,
        spend_dir=state_root,
        spend_repository=repository,
        spend_channel=spend_channel,
        spend_pr=spend_pr,
    )
    client_truncated = bool(payload.get("client_truncated"))
    reviewed_chars, reviewed_error = _reviewed_chars(payload.get("reviewed_chars"))
    if reviewed_error:
        body = json.dumps({"error": reviewed_error}) + "\n"
        return 400, body, "application/json"
    diff = diff_from_text(
        diff_text,
        repo=repo_state,
        base_ref=base_ref,
        head_sha=head_sha,
        branch=branch,
        max_chars=scoped.max_diff_chars,
    )
    if replay:
        appraisal = replay_stored_review(scoped, diff)
        if appraisal is None:
            body = json.dumps({"error": "no stored appraisal for this head"}) + "\n"
            return 404, body, "application/json"
        if as_json:
            return 200, render_json(appraisal), "application/json"
        return 200, render_markdown(appraisal), "text/markdown; charset=utf-8"
    if (client_truncated or reviewed_chars) and not diff.truncated:
        diff = replace(diff, truncated=True)
    if replay:
        appraisal = replay_stored_review(scoped, diff)
        if appraisal is None:
            body = json.dumps({"error": "no stored appraisal for this head"}) + "\n"
            return 404, body, "application/json"
        if as_json:
            return 200, render_json(appraisal), "application/json"
        return 200, render_markdown(appraisal), "text/markdown; charset=utf-8"
    client = None
    if not gates_only:
        if not scoped.api_key:
            body = json.dumps({"error": "model key is not configured"}) + "\n"
            return 503, body, "application/json"
        client = HttpChatClient(scoped)
    try:
        appraisal = run_review(
            scoped,
            diff,
            client,
            verify=False,
            gates_only=gates_only,
            again=again,
            recovery=recovery,
            reason=reason,
        )
    except RoundLimit as exc:
        return 409, json.dumps({"error": str(exc)}) + "\n", "application/json"
    except SpendLimit as exc:
        return 429, json.dumps({"error": str(exc)}) + "\n", "application/json"
    except RuntimeError as exc:
        return 502, json.dumps({"error": str(exc)}) + "\n", "application/json"

    if appraisal.verdict == "error":
        if as_json:
            return 409, render_json(appraisal), "application/json"
        return 409, render_markdown(appraisal), "text/markdown; charset=utf-8"
    if as_json:
        return 200, render_json(appraisal), "application/json"
    return 200, render_markdown(appraisal), "text/markdown; charset=utf-8"

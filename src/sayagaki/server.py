"""HTTP review service for cluster hosting and GitHub runners."""

from __future__ import annotations

import hmac
import json
import os
import re
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from sayagaki.config import Settings, load_settings
from sayagaki.diff import diff_from_text
from sayagaki.llm import HttpChatClient
from sayagaki.report import render_json, render_markdown
from sayagaki.review import RoundLimit, replay_stored_review, run_review
from sayagaki.spend import SpendLimit

MAX_BODY = 1_000_000
_SLUG = re.compile(r"[^A-Za-z0-9._-]+")


def serve(host: str, port: int) -> int:
    state_root = Path(os.environ.get("SAYAGAKI_STATE_DIR", "/data")).expanduser()
    state_root.mkdir(parents=True, exist_ok=True)
    settings = load_settings(state_root)
    token = os.environ.get("SAYAGAKI_API_TOKEN", "").strip()
    server = ThreadingHTTPServer((host, port), _handler(settings, state_root, token))
    print(f"sayagaki serve http://{host}:{port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        return 0
    return 0


def _handler(settings: Settings, state_root: Path, token: str):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            print(f"sayagaki: {self.address_string()} {fmt % args}", flush=True)

        def do_GET(self) -> None:  # noqa: N802
            path = urlparse(self.path).path
            if path in {"/healthz", "/readyz"}:
                self._send(200, {"ok": True})
                return
            if path == "/v1/review":
                if not token:
                    self._send(503, {"error": "SAYAGAKI_API_TOKEN is not configured"})
                    return
                if not _authorized(self.headers.get("Authorization", ""), token):
                    self._send(401, {"error": "unauthorized"})
                    return
                raw_query = parse_qs(urlparse(self.path).query)
                params = {key: values[0] for key, values in raw_query.items() if values}
                status, body, content_type = replay_request(settings, state_root, params)
                data = body.encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            self._send(404, {"error": "not found"})

        def do_POST(self) -> None:  # noqa: N802
            path = urlparse(self.path).path
            if path != "/v1/review":
                self._send(404, {"error": "not found"})
                return
            if not token:
                self._send(503, {"error": "SAYAGAKI_API_TOKEN is not configured"})
                return
            if not _authorized(self.headers.get("Authorization", ""), token):
                self._send(401, {"error": "unauthorized"})
                return
            length = int(self.headers.get("Content-Length") or "0")
            if length <= 0 or length > MAX_BODY:
                self._send(400, {"error": "request body is missing or too large"})
                return
            raw = self.rfile.read(length)
            try:
                payload = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._send(400, {"error": "body must be JSON"})
                return
            if not isinstance(payload, dict):
                self._send(400, {"error": "body must be a JSON object"})
                return
            status, body, content_type = review_request(settings, state_root, payload)
            data = body.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _send(self, status: int, payload: dict) -> None:
            data = (json.dumps(payload) + "\n").encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    return Handler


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


def _authorized(header: str, token: str) -> bool:
    prefix = "Bearer "
    if not header.startswith(prefix):
        return False
    given = header[len(prefix) :].strip()
    return hmac.compare_digest(given, token)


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

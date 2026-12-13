import json
import threading
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path

from sayagaki.config import Settings
from sayagaki.server import _handler, review_request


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


def test_gates_only_review_finds_secret(tmp_path: Path) -> None:
    status, body, content_type = review_request(
        _settings(tmp_path),
        tmp_path,
        {
            "repository": "DataKnifeAI/sayagaki",
            "branch": "topic",
            "base_ref": "origin/main",
            "head_sha": "abc123",
            "gates_only": True,
            "diff": (
                "diff --git a/app.py b/app.py\n"
                "--- a/app.py\n"
                "+++ b/app.py\n"
                "@@ -0,0 +1,1 @@\n"
                '+api_key = "super-secret-value"\n'
            ),
        },
    )
    assert status == 200
    assert content_type == "application/json"
    payload = json.loads(body)
    assert payload["verdict"] == "request_changes"
    assert "super-secret-value" not in body


def test_review_requires_bearer(tmp_path: Path) -> None:
    handler = _handler(_settings(tmp_path), tmp_path, "runner-token")
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        host, port = server.server_address
        conn = HTTPConnection(host, port, timeout=5)
        conn.request("GET", "/healthz")
        health = conn.getresponse()
        assert health.status == 200
        health.read()

        conn.request(
            "POST",
            "/v1/review",
            body=b'{"diff":"","gates_only":true}',
            headers={"Content-Type": "application/json"},
        )
        denied = conn.getresponse()
        assert denied.status == 401
        denied.read()
        conn.close()
    finally:
        server.shutdown()
        server.server_close()

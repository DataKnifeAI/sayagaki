import json
import threading
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path

from sayagaki.config import Settings
from sayagaki.server import _handler, command_request, review_request
from sayagaki.store import save_state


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


class _EmptyClient:
    def __init__(self, settings) -> None:
        self.settings = settings

    def complete(self, *, role: str, model: str, system: str, user: str):
        from sayagaki.models import ModelCall

        return {"findings": []}, ModelCall(role=role, model=model, ok=True, latency_ms=1)


def test_advisory_review_does_not_share_github_state(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr("sayagaki.server.HttpChatClient", _EmptyClient)
    settings = _settings(tmp_path)
    settings = Settings(
        api_key="test-key",
        base_url=settings.base_url,
        scout_a=settings.scout_a,
        scout_b=settings.scout_b,
        adjudicator=settings.adjudicator,
        effort=settings.effort,
        timeout_s=settings.timeout_s,
        max_diff_chars=settings.max_diff_chars,
        max_rounds=settings.max_rounds,
        repo=settings.repo,
        state_dir=settings.state_dir,
    )
    payload = {
        "repository": "DataKnifeAI/sayagaki",
        "branch": "topic",
        "base_ref": "origin/main",
        "head_sha": "abc123",
        "gates_only": False,
        "diff": (
            "diff --git a/app.py b/app.py\n"
            "--- a/app.py\n"
            "+++ b/app.py\n"
            "@@ -0,0 +1,1 @@\n"
            '+print("ok")\n'
        ),
    }
    review_request(settings, tmp_path, payload)
    github_state = tmp_path / "DataKnifeAI-sayagaki" / "state.json"
    github = json.loads(github_state.read_text(encoding="utf-8"))
    advisory_payload = dict(payload)
    advisory_payload["advisory"] = True
    advisory_payload["diff"] = payload["diff"] + "+print('advisory')\n"
    review_request(settings, tmp_path, advisory_payload)
    assert json.loads(github_state.read_text(encoding="utf-8")) == github
    advisory_state = tmp_path / "__advisory__" / "DataKnifeAI-sayagaki" / "state.json"
    assert advisory_state.is_file()


def test_malformed_reviewed_chars_returns_400(tmp_path: Path) -> None:
    status, body, content_type = review_request(
        _settings(tmp_path),
        tmp_path,
        {
            "repository": "DataKnifeAI/sayagaki",
            "branch": "topic",
            "base_ref": "origin/main",
            "head_sha": "abc123",
            "gates_only": True,
            "reviewed_chars": "bad",
            "diff": "diff --git a/app.py b/app.py\n",
        },
    )
    assert status == 400
    assert content_type == "application/json"
    assert "reviewed_chars" in json.loads(body)["error"]


def test_client_truncated_flag_is_stored(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr("sayagaki.server.HttpChatClient", _EmptyClient)
    settings = Settings(
        api_key="test-key",
        base_url="http://example.invalid/v1",
        scout_a="scout-a",
        scout_b="scout-b",
        adjudicator="judge",
        effort="low",
        timeout_s=5,
        max_diff_chars=10_000,
        max_rounds=2,
        repo=tmp_path,
        state_dir=tmp_path,
    )
    body = "x" * 40
    status, raw, _ = review_request(
        settings,
        tmp_path,
        {
            "repository": "DataKnifeAI/sayagaki",
            "branch": "topic",
            "base_ref": "origin/main",
            "head_sha": "abc123",
            "gates_only": False,
            "client_truncated": True,
            "reviewed_chars": len(body),
            "diff": (
                "diff --git a/app.py b/app.py\n"
                "--- a/app.py\n"
                "+++ b/app.py\n"
                f"@@ -0,0 +1,1 @@\n+{body}\n"
            ),
        },
    )
    assert status == 200
    payload = json.loads(raw)
    assert payload["truncated"] is True
    state_path = tmp_path / "DataKnifeAI-sayagaki" / "state.json"
    state = json.loads(state_path.read_text(encoding="utf-8"))
    record = next(iter(state["reviews"].values()))
    assert record["truncated"] is True


def test_command_dismisses_stored_model_finding(tmp_path: Path) -> None:
    slug = tmp_path / "DataKnifeAI-sayagaki"
    save_state(
        slug / "state.json",
        {
            "reviews": {
                "topic|origin/main": {
                    "rounds": 1,
                    "last_head": "abc123",
                    "coverage_complete": True,
                    "snapshot_hash": "deadbeef",
                    "closed": [],
                    "findings": [
                        {
                            "path": ".github/workflows/review.yml",
                            "line": 28,
                            "severity": "major",
                            "category": "maintainability",
                            "title": "Mutable pin",
                            "detail": "uses @main",
                            "evidence": "uses: ...@main",
                            "source": "model",
                            "blocking": True,
                            "fingerprint": "fp-pin",
                            "confirmed": True,
                        }
                    ],
                    "verdict": "request_changes",
                    "summary": "1 blocking finding.",
                    "revision": 1,
                    "calls": [],
                }
            }
        },
    )
    status, body, content_type = command_request(
        _settings(tmp_path),
        tmp_path,
        {
            "repository": "DataKnifeAI/sayagaki",
            "branch": "topic",
            "base_ref": "origin/main",
            "head_sha": "abc123",
            "fingerprints": ["fp-pin"],
            "json": True,
        },
    )
    assert status == 200
    assert content_type == "application/json"
    payload = json.loads(body)
    assert payload["verdict"] == "comment"
    assert payload["findings"] == []
    stored = json.loads((slug / "state.json").read_text(encoding="utf-8"))
    record = stored["reviews"]["topic|origin/main"]
    assert record["closed"] == ["fp-pin"]
    assert record["findings"] == []
    assert record["last_head"] == "abc123"
    assert record["rounds"] == 1


def test_command_rejects_unknown_head(tmp_path: Path) -> None:
    slug = tmp_path / "DataKnifeAI-sayagaki"
    save_state(
        slug / "state.json",
        {
            "reviews": {
                "topic|origin/main": {
                    "rounds": 1,
                    "last_head": "abc123",
                    "coverage_complete": True,
                    "findings": [],
                    "verdict": "comment",
                    "summary": "Clean.",
                    "revision": 1,
                    "calls": [],
                    "closed": [],
                }
            }
        },
    )
    status, body, _content_type = command_request(
        _settings(tmp_path),
        tmp_path,
        {
            "repository": "DataKnifeAI/sayagaki",
            "branch": "topic",
            "base_ref": "origin/main",
            "head_sha": "other",
            "fingerprints": ["fp-pin"],
            "json": True,
        },
    )
    assert status == 404
    assert "no stored appraisal" in body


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

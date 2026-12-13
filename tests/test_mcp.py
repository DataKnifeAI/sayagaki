import json
import subprocess
import threading
from http.server import ThreadingHTTPServer
from io import BytesIO
from pathlib import Path

from sayagaki.config import Settings
from sayagaki.mcp import (
    handle_rpc,
    read_message,
    review_diff,
    review_local,
    serve_mcp,
    write_message,
)
from sayagaki.server import _handler

SECRET_DIFF = (
    "diff --git a/app.py b/app.py\n"
    "--- a/app.py\n"
    "+++ b/app.py\n"
    "@@ -0,0 +1,1 @@\n"
    '+api_key = "super-secret-value"\n'
)


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


def _init_repo(tmp_path: Path) -> Path:
    _git(tmp_path, "init", "-b", "main")
    _git(tmp_path, "config", "user.email", "dev@example.com")
    _git(tmp_path, "config", "user.name", "Dev")
    (tmp_path / "app.py").write_text("print('ok')\n", encoding="utf-8")
    _git(tmp_path, "add", "app.py")
    _git(tmp_path, "commit", "-m", "init")
    (tmp_path / "app.py").write_text('api_key = "super-secret-value"\n', encoding="utf-8")
    return tmp_path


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


def _clear_hosted(monkeypatch) -> None:
    monkeypatch.delenv("SAYAGAKI_URL", raising=False)
    monkeypatch.delenv("SAYAGAKI_API_TOKEN", raising=False)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)


def test_initialize_and_tools_list() -> None:
    init = handle_rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    assert init is not None
    assert init["result"]["serverInfo"]["name"] == "sayagaki"
    listed = handle_rpc({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    assert listed is not None
    names = [item["name"] for item in listed["result"]["tools"]]
    assert names == ["review_local", "review_diff"]


def test_stdio_roundtrip_lists_tools() -> None:
    incoming = BytesIO()
    write_message(incoming, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    incoming.seek(0)
    outgoing = BytesIO()
    assert serve_mcp(incoming, outgoing) == 0
    outgoing.seek(0)
    reply = read_message(outgoing)
    assert reply is not None
    names = [item["name"] for item in reply["result"]["tools"]]
    assert "review_local" in names


def test_local_review_diff_gates_only_finds_secret(monkeypatch) -> None:
    _clear_hosted(monkeypatch)
    outcome = review_diff(diff=SECRET_DIFF, gates_only=True, repository="DataKnifeAI/sayagaki")
    assert outcome.source == "local"
    assert outcome.ok is True
    assert outcome.code == 2
    assert outcome.payload["verdict"] == "request_changes"
    dumped = json.dumps(outcome.payload)
    assert "super-secret-value" not in dumped


def test_local_review_local_gates_only_finds_secret(tmp_path: Path, monkeypatch) -> None:
    _clear_hosted(monkeypatch)
    repo = _init_repo(tmp_path)
    outcome = review_local(repo=str(repo), base="HEAD", gates_only=True)
    assert outcome.source == "local"
    assert outcome.ok is True
    assert outcome.code == 2
    assert outcome.payload["verdict"] == "request_changes"
    assert "super-secret-value" not in json.dumps(outcome.payload)


def test_missing_model_key_stops_live_local_review(tmp_path: Path, monkeypatch) -> None:
    _clear_hosted(monkeypatch)
    repo = _init_repo(tmp_path)
    outcome = review_local(repo=str(repo), base="HEAD", gates_only=False)
    assert outcome.ok is False
    assert outcome.code == 3
    assert "OPENROUTER_API_KEY" in outcome.payload["error"]


def test_incomplete_hosted_config_does_not_search_for_a_token(monkeypatch) -> None:
    monkeypatch.setenv("SAYAGAKI_URL", "https://sayagaki.dataknife.net")
    monkeypatch.delenv("SAYAGAKI_API_TOKEN", raising=False)
    outcome = review_diff(diff=SECRET_DIFF, gates_only=True)
    assert outcome.ok is False
    assert outcome.source == "hosted"
    assert "SAYAGAKI_API_TOKEN" in outcome.payload["error"]


def test_hosted_review_diff_uses_server(tmp_path: Path, monkeypatch) -> None:
    token = "project-runner-token"
    handler = _handler(_settings(tmp_path), tmp_path, token)
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        host, port = server.server_address
        monkeypatch.setenv("SAYAGAKI_URL", f"http://{host}:{port}")
        monkeypatch.setenv("SAYAGAKI_API_TOKEN", token)
        outcome = review_diff(
            diff=SECRET_DIFF,
            gates_only=True,
            repository="DataKnifeAI/sayagaki",
            branch="topic",
            base_ref="origin/main",
            head_sha="abc123",
        )
        assert outcome.source == "hosted"
        assert outcome.ok is True
        assert outcome.code == 2
        assert outcome.payload["verdict"] == "request_changes"
        dumped = json.dumps(outcome.payload)
        assert token not in dumped
        assert "super-secret-value" not in dumped
    finally:
        server.shutdown()
        server.server_close()


def test_hosted_review_local_posts_working_tree(tmp_path: Path, monkeypatch) -> None:
    token = "project-runner-token"
    handler = _handler(_settings(tmp_path / "state"), tmp_path / "state", token)
    (tmp_path / "state").mkdir()
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        (tmp_path / "repo").mkdir()
        repo = _init_repo(tmp_path / "repo")
        host, port = server.server_address
        monkeypatch.setenv("SAYAGAKI_URL", f"http://{host}:{port}")
        monkeypatch.setenv("SAYAGAKI_API_TOKEN", token)
        outcome = review_local(repo=str(repo), base="HEAD", gates_only=True)
        assert outcome.source == "hosted"
        assert outcome.ok is True
        assert outcome.code == 2
        assert outcome.payload["verdict"] == "request_changes"
    finally:
        server.shutdown()
        server.server_close()


def test_tool_call_returns_structured_appraisal(monkeypatch) -> None:
    _clear_hosted(monkeypatch)
    reply = handle_rpc(
        {
            "jsonrpc": "2.0",
            "id": 7,
            "method": "tools/call",
            "params": {
                "name": "review_diff",
                "arguments": {"diff": SECRET_DIFF, "gates_only": True},
            },
        }
    )
    assert reply is not None
    result = reply["result"]
    assert result["isError"] is False
    body = result["structuredContent"]
    assert body["source"] == "local"
    assert body["verdict"] == "request_changes"
    assert "super-secret-value" not in result["content"][0]["text"]

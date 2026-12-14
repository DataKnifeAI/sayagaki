import json
import os
import subprocess
import threading
from dataclasses import replace
from http.server import ThreadingHTTPServer
from io import BytesIO
from pathlib import Path

from sayagaki.config import Settings, apply_project_env
from sayagaki.mcp import (
    handle_rpc,
    read_message,
    review_diff,
    review_local,
    serve_mcp,
    write_message,
)
from sayagaki.models import ModelCall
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
    apply_project_env(Path("/nonexistent-sayagaki-env"))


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
    raw = outgoing.getvalue()
    assert b"Content-Length" not in raw
    assert raw.endswith(b"\n")
    assert raw.count(b"\n") == 1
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
    outcome = review_diff(diff=SECRET_DIFF, gates_only=False)
    assert outcome.ok is False
    assert outcome.source == "hosted"
    assert "SAYAGAKI_API_TOKEN" in outcome.payload["error"]


def test_hosted_review_diff_uses_server(tmp_path: Path, monkeypatch) -> None:
    token = "project-runner-token"
    settings = replace(_settings(tmp_path), api_key="test-host-key")
    monkeypatch.setattr("sayagaki.server.HttpChatClient", _EmptyClient)
    handler = _handler(settings, tmp_path, token)
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        host, port = server.server_address
        monkeypatch.setenv("SAYAGAKI_URL", f"http://{host}:{port}")
        monkeypatch.setenv("SAYAGAKI_API_TOKEN", token)
        monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
        outcome = review_diff(
            diff=SECRET_DIFF,
            gates_only=False,
            repository="someone/other-repo",
            branch="topic",
            base_ref="origin/main",
            head_sha="abc123",
        )
        assert outcome.source == "hosted"
        assert outcome.ok is True
        assert outcome.code == 2
        assert outcome.payload["verdict"] == "request_changes"
        assert any(
            "secret" in str(item.get("title", "")).lower()
            or item.get("category") == "secret"
            for item in outcome.payload.get("findings") or []
        )
        assert token not in json.dumps(outcome.payload)
    finally:
        server.shutdown()
        server.server_close()


def test_hosted_review_local_posts_working_tree(tmp_path: Path, monkeypatch) -> None:
    token = "project-runner-token"
    state_root = tmp_path / "state"
    state_root.mkdir()
    settings = replace(_settings(state_root), api_key="test-host-key")
    monkeypatch.setattr("sayagaki.server.HttpChatClient", _EmptyClient)
    handler = _handler(settings, state_root, token)
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        (tmp_path / "repo").mkdir()
        repo = _init_repo(tmp_path / "repo")
        host, port = server.server_address
        monkeypatch.setenv("SAYAGAKI_URL", f"http://{host}:{port}")
        monkeypatch.setenv("SAYAGAKI_API_TOKEN", token)
        outcome = review_local(repo=str(repo), base="HEAD", gates_only=False)
        assert outcome.source == "hosted"
        assert outcome.ok is True
        assert outcome.code == 2
        assert outcome.payload["verdict"] == "request_changes"
        assert outcome.payload.get("findings")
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


CLEAN_DIFF = (
    "diff --git a/app.py b/app.py\n"
    "--- a/app.py\n"
    "+++ b/app.py\n"
    "@@ -1,1 +1,2 @@\n"
    " print('ok')\n"
    "+print('done')\n"
)


class _EmptyClient:
    def __init__(self, settings) -> None:
        self.settings = settings

    def complete(self, *, role: str, model: str, system: str, user: str):
        return {"findings": []}, ModelCall(role=role, model=model, ok=True, latency_ms=1)


class _HostedResponse:
    status_code = 200
    text = '{"verdict":"comment","findings":[]}'


def _patch_hosted_post(monkeypatch) -> list[str]:
    urls: list[str] = []

    def fake_post(url, **kwargs):
        urls.append(url)
        return _HostedResponse()

    monkeypatch.setattr("sayagaki.mcp.httpx.post", fake_post)
    return urls


def test_nonexistent_base_returns_tool_error(tmp_path: Path, monkeypatch) -> None:
    _clear_hosted(monkeypatch)
    repo = _init_repo(tmp_path)
    reply = handle_rpc(
        {
            "jsonrpc": "2.0",
            "id": 9,
            "method": "tools/call",
            "params": {
                "name": "review_local",
                "arguments": {
                    "repo": str(repo),
                    "base": "nonexistent-ref",
                    "gates_only": True,
                },
            },
        }
    )
    assert reply is not None
    result = reply["result"]
    assert result["isError"] is True
    assert "error" in result["structuredContent"]
    follow = handle_rpc({"jsonrpc": "2.0", "id": 10, "method": "ping"})
    assert follow is not None
    assert follow["result"] == {}


def test_project_env_is_loaded_before_path_choice(tmp_path: Path, monkeypatch) -> None:
    _clear_hosted(monkeypatch)
    repo = _init_repo(tmp_path)
    (repo / ".env").write_text(
        "SAYAGAKI_URL=https://sayagaki.example\nSAYAGAKI_API_TOKEN=project-token\n",
        encoding="utf-8",
    )
    urls = _patch_hosted_post(monkeypatch)
    outcome = review_diff(diff=SECRET_DIFF, gates_only=False, repo=str(repo))
    assert outcome.source == "hosted"
    assert outcome.ok is True
    assert urls == ["https://sayagaki.example/v1/review"]


def test_omitted_repo_loads_cwd_env_on_first_call(tmp_path: Path, monkeypatch) -> None:
    _clear_hosted(monkeypatch)
    (tmp_path / ".env").write_text(
        "SAYAGAKI_URL=https://sayagaki.example\nSAYAGAKI_API_TOKEN=project-token\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    urls = _patch_hosted_post(monkeypatch)
    first = review_diff(diff=SECRET_DIFF, gates_only=False)
    second = review_diff(diff=SECRET_DIFF, gates_only=False)
    assert first.source == "hosted"
    assert second.source == "hosted"
    assert first.source == second.source
    assert urls == [
        "https://sayagaki.example/v1/review",
        "https://sayagaki.example/v1/review",
    ]


def test_changed_diff_is_not_reused_for_unknown_head(tmp_path: Path, monkeypatch) -> None:
    _clear_hosted(monkeypatch)
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    monkeypatch.setattr("sayagaki.mcp.HttpChatClient", _EmptyClient)
    repo = _init_repo(tmp_path)
    first = review_diff(diff=CLEAN_DIFF, repo=str(repo), gates_only=False)
    second = review_diff(diff=SECRET_DIFF, repo=str(repo), gates_only=False)
    assert first.ok is True
    assert first.payload["verdict"] == "comment"
    assert second.ok is True
    assert second.payload["verdict"] == "request_changes"
    assert second.payload["findings"]


def test_non_loopback_http_hosted_url_is_rejected(monkeypatch) -> None:
    monkeypatch.setenv("SAYAGAKI_URL", "http://sayagaki.example")
    monkeypatch.setenv("SAYAGAKI_API_TOKEN", "project-token")
    outcome = review_diff(diff=SECRET_DIFF, gates_only=False)
    assert outcome.ok is False
    assert outcome.source == "hosted"
    assert "HTTPS" in outcome.payload["error"]


def test_project_env_does_not_leak_across_checkouts(tmp_path: Path, monkeypatch) -> None:
    _clear_hosted(monkeypatch)
    first = tmp_path / "one"
    second = tmp_path / "two"
    first.mkdir()
    second.mkdir()
    repo_a = _init_repo(first)
    repo_b = _init_repo(second)
    (repo_a / ".env").write_text(
        "SAYAGAKI_URL=https://project-a.example\nSAYAGAKI_API_TOKEN=token-a\n",
        encoding="utf-8",
    )
    (repo_b / ".env").write_text(
        "OPENROUTER_API_KEY=project-b-key\n",
        encoding="utf-8",
    )
    urls = _patch_hosted_post(monkeypatch)
    hosted = review_diff(diff=SECRET_DIFF, gates_only=False, repo=str(repo_a))
    local = review_diff(diff=SECRET_DIFF, gates_only=True, repo=str(repo_b))
    assert hosted.source == "hosted"
    assert urls == ["https://project-a.example/v1/review"]
    assert local.source == "local"
    assert local.ok is True
    assert "token-a" not in json.dumps(local.payload)


def test_invalid_timeout_returns_tool_error(tmp_path: Path, monkeypatch) -> None:
    _clear_hosted(monkeypatch)
    repo = _init_repo(tmp_path)
    (repo / ".env").write_text("SAYAGAKI_TIMEOUT=invalid\n", encoding="utf-8")
    reply = handle_rpc(
        {
            "jsonrpc": "2.0",
            "id": 11,
            "method": "tools/call",
            "params": {
                "name": "review_local",
                "arguments": {"repo": str(repo), "base": "HEAD", "gates_only": True},
            },
        }
    )
    assert reply is not None
    assert reply["result"]["isError"] is True
    follow = handle_rpc({"jsonrpc": "2.0", "id": 12, "method": "ping"})
    assert follow is not None
    assert follow["result"] == {}


def test_malformed_toml_and_url_return_tool_errors(tmp_path: Path, monkeypatch) -> None:
    _clear_hosted(monkeypatch)
    repo = _init_repo(tmp_path)
    (repo / "sayagaki.toml").write_text("[[[", encoding="utf-8")
    reply = handle_rpc(
        {
            "jsonrpc": "2.0",
            "id": 13,
            "method": "tools/call",
            "params": {
                "name": "review_local",
                "arguments": {"repo": str(repo), "base": "HEAD", "gates_only": True},
            },
        }
    )
    assert reply is not None
    assert reply["result"]["isError"] is True
    (repo / "sayagaki.toml").unlink()
    monkeypatch.setenv("SAYAGAKI_URL", "https://[broken")
    monkeypatch.setenv("SAYAGAKI_API_TOKEN", "project-token")
    broken = handle_rpc(
        {
            "jsonrpc": "2.0",
            "id": 14,
            "method": "tools/call",
            "params": {
                "name": "review_diff",
                "arguments": {"diff": SECRET_DIFF, "gates_only": False, "repo": str(repo)},
            },
        }
    )
    assert broken is not None
    assert broken["result"]["isError"] is True
    follow = handle_rpc({"jsonrpc": "2.0", "id": 15, "method": "ping"})
    assert follow is not None
    assert follow["result"] == {}


def test_gates_only_stays_local_when_hosted_is_configured(tmp_path: Path, monkeypatch) -> None:
    _clear_hosted(monkeypatch)
    repo = _init_repo(tmp_path)
    monkeypatch.setenv("SAYAGAKI_URL", "https://sayagaki.example")
    monkeypatch.setenv("SAYAGAKI_API_TOKEN", "project-token")
    urls = _patch_hosted_post(monkeypatch)
    local = review_local(repo=str(repo), base="HEAD", gates_only=True)
    diff = review_diff(diff=SECRET_DIFF, gates_only=True, repo=str(repo))
    assert local.source == "local"
    assert diff.source == "local"
    assert local.payload["verdict"] == "request_changes"
    assert urls == []


def test_mcp_review_local_runs_verify_gate_by_default(tmp_path: Path, monkeypatch) -> None:
    _clear_hosted(monkeypatch)
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    monkeypatch.setattr("sayagaki.mcp.HttpChatClient", _EmptyClient)
    repo = _init_repo(tmp_path)
    (repo / "app.py").write_text("print('ok')\nprint('done')\n", encoding="utf-8")
    (repo / "Makefile").write_text("verify:\n\tfalse\n", encoding="utf-8")
    ran = review_local(repo=str(repo), base="HEAD", gates_only=False)
    assert ran.ok is True
    assert ran.payload["verdict"] == "request_changes"
    titles = [item.get("title") for item in ran.payload.get("findings") or []]
    assert "make verify failed" in titles


def test_selected_openrouter_key_is_checked_against_project_endpoint(
    tmp_path: Path, monkeypatch
) -> None:
    _clear_hosted(monkeypatch)
    repo = _init_repo(tmp_path)
    (repo / ".env").write_text(
        "OPENAI_API_KEY=dummy\nOPENAI_BASE_URL=https://project.example/v1\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("OPENROUTER_API_KEY", "inherited-key")
    outcome = review_diff(diff=SECRET_DIFF, gates_only=False, repo=str(repo))
    assert outcome.ok is False
    assert outcome.source == "local"
    assert "OPENAI_BASE_URL" in outcome.payload["error"]


def test_project_key_with_default_endpoint_is_allowed(tmp_path: Path, monkeypatch) -> None:
    _clear_hosted(monkeypatch)
    repo = _init_repo(tmp_path)
    (repo / ".env").write_text("OPENROUTER_API_KEY=project-key\n", encoding="utf-8")
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.setattr("sayagaki.mcp.HttpChatClient", _EmptyClient)
    outcome = review_diff(diff=CLEAN_DIFF, gates_only=False, repo=str(repo))
    assert outcome.ok is True
    assert outcome.source == "local"


def test_mixed_model_pair_is_rejected(tmp_path: Path, monkeypatch) -> None:
    _clear_hosted(monkeypatch)
    repo = _init_repo(tmp_path)
    (repo / ".env").write_text("OPENAI_BASE_URL=http://127.0.0.1:8000/v1\n", encoding="utf-8")
    monkeypatch.setenv("OPENROUTER_API_KEY", "inherited-key")
    outcome = review_diff(diff=SECRET_DIFF, gates_only=False, repo=str(repo))
    assert outcome.ok is False
    assert outcome.source == "local"
    assert "OPENAI_BASE_URL" in outcome.payload["error"]


def test_mixed_hosted_pair_is_incomplete(tmp_path: Path, monkeypatch) -> None:
    _clear_hosted(monkeypatch)
    repo = _init_repo(tmp_path)
    (repo / ".env").write_text("SAYAGAKI_URL=https://project.example\n", encoding="utf-8")
    monkeypatch.setenv("SAYAGAKI_API_TOKEN", "inherited-token")
    outcome = review_diff(diff=SECRET_DIFF, gates_only=False, repo=str(repo))
    assert outcome.ok is False
    assert outcome.source == "hosted"
    assert "SAYAGAKI_API_TOKEN" in outcome.payload["error"]


def test_hosted_review_diff_sends_requested_repository(tmp_path: Path, monkeypatch) -> None:
    _clear_hosted(monkeypatch)
    repo = _init_repo(tmp_path)
    monkeypatch.setenv("SAYAGAKI_URL", "https://sayagaki.example")
    monkeypatch.setenv("SAYAGAKI_API_TOKEN", "project-token")
    payloads: list[dict] = []

    def fake_post(url, **kwargs):
        payloads.append(kwargs.get("json") or {})
        assert kwargs.get("trust_env") is False
        return _HostedResponse()

    monkeypatch.setattr("sayagaki.mcp.httpx.post", fake_post)
    outcome = review_diff(
        diff=SECRET_DIFF,
        gates_only=False,
        repo=str(repo),
        repository="someone/other-repo",
    )
    assert outcome.source == "hosted"
    assert payloads
    assert payloads[0]["repository"] == "someone/other-repo"
    assert payloads[0]["advisory"] is True


def test_hosted_review_diff_falls_back_to_checkout_repository(
    tmp_path: Path, monkeypatch
) -> None:
    _clear_hosted(monkeypatch)
    repo = _init_repo(tmp_path)
    monkeypatch.setenv("SAYAGAKI_URL", "https://sayagaki.example")
    monkeypatch.setenv("SAYAGAKI_API_TOKEN", "project-token")
    payloads: list[dict] = []

    def fake_post(url, **kwargs):
        payloads.append(kwargs.get("json") or {})
        return _HostedResponse()

    monkeypatch.setattr("sayagaki.mcp.httpx.post", fake_post)
    outcome = review_diff(
        diff=SECRET_DIFF,
        gates_only=False,
        repo=str(repo),
        repository="local",
    )
    assert outcome.source == "hosted"
    assert payloads[0]["repository"] != "local"
    assert payloads[0]["repository"] == tmp_path.name


def test_advisory_checkpoint_uses_per_repo_state_dir(tmp_path: Path) -> None:
    from sayagaki.mcp import _advisory_settings

    repo_a_state = tmp_path / "ledger" / "repo-a"
    repo_b_state = tmp_path / "ledger" / "repo-b"
    repo_a_state.mkdir(parents=True)
    repo_b_state.mkdir(parents=True)
    a = _advisory_settings(replace(_settings(tmp_path), state_dir=repo_a_state))
    b = _advisory_settings(replace(_settings(tmp_path), state_dir=repo_b_state))
    assert a.state_dir == repo_a_state / "__advisory__" / "local"
    assert b.state_dir == repo_b_state / "__advisory__" / "local"
    assert a.spend_dir == b.spend_dir == tmp_path / "ledger"


def test_review_diff_does_not_advance_cli_checkpoint(tmp_path: Path, monkeypatch) -> None:
    _clear_hosted(monkeypatch)
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    monkeypatch.setattr("sayagaki.mcp.HttpChatClient", _EmptyClient)
    repo = _init_repo(tmp_path)
    outcome = review_diff(
        diff=CLEAN_DIFF,
        repo=str(repo),
        branch="main",
        base_ref="HEAD",
        head_sha="abc123",
        gates_only=False,
    )
    assert outcome.ok is True
    state_path = repo / ".sayagaki" / "state.json"
    assert not state_path.is_file()
    advisory = repo / ".sayagaki" / "__advisory__" / "local" / "state.json"
    assert advisory.is_file()


def test_blank_env_vars_are_filled_from_dotenv(tmp_path: Path, monkeypatch) -> None:
    from sayagaki.config import apply_project_env, load_settings

    monkeypatch.setenv("SAYAGAKI_URL", "")
    monkeypatch.delenv("SAYAGAKI_API_TOKEN", raising=False)
    (tmp_path / ".env").write_text(
        "SAYAGAKI_URL=https://sayagaki.example\nSAYAGAKI_API_TOKEN=from-dotenv\n",
        encoding="utf-8",
    )
    apply_project_env(tmp_path)
    load_settings(tmp_path)
    assert os.environ.get("SAYAGAKI_URL") == "https://sayagaki.example"
    assert os.environ.get("SAYAGAKI_API_TOKEN") == "from-dotenv"


def test_launch_override_wins_during_env_expansion(tmp_path: Path, monkeypatch) -> None:
    from sayagaki.config import apply_project_env, load_settings

    monkeypatch.setenv("SAYAGAKI_SCOUT_A", "operator-model")
    monkeypatch.delenv("SAYAGAKI_SCOUT_B", raising=False)
    (tmp_path / ".env").write_text(
        "SAYAGAKI_SCOUT_A=file-model\nSAYAGAKI_SCOUT_B=${SAYAGAKI_SCOUT_A}\n",
        encoding="utf-8",
    )
    apply_project_env(tmp_path)
    settings = load_settings(tmp_path)
    assert settings.scout_a == "operator-model"
    assert settings.scout_b == "operator-model"

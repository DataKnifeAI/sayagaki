"""MCP stdio server for appraisals before a pull request exists."""

from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass, replace
from io import BufferedIOBase
from pathlib import Path
from typing import Any, BinaryIO, TextIO
from urllib.parse import urlparse

import httpx

from sayagaki import __version__
from sayagaki.config import Settings, apply_project_env, load_settings, project_loaded_key
from sayagaki.diff import GitError, collect_diff, diff_from_text, find_repo, git
from sayagaki.gates import has_verify_target
from sayagaki.llm import HttpChatClient
from sayagaki.report import render_json
from sayagaki.review import RoundLimit, run_review
from sayagaki.spend import SpendLimit
from sayagaki.store import load_state

PROTOCOL_VERSION = "2024-11-05"
SERVER_NAME = "sayagaki"

TOOLS = [
    {
        "name": "review_local",
        "description": (
            "Appraise the local repository diff, including the working tree, "
            "before a pull request exists. Uses the hosted review server when "
            "SAYAGAKI_URL and SAYAGAKI_API_TOKEN are set for this project, "
            "otherwise the local review engine."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "repo": {
                    "type": "string",
                    "description": "Repository path. Defaults to the current directory.",
                },
                "base": {"type": "string", "description": "Base branch or ref."},
                "verify": {
                    "type": "boolean",
                    "description": "Run make verify on the local path.",
                },
                "gates_only": {
                    "type": "boolean",
                    "description": "Run local gates without model calls.",
                },
                "again": {
                    "type": "boolean",
                    "description": "Allow a round past the stored limit.",
                },
                "full": {
                    "type": "boolean",
                    "description": "Ignore the incremental checkpoint.",
                },
            },
        },
    },
    {
        "name": "review_diff",
        "description": (
            "Appraise a unified diff without opening a pull request. "
            "Uses the hosted review server when SAYAGAKI_URL and "
            "SAYAGAKI_API_TOKEN are set for this project, otherwise the local engine."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "diff": {"type": "string", "description": "Unified diff to appraise."},
                "repository": {"type": "string", "description": "Repository name or slug."},
                "branch": {"type": "string", "description": "Branch name."},
                "base_ref": {"type": "string", "description": "Base ref for the diff."},
                "head_sha": {"type": "string", "description": "Head commit for this appraisal."},
                "gates_only": {
                    "type": "boolean",
                    "description": "Run secret scan without model calls.",
                },
                "again": {
                    "type": "boolean",
                    "description": "Allow a round past the stored limit.",
                },
                "repo": {
                    "type": "string",
                    "description": "Optional repository path for local settings and state.",
                },
            },
            "required": ["diff"],
        },
    },
]


@dataclass
class ReviewOutcome:
    ok: bool
    code: int
    source: str
    payload: dict[str, Any]


def serve_mcp(
    stdin: BinaryIO | TextIO | None = None,
    stdout: BinaryIO | TextIO | None = None,
) -> int:
    reader = stdin if stdin is not None else sys.stdin.buffer
    writer = stdout if stdout is not None else sys.stdout.buffer
    while True:
        message = read_message(reader)
        if message is None:
            return 0
        reply = handle_rpc(message)
        if reply is not None:
            write_message(writer, reply)
    return 0


def read_message(stream: BinaryIO | TextIO | BufferedIOBase) -> dict[str, Any] | None:
    first = stream.readline()
    if not first:
        return None
    raw_first = first if isinstance(first, bytes) else first.encode("utf-8")
    stripped = raw_first.strip()
    if stripped.startswith(b"{"):
        return json.loads(stripped.decode("utf-8"))
    headers: dict[str, str] = {}
    line = raw_first
    while True:
        decoded = line.decode("utf-8") if isinstance(line, bytes) else str(line)
        if decoded in {"\r\n", "\n", ""}:
            break
        if ":" in decoded:
            key, value = decoded.split(":", 1)
            headers[key.strip().lower()] = value.strip()
        nxt = stream.readline()
        if not nxt:
            return None
        line = nxt if isinstance(nxt, bytes) else nxt.encode("utf-8")
    length = int(headers.get("content-length") or "0")
    if length <= 0:
        return None
    body = stream.read(length)
    if isinstance(body, str):
        body = body.encode("utf-8")
    data = json.loads(body.decode("utf-8"))
    return data if isinstance(data, dict) else None


def write_message(stream: BinaryIO | TextIO | BufferedIOBase, payload: dict[str, Any]) -> None:
    body = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
    if hasattr(stream, "buffer"):
        stream = stream.buffer  # type: ignore[assignment]
    try:
        stream.write(body)  # type: ignore[arg-type]
    except TypeError:
        stream.write(body.decode("utf-8"))  # type: ignore[arg-type]
    stream.flush()


def handle_rpc(message: dict[str, Any]) -> dict[str, Any] | None:
    method = str(message.get("method") or "")
    msg_id = message.get("id")
    if method and msg_id is None:
        return None
    if method == "initialize":
        return _result(
            msg_id,
            {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": SERVER_NAME, "version": __version__},
            },
        )
    if method == "ping":
        return _result(msg_id, {})
    if method == "tools/list":
        return _result(msg_id, {"tools": TOOLS})
    if method == "tools/call":
        params = message.get("params") if isinstance(message.get("params"), dict) else {}
        try:
            return _result(msg_id, _call_tool(params))
        except (ValueError, OSError, TypeError):
            return _result(msg_id, _tool_error("invalid project configuration"))
    if method in {"notifications/initialized", "notifications/cancelled"}:
        return None
    return {
        "jsonrpc": "2.0",
        "id": msg_id,
        "error": {"code": -32601, "message": f"method not found: {method}"},
    }


def review_local(
    *,
    repo: str = ".",
    base: str | None = None,
    verify: bool = False,
    gates_only: bool = False,
    again: bool = False,
    full: bool = False,
) -> ReviewOutcome:
    try:
        root = find_repo(Path(repo).resolve())
    except GitError as exc:
        return ReviewOutcome(False, 3, "local", {"error": str(exc)})
    _load_project_env(root)
    hosted = _hosted_state()
    settings = load_settings(root)
    if gates_only:
        return _local_repo(
            root,
            settings,
            base=base,
            verify=verify,
            gates_only=True,
            again=again,
            full=full,
        )
    if hosted == "incomplete":
        return ReviewOutcome(
            False,
            3,
            "hosted",
            {"error": "hosted review needs SAYAGAKI_URL and SAYAGAKI_API_TOKEN for this project"},
        )
    if hosted == "ready":
        return _hosted_local(root, settings, base=base, gates_only=False, again=again)
    return _local_repo(
        root,
        settings,
        base=base,
        verify=verify,
        gates_only=gates_only,
        again=again,
        full=full,
    )


def review_diff(
    *,
    diff: str,
    repository: str = "local",
    branch: str = "HEAD",
    base_ref: str = "origin/main",
    head_sha: str = "unknown",
    gates_only: bool = False,
    again: bool = False,
    repo: str | None = None,
) -> ReviewOutcome:
    root: Path | None = None
    try:
        root = find_repo(Path(repo or ".").resolve())
    except GitError as exc:
        if repo:
            return ReviewOutcome(False, 3, "local", {"error": str(exc)})
    settings_root = root or Path.cwd()
    _load_project_env(settings_root)
    hosted = _hosted_state()
    settings = load_settings(settings_root)
    payload = {
        "diff": diff,
        "repository": _review_repository(repository, root),
        "branch": branch or "HEAD",
        "base_ref": base_ref or "origin/main",
        "head_sha": head_sha or "unknown",
        "gates_only": gates_only,
        "again": again,
        "json": True,
        "advisory": True,
    }
    if gates_only:
        return _local_diff(_advisory_settings(settings), payload)
    if hosted == "incomplete":
        return ReviewOutcome(
            False,
            3,
            "hosted",
            {"error": "hosted review needs SAYAGAKI_URL and SAYAGAKI_API_TOKEN for this project"},
        )
    if hosted == "ready":
        preview = diff_from_text(
            diff,
            repo=settings.repo,
            base_ref=base_ref or "origin/main",
            head_sha=head_sha or "unknown",
            branch=branch or "HEAD",
            max_chars=settings.max_diff_chars,
        )
        payload["diff"] = preview.text
        return _post_hosted(payload, client_truncated=preview.truncated)
    return _local_diff(_advisory_settings(settings), payload)


def _call_tool(params: dict[str, Any]) -> dict[str, Any]:
    name = str(params.get("name") or "")
    arguments = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
    if name == "review_local":
        outcome = review_local(
            repo=str(arguments.get("repo") or "."),
            base=_optional_str(arguments.get("base")),
            verify=_as_bool(arguments.get("verify")),
            gates_only=_as_bool(arguments.get("gates_only")),
            again=_as_bool(arguments.get("again")),
            full=_as_bool(arguments.get("full")),
        )
    elif name == "review_diff":
        diff = arguments.get("diff")
        if not isinstance(diff, str):
            return _tool_error("review_diff needs a unified diff")
        outcome = review_diff(
            diff=diff,
            repository=str(arguments.get("repository") or "local"),
            branch=str(arguments.get("branch") or "HEAD"),
            base_ref=str(arguments.get("base_ref") or "origin/main"),
            head_sha=str(arguments.get("head_sha") or "unknown"),
            gates_only=_as_bool(arguments.get("gates_only")),
            again=_as_bool(arguments.get("again")),
            repo=_optional_str(arguments.get("repo")),
        )
    else:
        return _tool_error(f"unknown tool: {name}")
    body = {"source": outcome.source, "code": outcome.code, **outcome.payload}
    text = json.dumps(body, indent=2) + "\n"
    result: dict[str, Any] = {
        "content": [{"type": "text", "text": text}],
        "structuredContent": body,
        "isError": not outcome.ok,
    }
    return result


def _hosted_local(
    repo: Path,
    settings: Settings,
    *,
    base: str | None,
    gates_only: bool,
    again: bool,
) -> ReviewOutcome:
    try:
        diff = collect_diff(repo, base=base, since=None, max_chars=settings.max_diff_chars)
    except GitError as exc:
        return ReviewOutcome(False, 3, "hosted", {"error": str(exc)})
    return _post_hosted(
        {
            "diff": diff.text,
            "repository": _repository_name(repo),
            "branch": diff.branch,
            "base_ref": diff.base_ref,
            "head_sha": diff.head_sha,
            "gates_only": gates_only,
            "again": again,
            "json": True,
            "advisory": True,
        },
        client_truncated=diff.truncated,
    )


def _local_repo(
    repo: Path,
    settings: Settings,
    *,
    base: str | None,
    verify: bool,
    gates_only: bool,
    again: bool,
    full: bool,
) -> ReviewOutcome:
    run_gate = bool(verify or (has_verify_target(repo) and not gates_only))
    previous_head = None
    if not full:
        state = load_state(settings.state_path)
        try:
            preview = collect_diff(repo, base=base, max_chars=settings.max_diff_chars)
        except GitError as exc:
            return ReviewOutcome(False, 3, "local", {"error": str(exc)})
        key = f"{preview.branch}|{preview.base_ref}"
        previous = (state.get("reviews") or {}).get(key) or {}
        previous_head = previous.get("last_head")
    try:
        diff = collect_diff(
            repo,
            base=base,
            since=None if full else previous_head,
            max_chars=settings.max_diff_chars,
        )
    except GitError as exc:
        return ReviewOutcome(False, 3, "local", {"error": str(exc)})
    client = None
    if not gates_only:
        mixed = _local_model_mixed_error()
        if mixed is not None:
            return mixed
        if not settings.api_key:
            return ReviewOutcome(
                False,
                3,
                "local",
                {
                    "error": (
                        "no OPENROUTER_API_KEY or OPENAI_API_KEY for this project. "
                        "Use gates_only or set a key."
                    )
                },
            )
        client = HttpChatClient(settings)
    try:
        appraisal = run_review(
            settings,
            diff,
            client,
            verify=run_gate,
            gates_only=gates_only,
            again=again,
        )
    except (RoundLimit, SpendLimit) as exc:
        return ReviewOutcome(False, 3, "local", {"error": str(exc)})
    except RuntimeError as exc:
        return ReviewOutcome(False, 4, "local", {"error": str(exc)})
    payload = json.loads(render_json(appraisal))
    code = 2 if appraisal.verdict == "request_changes" else 0
    return ReviewOutcome(True, code, "local", payload)


def _local_diff(settings: Settings, payload: dict[str, Any]) -> ReviewOutcome:
    diff = diff_from_text(
        str(payload.get("diff") or ""),
        repo=settings.repo,
        base_ref=str(payload.get("base_ref") or "origin/main"),
        head_sha=str(payload.get("head_sha") or "unknown"),
        branch=str(payload.get("branch") or "HEAD"),
        max_chars=settings.max_diff_chars,
    )
    gates_only = bool(payload.get("gates_only"))
    client = None
    if not gates_only:
        mixed = _local_model_mixed_error()
        if mixed is not None:
            return mixed
        if not settings.api_key:
            return ReviewOutcome(
                False,
                3,
                "local",
                {
                    "error": (
                        "no OPENROUTER_API_KEY or OPENAI_API_KEY for this project. "
                        "Use gates_only or set a key."
                    )
                },
            )
        client = HttpChatClient(settings)
    try:
        appraisal = run_review(
            settings,
            diff,
            client,
            verify=False,
            gates_only=gates_only,
            again=bool(payload.get("again")),
        )
    except (RoundLimit, SpendLimit) as exc:
        return ReviewOutcome(False, 3, "local", {"error": str(exc)})
    except RuntimeError as exc:
        return ReviewOutcome(False, 4, "local", {"error": str(exc)})
    body = json.loads(render_json(appraisal))
    code = 2 if appraisal.verdict == "request_changes" else 0
    return ReviewOutcome(True, code, "local", body)


def _hosted_url_error(url: str) -> str | None:
    try:
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
    except ValueError:
        return "hosted review URL must use HTTPS, or HTTP on loopback"
    if parsed.scheme == "https" and host:
        return None
    if parsed.scheme == "http" and host in {"127.0.0.1", "localhost", "::1"}:
        return None
    return "hosted review URL must use HTTPS, or HTTP on loopback"


def _post_hosted(payload: dict[str, Any], *, client_truncated: bool = False) -> ReviewOutcome:
    base = os.environ.get("SAYAGAKI_URL", "").strip().rstrip("/")
    token = os.environ.get("SAYAGAKI_API_TOKEN", "").strip()
    url_error = _hosted_url_error(base)
    if url_error:
        return ReviewOutcome(False, 3, "hosted", {"error": url_error})
    timeout_raw = os.environ.get("SAYAGAKI_TIMEOUT", "").strip() or "180"
    try:
        timeout = float(timeout_raw)
    except ValueError:
        timeout = 180.0
    if client_truncated:
        payload = dict(payload)
        payload["client_truncated"] = True
        payload["reviewed_chars"] = len(str(payload.get("diff") or ""))
    try:
        response = httpx.post(
            f"{base}/v1/review",
            json=payload,
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            },
            timeout=timeout,
            trust_env=False,
        )
    except httpx.HTTPError:
        return ReviewOutcome(False, 4, "hosted", {"error": "hosted review request failed"})
    text = response.text
    parsed: dict[str, Any]
    try:
        data = json.loads(text) if text.strip() else {}
        parsed = data if isinstance(data, dict) else {"body": text}
    except json.JSONDecodeError:
        parsed = {"body": text}
    if response.status_code == 200:
        if client_truncated:
            parsed["truncated"] = bool(parsed.get("truncated")) or client_truncated
        code = 2 if parsed.get("verdict") == "request_changes" else 0
        return ReviewOutcome(True, code, "hosted", parsed)
    error = str(parsed.get("error") or f"hosted review failed ({response.status_code})")
    if response.status_code in {409, 429}:
        return ReviewOutcome(False, 3, "hosted", {"error": error})
    if response.status_code in {401, 403}:
        return ReviewOutcome(False, 3, "hosted", {"error": "hosted review unauthorized"})
    if response.status_code == 503:
        return ReviewOutcome(False, 3, "hosted", {"error": error})
    return ReviewOutcome(False, 4, "hosted", {"error": error})


def _hosted_state() -> str:
    url = os.environ.get("SAYAGAKI_URL", "").strip()
    token = os.environ.get("SAYAGAKI_API_TOKEN", "").strip()
    if url and token:
        if _hosted_pair_mixed():
            return "incomplete"
        return "ready"
    if url or token:
        return "incomplete"
    return "local"


def _hosted_pair_mixed() -> bool:
    url_from_project = project_loaded_key("SAYAGAKI_URL")
    token_from_project = project_loaded_key("SAYAGAKI_API_TOKEN")
    return url_from_project != token_from_project


def _model_pair_mixed() -> bool:
    if os.environ.get("OPENROUTER_API_KEY", "").strip():
        key_from_project = project_loaded_key("OPENROUTER_API_KEY")
    else:
        key_from_project = project_loaded_key("OPENAI_API_KEY")
    if not os.environ.get("OPENAI_BASE_URL", "").strip():
        return False
    url_from_project = project_loaded_key("OPENAI_BASE_URL")
    return key_from_project != url_from_project


def _local_model_mixed_error() -> ReviewOutcome | None:
    if not _model_pair_mixed():
        return None
    return ReviewOutcome(
        False,
        3,
        "local",
        {
            "error": (
                "OPENAI_BASE_URL and the model API key must both come from this "
                "project's .env or both from the launch environment"
            ),
        },
    )


def _load_project_env(repo: Path) -> None:
    apply_project_env(repo)


def _advisory_settings(settings: Settings) -> Settings:
    spend = settings.spend_dir if settings.spend_dir is not None else settings.spend_path.parent
    if settings.state_dir is not None:
        parts = settings.state_dir.parts
        advisory_state = (
            settings.state_dir
            if "__advisory__" in parts
            else settings.state_dir / "__advisory__" / "local"
        )
    else:
        advisory_state = settings.repo / ".sayagaki" / "__advisory__" / "local"
    return replace(
        settings,
        state_dir=advisory_state,
        spend_dir=spend,
    )


def _review_repository(requested: str, root: Path | None) -> str:
    name = (requested or "").strip()
    if _looks_like_repo_slug(name):
        return name
    return _bound_repository(root)


def _looks_like_repo_slug(name: str) -> bool:
    if name.count("/") != 1 or ".." in name:
        return False
    owner, repo = name.split("/", 1)
    return bool(owner.strip()) and bool(repo.strip())


def _bound_repository(root: Path | None) -> str:
    if root is not None:
        return _repository_name(root)
    return Path.cwd().name or "local"


def _repository_name(repo: Path) -> str:
    url = git(repo, "remote", "get-url", "origin", check=False).strip()
    if not url:
        return repo.name
    cleaned = url.rstrip("/")
    if cleaned.endswith(".git"):
        cleaned = cleaned[:-4]
    if "://" in cleaned:
        path = cleaned.split("://", 1)[1]
        path = path.split("/", 1)[1] if "/" in path else path
    elif ":" in cleaned:
        path = cleaned.split(":", 1)[1]
    else:
        path = cleaned
    path = path.strip("/")
    return path or repo.name


def _result(msg_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": msg_id, "result": result}


def _tool_error(message: str) -> dict[str, Any]:
    body = {"error": message, "code": 3}
    return {
        "content": [{"type": "text", "text": json.dumps(body, indent=2) + "\n"}],
        "structuredContent": body,
        "isError": True,
    }


def _as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return bool(value)


def _optional_str(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None

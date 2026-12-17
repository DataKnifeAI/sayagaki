"""GitHub Actions client for hosted review and pull request publication."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any


def require_publisher() -> None:
    """Fail closed when this process is not running the trusted publisher package."""
    from sayagaki import approval

    helper = getattr(approval, "publish_github_review", None)
    if helper is None:
        raise ImportError("sayagaki.approval.publish_github_review is missing from the publisher")


def github_install() -> int:
    """Install the trusted Sayagaki publisher checkout (editable) and verify the CLI."""
    path = os.environ.get("SAYAGAKI_PUBLISHER_PATH", "").strip()
    if not path:
        print("Set SAYAGAKI_PUBLISHER_PATH to the trusted Sayagaki publisher checkout.")
        return 1
    publisher = Path(path).resolve()
    if not (publisher / "pyproject.toml").is_file():
        print(f"Publisher checkout is missing pyproject.toml: {publisher}")
        return 1
    if not _pip_available():
        subprocess.run(_python_m("ensurepip", "--upgrade"), check=True)
    subprocess.run(
        _python_m("pip", "install", "-e", str(publisher)),
        check=True,
    )
    subprocess.run(
        _python_m("sayagaki", "github-review", "--help"),
        check=True,
        stdout=subprocess.DEVNULL,
    )
    subprocess.run(
        _python_m("sayagaki", "github-command", "--help"),
        check=True,
        stdout=subprocess.DEVNULL,
    )
    require_publisher()
    return 0


def github_check_config() -> int:
    """Require hosted reviewer URL and token before a review job calls the service."""
    url = os.environ.get("SAYAGAKI_URL", "").strip()
    token = os.environ.get("SAYAGAKI_API_TOKEN", "").strip()
    if not url or not token:
        print("Set SAYAGAKI_URL and SAYAGAKI_API_TOKEN before the review job can run.")
        return 1
    return 0


def _python_m(*args: str) -> list[str]:
    """Child interpreters ignore cwd so a PR checkout cannot supply pip or sayagaki."""
    return [sys.executable, "-P", "-m", *args]


def _pip_available() -> bool:
    try:
        subprocess.run(
            _python_m("pip", "--version"),
            check=True,
            capture_output=True,
        )
        return True
    except subprocess.CalledProcessError:
        return False


def github_review(*, replay: bool = False) -> int:
    require_publisher()
    url = os.environ.get("SAYAGAKI_URL", "").strip()
    token = os.environ.get("SAYAGAKI_API_TOKEN", "").strip()
    if not url or not token:
        print("Set SAYAGAKI_URL and SAYAGAKI_API_TOKEN before the review job can run.")
        return 1

    review_path = Path(os.environ["REVIEW_JSON"])
    if review_path.exists():
        review_path.unlink()

    expected = (os.environ.get("HEAD_SHA") or "").strip()
    try:
        checked_out = _git("rev-parse", "HEAD")
        if expected and expected != "unknown" and checked_out != expected:
            print(
                f"Checked-out commit {checked_out[:12]} does not match "
                f"the appraisal head {expected[:12]}."
            )
            return 1
        base_ref = os.environ.get("BASE_REF") or "main"
        _git("fetch", "origin", base_ref)
        diff = _git("diff", "--no-color", f"origin/{base_ref}...HEAD")
    except subprocess.CalledProcessError as exc:
        print((exc.stderr or str(exc)).strip())
        return 1
    payload: dict[str, Any] = {
        "repository": os.environ.get("GITHUB_REPOSITORY", "local"),
        "branch": os.environ.get("GITHUB_HEAD_REF")
        or os.environ.get("GITHUB_REF_NAME")
        or "HEAD",
        "base_ref": f"origin/{base_ref}",
        "head_sha": expected or checked_out or "unknown",
        "diff": diff,
        "json": True,
    }
    pull_request = _event_pull_request_number()
    if pull_request.isdigit():
        payload["pull_request"] = pull_request
    endpoint = url.rstrip("/") + "/v1/review"
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }
    replay = replay or os.environ.get("REPLAY", "false").lower() == "true"
    again = os.environ.get("AGAIN", "false").lower() == "true"
    payload["again"] = again
    recovery = os.environ.get("RECOVERY", "false").lower() == "true"
    payload["recovery"] = recovery
    reason = os.environ.get("REVIEW_REASON", "").strip()
    if reason:
        payload["reason"] = reason
    if replay:
        payload["replay"] = True
    request = urllib.request.Request(
        endpoint,
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=300) as response:
            body = response.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        try:
            err_data = json.loads(body)
        except json.JSONDecodeError:
            err_data = None
        if exc.code == 429:
            reason = ""
            if isinstance(err_data, dict):
                reason = str(err_data.get("error") or err_data.get("summary") or "")
            skipped = {
                "verdict": "skipped",
                "summary": reason or "Review skipped by the spend cap.",
                "head_sha": expected or checked_out or "unknown",
                "findings": [],
                "calls": [],
            }
            review_path.write_text(json.dumps(skipped), encoding="utf-8")
            print(skipped["summary"])
            return 0
        if isinstance(err_data, dict) and str(err_data.get("verdict") or "") == "error":
            review_path.unlink(missing_ok=True)
            print(err_data.get("summary") or body)
            return 1
        review_path.write_text(body, encoding="utf-8")
        print(body)
        return 1
    except TimeoutError:
        print("Hosted review timed out after 300s.")
        return 1
    except urllib.error.URLError as exc:
        reason = exc.reason if isinstance(exc.reason, BaseException) else exc
        if isinstance(reason, TimeoutError) or "timed out" in str(exc).lower():
            print("Hosted review timed out after 300s.")
            return 1
        print(str(exc))
        return 1

    data = json.loads(body)
    pr_head = os.environ.get("PR_HEAD_SHA", "").strip()
    appraisal_head = str(data.get("head_sha") or "").strip()
    if (
        pr_head
        and appraisal_head
        and appraisal_head != "unknown"
        and pr_head != appraisal_head
    ):
        print(
            f"Appraisal is for {appraisal_head[:12]} but the pull request head is {pr_head[:12]}."
        )
        return 1
    review_path.write_text(body, encoding="utf-8")
    print(data.get("summary") or body)
    for item in data.get("findings") or []:
        if not isinstance(item, dict):
            continue
        print(f"{item.get('severity')} {item.get('path')}:{item.get('line')} {item.get('title')}")
    # request_changes is a published review. Merge stays gated by that review,
    # not by a failed CI job. Infra and bad responses still return 1.
    if data.get("verdict") in {"comment", "request_changes", "skipped", ""}:
        return 0
    return 1


def github_publish() -> int:
    require_publisher()
    review_path = Path(os.environ["REVIEW_JSON"])
    if not review_path.is_file() or review_path.stat().st_size == 0:
        print("No appraisal payload to submit.")
        return 0
    data = json.loads(review_path.read_text(encoding="utf-8"))
    if str(data.get("verdict") or "") == "error":
        print("Skipping GitHub review submission for error appraisal.")
        return 0
    from sayagaki.approval import finding_key, publish_github_review

    repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    token = os.environ.get("GH_TOKEN", "").strip()
    if not repo or not token:
        print("Set GITHUB_REPOSITORY and GH_TOKEN before publishing a review.")
        return 1
    headers = _github_headers(token)
    comments: list[dict[str, Any]] = []
    open_threads: list[dict[str, Any]] = []
    try:
        number = _pull_request_number(repo, token)
        if not number:
            print("No pull request found for this review publish.")
            return 1
        files = _pull_request_files(repo, number, headers)
        open_threads = _sayagaki_threads(repo, number, headers)
    except urllib.error.HTTPError as exc:
        print(exc.read().decode("utf-8", errors="replace"))
        return 1
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, ValueError) as exc:
        print(str(exc))
        return 1
    comments = _review_comments(data, files, open_threads)
    label, payload, kind = publish_github_review(
        data,
        approve=os.environ.get("APPROVE", "true").lower() == "true",
        pr_head_sha=_pr_head_sha(),
        comments=comments or None,
    )
    print(label)
    if kind == "review":
        url = f"https://api.github.com/repos/{repo}/pulls/{number}/reviews"
    else:
        url = f"https://api.github.com/repos/{repo}/issues/{number}/comments"
    submitted, cause = _post_github(url, headers, payload)
    if not submitted and kind == "review" and payload.get("comments"):
        # A rejected inline comment must not drop the review event.
        fallback = dict(payload)
        fallback.pop("comments", None)
        submitted, cause = _post_github(url, headers, fallback)
    if (
        not submitted
        and cause == "http"
        and kind == "review"
        and payload.get("event") == "APPROVE"
    ):
        # Org policy can reject APPROVE. A COMMENT stamp is not an approval.
        # Network/timeout failures stay infra (exit 1).
        comment_payload = {key: value for key, value in payload.items() if key != "comments"}
        comment_payload["event"] = "COMMENT"
        body = str(comment_payload.get("body") or "").strip()
        notice = (
            "GitHub rejected the approve review. This comment is the stamp; "
            "it does not approve the pull request."
        )
        comment_payload["body"] = f"{notice}\n\n{body}".strip()
        submitted, _cause = _post_github(url, headers, comment_payload)
    if not submitted:
        return 1
    if kind == "review":
        keep = {
            finding_key(item)
            for item in (data.get("findings") or [])
            if isinstance(item, dict) and item.get("blocking")
        }
        if label == "APPROVE":
            keep = set()
        elif label == "REQUEST_CHANGES":
            try:
                _post_unplaced_blocking_comments(
                    repo,
                    number,
                    headers,
                    data,
                    files,
                    open_threads,
                    comments,
                )
            except urllib.error.HTTPError as exc:
                print(exc.read().decode("utf-8", errors="replace"))
                return 1
            except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, ValueError) as exc:
                print(str(exc))
                return 1
        try:
            _resolve_stale_threads(headers, open_threads, keep)
        except urllib.error.HTTPError as err:
            print(err.read().decode("utf-8", errors="replace"))
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, ValueError) as err:
            print(str(err))
    return 0


def github_command() -> int:
    """Dismiss stored findings from an @sayagaki comment, or start a recovery review."""
    require_publisher()
    event_path = os.environ.get("GITHUB_EVENT_PATH", "").strip()
    if not event_path or not Path(event_path).is_file():
        print("Set GITHUB_EVENT_PATH to a GitHub event payload.")
        return 1
    try:
        event = json.loads(Path(event_path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        print("GitHub event payload is not valid JSON.")
        return 1
    if not isinstance(event, dict):
        print("GitHub event payload is not an object.")
        return 1
    from sayagaki.github_command import fingerprints_to_close, parse_review_command

    command = parse_review_command(event)
    if command is None:
        print("No Sayagaki command in this comment.")
        return 0
    url = os.environ.get("SAYAGAKI_URL", "").strip()
    token = os.environ.get("SAYAGAKI_API_TOKEN", "").strip()
    repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    gh_token = os.environ.get("GH_TOKEN", "").strip()
    if not url or not token:
        print("Set SAYAGAKI_URL and SAYAGAKI_API_TOKEN before the review job can run.")
        return 1
    if not repo or not gh_token:
        print("Set GITHUB_REPOSITORY and GH_TOKEN before handling a review command.")
        return 1
    review_json = os.environ.get("REVIEW_JSON", "").strip()
    if not review_json:
        print("Set REVIEW_JSON before handling a review command.")
        return 1
    review_path = Path(review_json)
    headers = _github_headers(gh_token)
    try:
        pull = _github_json(
            f"https://api.github.com/repos/{repo}/pulls/{command.pull_request}",
            headers,
        )
    except urllib.error.HTTPError as exc:
        print(exc.read().decode("utf-8", errors="replace"))
        return 1
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, ValueError) as exc:
        print(str(exc))
        return 1
    if not isinstance(pull, dict):
        print("No pull request found for this review command.")
        return 1
    head = pull.get("head") if isinstance(pull.get("head"), dict) else {}
    base = pull.get("base") if isinstance(pull.get("base"), dict) else {}
    head_sha = str(head.get("sha") or "").strip() or _pr_head_sha()
    branch = (
        str(head.get("ref") or "").strip()
        or os.environ.get("GITHUB_HEAD_REF", "").strip()
        or "HEAD"
    )
    base_ref = (
        os.environ.get("BASE_REF", "").strip()
        or str(base.get("ref") or "").strip()
        or "main"
    )
    os.environ["PR_NUMBER"] = command.pull_request
    os.environ["PR_HEAD_SHA"] = head_sha
    os.environ["HEAD_SHA"] = head_sha
    os.environ["GITHUB_HEAD_REF"] = branch
    if not os.environ.get("BASE_REF", "").strip():
        os.environ["BASE_REF"] = base_ref
    if command.action == "review":
        os.environ["AGAIN"] = "true"
        os.environ["RECOVERY"] = "true"
        if command.reason:
            os.environ["REVIEW_REASON"] = command.reason
        try:
            _git("fetch", "origin", f"pull/{command.pull_request}/head")
            _git("checkout", "--detach", "FETCH_HEAD")
        except subprocess.CalledProcessError as exc:
            print((exc.stderr or str(exc)).strip())
            return 1
        result = github_review()
        if result != 0:
            return result
        return github_publish()
    try:
        threads = _sayagaki_threads(repo, command.pull_request, headers)
    except urllib.error.HTTPError as exc:
        print(exc.read().decode("utf-8", errors="replace"))
        return 1
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, ValueError) as exc:
        print(str(exc))
        return 1
    fingerprints = fingerprints_to_close(command, threads)
    if command.scope == "thread" and not fingerprints:
        print("No Sayagaki thread for this reply.")
        return 0
    payload: dict[str, Any] = {
        "repository": repo,
        "branch": branch,
        "base_ref": f"origin/{base_ref.removeprefix('origin/')}",
        "head_sha": head_sha or "unknown",
        "fingerprints": sorted(fingerprints),
        "dismiss_all": command.action == "approve" or command.scope == "all",
        "pull_request": command.pull_request,
        "json": True,
    }
    request = urllib.request.Request(
        url.rstrip("/") + "/v1/command",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=180) as response:
            body = response.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        print(exc.read().decode("utf-8", errors="replace"))
        return 1
    except (urllib.error.URLError, TimeoutError) as exc:
        print(str(exc))
        return 1
    review_path.write_text(body, encoding="utf-8")
    print(body)
    return github_publish()


def _event_pull_request_number() -> str:
    raw = os.environ.get("PR_NUMBER", "").strip()
    if raw:
        return raw
    event_path = os.environ.get("GITHUB_EVENT_PATH", "").strip()
    if not event_path or not Path(event_path).is_file():
        return ""
    try:
        event = json.loads(Path(event_path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return ""
    if not isinstance(event, dict):
        return ""
    pull = event.get("pull_request")
    if isinstance(pull, dict) and pull.get("number"):
        return str(pull["number"])
    if event.get("number") and event.get("pull_request") is not None:
        return str(event["number"])
    return ""


def _pr_head_sha() -> str:
    return (
        os.environ.get("PR_HEAD_SHA", "").strip()
        or os.environ.get("HEAD_SHA", "").strip()
        or os.environ.get("GITHUB_SHA", "").strip()
    )


def _post_github(url: str, headers: dict[str, str], payload: dict[str, Any]) -> tuple[bool, str]:
    request = urllib.request.Request(
        url, data=json.dumps(payload).encode("utf-8"), headers=headers, method="POST"
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            response.read()
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace").strip() or "(empty body)"
        print(f"GitHub HTTP {exc.code}: {body}")
        return False, "http"
    except (urllib.error.URLError, TimeoutError) as exc:
        print(str(exc))
        return False, "infra"
    return True, "ok"


def _github_headers(token: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "Content-Type": "application/json",
        "X-GitHub-Api-Version": "2022-11-28",
    }


def _github_json(
    url: str, headers: dict[str, str], *, payload: dict[str, Any] | None = None
) -> Any:
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        url, data=data, headers=headers, method="GET" if payload is None else "POST"
    )
    with urllib.request.urlopen(request, timeout=60) as response:
        body = response.read().decode("utf-8")
    return json.loads(body) if body else None


def _pull_request_number(repo: str, token: str) -> str:
    raw = os.environ.get("PR_NUMBER", "").strip()
    if raw:
        return raw
    event_path = os.environ.get("GITHUB_EVENT_PATH", "").strip()
    if event_path and Path(event_path).is_file():
        try:
            event = json.loads(Path(event_path).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            event = {}
        if isinstance(event, dict):
            pull = event.get("pull_request")
            if isinstance(pull, dict) and pull.get("number"):
                return str(pull["number"])
            if event.get("number") and event.get("pull_request") is not None:
                return str(event["number"])
    sha = _pr_head_sha()
    if not sha:
        return ""
    headers = _github_headers(token)
    query = urllib.parse.urlencode({"state": "open", "per_page": "100"})
    pulls = _github_json(
        f"https://api.github.com/repos/{repo}/pulls?{query}", headers
    )
    if not isinstance(pulls, list):
        return ""
    matches = [
        str(item.get("number"))
        for item in pulls
        if isinstance(item, dict)
        and isinstance(item.get("head"), dict)
        and str(item["head"].get("sha") or "") == sha
        and item.get("number")
    ]
    return matches[0] if len(matches) == 1 else ""


def _pull_request_files(
    repo: str, number: str, headers: dict[str, str]
) -> dict[str, dict[str, Any]]:
    files: dict[str, dict[str, Any]] = {}
    page = 1
    while True:
        query = urllib.parse.urlencode({"per_page": "100", "page": str(page)})
        batch = _github_json(
            f"https://api.github.com/repos/{repo}/pulls/{number}/files?{query}",
            headers,
        )
        if not isinstance(batch, list) or not batch:
            break
        for item in batch:
            if isinstance(item, dict) and item.get("filename"):
                files[str(item["filename"])] = item
        if len(batch) < 100:
            break
        page += 1
    return files


def right_lines_from_patch(patch: str) -> set[int]:
    """Return RIGHT-side line numbers that GitHub will accept for a review comment."""
    lines: set[int] = set()
    new_line = 0
    for raw in (patch or "").splitlines():
        if raw.startswith("@@"):
            try:
                plus = raw.split("+", 1)[1]
                start = plus.split(",", 1)[0].split(" ", 1)[0]
                new_line = int(start)
            except (IndexError, ValueError):
                new_line = 0
            continue
        if not new_line or raw.startswith("\\") or raw.startswith("-"):
            continue
        lines.add(new_line)
        new_line += 1
    return lines


def _review_comments(
    payload: dict,
    files: dict[str, dict[str, Any]],
    open_threads: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    from sayagaki.approval import finding_comment_body, finding_key

    already = {
        str(thread.get("key") or "")
        for thread in open_threads
        if not thread.get("resolved") and thread.get("key")
    }
    comments: list[dict[str, Any]] = []
    for item in payload.get("findings") or []:
        if not isinstance(item, dict) or not item.get("blocking"):
            continue
        key = finding_key(item)
        if key in already:
            continue
        path = str(item.get("path") or "").strip()
        file_info = files.get(path)
        if not file_info:
            continue
        body = finding_comment_body(item)
        try:
            line = int(item.get("line") or 0)
        except (TypeError, ValueError):
            line = 0
        right = right_lines_from_patch(str(file_info.get("patch") or ""))
        if line and line in right:
            comments.append(
                {
                    "path": path,
                    "body": body,
                    "line": line,
                    "side": "RIGHT",
                }
            )
    return comments


def _sayagaki_threads(
    repo: str, number: str, headers: dict[str, str]
) -> list[dict[str, Any]]:
    owner, name = repo.split("/", 1)
    threads: list[dict[str, Any]] = []
    cursor = None
    while True:
        data = _github_json(
            "https://api.github.com/graphql",
            headers,
            payload={
                "query": """
                query($owner: String!, $name: String!, $number: Int!, $cursor: String) {
                  repository(owner: $owner, name: $name) {
                    pullRequest(number: $number) {
                      reviewThreads(first: 100, after: $cursor) {
                        pageInfo { hasNextPage endCursor }
                        nodes {
                          id
                          isResolved
                          comments(first: 20) {
                            nodes { databaseId body author { login } }
                          }
                        }
                      }
                    }
                  }
                }
                """,
                "variables": {
                    "owner": owner,
                    "name": name,
                    "number": int(number),
                    "cursor": cursor,
                },
            },
        )
        if isinstance(data, dict) and data.get("errors"):
            raise ValueError(str(data.get("errors")))
        pull = (
            ((data or {}).get("data") or {})
            .get("repository", {})
            .get("pullRequest", {})
        )
        block = (pull or {}).get("reviewThreads") or {}
        for node in block.get("nodes") or []:
            if not isinstance(node, dict):
                continue
            key = _thread_key(node)
            if not key:
                continue
            comment_ids: list[int] = []
            for comment in ((node.get("comments") or {}).get("nodes")) or []:
                if not isinstance(comment, dict):
                    continue
                try:
                    comment_ids.append(int(comment.get("databaseId")))
                except (TypeError, ValueError):
                    continue
            threads.append(
                {
                    "id": node.get("id"),
                    "resolved": bool(node.get("isResolved")),
                    "key": key,
                    "comment_ids": comment_ids,
                }
            )
        info = block.get("pageInfo") or {}
        if not info.get("hasNextPage"):
            break
        cursor = info.get("endCursor")
        if not cursor:
            break
    return threads


def _thread_key(node: dict[str, Any]) -> str:
    comments = ((node.get("comments") or {}).get("nodes")) or []
    for comment in comments:
        if not isinstance(comment, dict):
            continue
        author = str(((comment.get("author") or {}).get("login")) or "")
        if author not in {
            "github-actions",
            "github-actions[bot]",
            "dkai-sayagaki",
            "dkai-sayagaki[bot]",
        }:
            continue
        body = str(comment.get("body") or "")
        start = body.find("<!-- sayagaki:")
        end = body.find(" -->", start)
        if start >= 0 and end > start:
            return body[start + len("<!-- sayagaki:") : end].strip()
    return ""


def _post_unplaced_blocking_comments(
    repo: str,
    number: str,
    headers: dict[str, str],
    payload: dict,
    files: dict[str, dict[str, Any]],
    open_threads: list[dict[str, Any]],
    placed: list[dict[str, Any]],
) -> None:
    """Open resolvable file threads for blocking findings the review could not place."""
    from sayagaki.approval import finding_comment_body, finding_key

    if not files:
        return
    already = {
        str(thread.get("key") or "")
        for thread in open_threads
        if not thread.get("resolved") and thread.get("key")
    }
    placed_keys = set()
    for comment in placed:
        body = str(comment.get("body") or "")
        start = body.find("<!-- sayagaki:")
        end = body.find(" -->", start)
        if start >= 0 and end > start:
            placed_keys.add(body[start + len("<!-- sayagaki:") : end].strip())
    anchor = next(iter(files))
    commit_id = str(payload.get("head_sha") or _pr_head_sha()).strip()
    if not commit_id or commit_id == "unknown":
        return
    url = f"https://api.github.com/repos/{repo}/pulls/{number}/comments"
    for item in payload.get("findings") or []:
        if not isinstance(item, dict) or not item.get("blocking"):
            continue
        key = finding_key(item)
        if key in already or key in placed_keys:
            continue
        path = str(item.get("path") or "").strip()
        target = path if path in files else anchor
        posted = {
            "body": finding_comment_body(item),
            "commit_id": commit_id,
            "path": target,
            "subject_type": "file",
        }
        if not _post_github(url, headers, posted)[0]:
            raise ValueError(f"could not open a review thread for {key}")


def _resolve_stale_threads(
    headers: dict[str, str],
    threads: list[dict[str, Any]],
    keep: set[str],
) -> None:
    for thread in threads:
        key = str(thread.get("key") or "")
        thread_id = str(thread.get("id") or "")
        if not thread_id or thread.get("resolved") or key in keep:
            continue
        try:
            result = _github_json(
                "https://api.github.com/graphql",
                headers,
                payload={
                    "query": """
                    mutation($id: ID!) {
                      resolveReviewThread(input: {threadId: $id}) {
                        thread { isResolved }
                      }
                    }
                    """,
                    "variables": {"id": thread_id},
                },
            )
        except urllib.error.HTTPError as err:
            print(err.read().decode("utf-8", errors="replace"))
            continue
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, ValueError) as err:
            print(str(err))
            continue
        if isinstance(result, dict) and result.get("errors"):
            print(result.get("errors"))
            continue


def _review_repo() -> Path:
    """Git cwd for the pull request checkout, not the publisher process directory."""
    raw = (os.environ.get("GITHUB_WORKSPACE") or os.environ.get("REVIEW_REPO") or "").strip()
    return Path(raw) if raw else Path.cwd()


def _git(*args: str) -> str:
    completed = subprocess.run(
        ["git", *args],
        check=True,
        capture_output=True,
        text=True,
        cwd=_review_repo(),
    )
    return completed.stdout.strip()

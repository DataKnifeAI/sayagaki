"""GitHub Actions client for hosted review and pull request publication."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import urllib.error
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


def github_review() -> int:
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
    endpoint = url.rstrip("/") + "/v1/review"
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }
    retry_sync = os.environ.get("GITHUB_EVENT_ACTION") == "synchronize"
    again = os.environ.get("AGAIN", "false").lower() == "true"
    body = ""
    while True:
        payload["again"] = again
        request = urllib.request.Request(
            endpoint,
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=180) as response:
                body = response.read().decode("utf-8")
            break
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            if retry_sync and not again and "review rounds" in body:
                again = True
                continue
            try:
                err_data = json.loads(body)
            except json.JSONDecodeError:
                err_data = None
            if isinstance(err_data, dict) and str(err_data.get("verdict") or "") == "error":
                review_path.unlink(missing_ok=True)
                print(err_data.get("summary") or body)
                return 1
            review_path.write_text(body, encoding="utf-8")
            print(body)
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
    if data.get("verdict") == "request_changes":
        return 2
    if data.get("verdict") not in {"comment", ""}:
        return 1
    return 0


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
    from sayagaki.approval import publish_github_review

    label, payload, kind = publish_github_review(
        data,
        approve=os.environ.get("APPROVE", "true").lower() == "true",
        pr_head_sha=os.environ.get("PR_HEAD_SHA", ""),
    )
    print(label)
    repo = os.environ["GITHUB_REPOSITORY"]
    number = os.environ["PR_NUMBER"]
    headers = {
        "Authorization": f"Bearer {os.environ['GH_TOKEN']}",
        "Accept": "application/vnd.github+json",
        "Content-Type": "application/json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if kind == "review":
        url = f"https://api.github.com/repos/{repo}/pulls/{number}/reviews"
    else:
        url = f"https://api.github.com/repos/{repo}/issues/{number}/comments"
    request = urllib.request.Request(
        url, data=json.dumps(payload).encode("utf-8"), headers=headers, method="POST"
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            response.read()
    except urllib.error.HTTPError as exc:
        print(exc.read().decode("utf-8", errors="replace"))
        return 1
    return 0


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

import io
import json
import os
import subprocess
import sys
import urllib.error
from pathlib import Path

import pytest

from sayagaki.github_ci import (
    _python_m,
    _review_comments,
    github_check_config,
    github_install,
    github_publish,
    github_review,
    require_publisher,
    right_lines_from_patch,
)

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS_ROOT = ROOT.parent / "github-workflows"


def test_require_publisher_imports_helper() -> None:
    require_publisher()


def test_child_interpreters_use_safe_path() -> None:
    assert _python_m("pip", "--version")[1:3] == ["-P", "-m"]


def test_github_check_config_requires_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SAYAGAKI_URL", raising=False)
    monkeypatch.delenv("SAYAGAKI_API_TOKEN", raising=False)
    assert github_check_config() == 1
    monkeypatch.setenv("SAYAGAKI_URL", "http://example.invalid")
    monkeypatch.setenv("SAYAGAKI_API_TOKEN", "token")
    assert github_check_config() == 0


def test_github_install_requires_publisher_path(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SAYAGAKI_PUBLISHER_PATH", raising=False)
    assert github_install() == 1


def test_github_install_starts_without_package_dependencies() -> None:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(ROOT / "src")
    env.pop("SAYAGAKI_PUBLISHER_PATH", None)
    completed = subprocess.run(
        [sys.executable, "-S", "-m", "sayagaki", "github-install"],
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )
    assert completed.returncode == 1
    assert "SAYAGAKI_PUBLISHER_PATH" in completed.stdout
    assert "dotenv" not in completed.stderr


def test_github_review_help_runs_without_package_dependencies() -> None:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(ROOT / "src")
    completed = subprocess.run(
        [sys.executable, "-S", "-P", "-m", "sayagaki", "github-review", "--help"],
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )
    assert completed.returncode == 0
    assert "dotenv" not in completed.stderr
    assert "httpx" not in completed.stderr
    assert "github-review" in completed.stdout


def test_github_command_help_runs_without_package_dependencies() -> None:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(ROOT / "src")
    completed = subprocess.run(
        [sys.executable, "-S", "-P", "-m", "sayagaki", "github-command", "--help"],
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )
    assert completed.returncode == 0
    assert "dotenv" not in completed.stderr
    assert "httpx" not in completed.stderr


def test_github_check_config_runs_without_package_dependencies() -> None:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(ROOT / "src")
    env["SAYAGAKI_URL"] = "http://example.invalid"
    env["SAYAGAKI_API_TOKEN"] = "token"
    completed = subprocess.run(
        [sys.executable, "-S", "-P", "-m", "sayagaki", "github-check-config"],
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )
    assert completed.returncode == 0
    assert "dotenv" not in completed.stderr
    assert "httpx" not in completed.stderr


def test_sayagaki_review_caller_points_at_sunobe() -> None:
    text = (ROOT / ".github/workflows/review.yml").read_text(encoding="utf-8")
    assert (
        "DataKnifeAI/sunobe/.github/workflows/sayagaki-review.yml@main"
        in text
    )
    assert "DataKnifeAI/github-workflows/" not in text
    assert "reusable-sayagaki-review.yml" not in text
    assert "sayagaki_ref:" in text
    # dc8a87f returned 2 on request_changes; the action fails any nonzero exit.
    assert "dc8a87f8361054fa4423eb904fa1175994171589" not in text
    # d7332a8 is not on a github-workflows branch; Actions cannot resolve it.
    assert "d7332a8150207cf299b03a00ccbe46ecad1d0321" not in text
    # 2071bc5 predates dkai-sayagaki publish; 97c3684 exits 1 on resolve FORBIDDEN.
    assert "2071bc5e53ba6593f24b8c0d405645184b68149a" not in text
    assert "97c368455ac365e8b3e0f4e207aff55b0379fac7" not in text
    assert "2dfd37bbadef8383aa4b8e1548fdb766a35b4426" not in text
    assert "90d8ffc49c8cf92f1f3b3007439e41496a94672e" not in text
    assert "sayagaki_ref: main" in text
    assert "vars.SAYAGAKI_REF" not in text
    assert "wait_for: make verify" in text
    assert "checks: read" in text
    assert "actions: read" in text
    assert "issue_comment" in text
    assert "pull_request_review_comment" in text
    assert "pull_request:\n    branches: [main]" not in text
    assert "SAYAGAKI_GH_APP_PRIVATE_KEY" in text
    assert "create-github-app-token" not in text
    assert "publish-dispatch:" not in text
    assert not (ROOT / ".github/workflows/reusable-review.yml").exists()
    assert not (ROOT / ".github/actions/review/action.yml").exists()


def test_ci_mirror_points_at_sunobe() -> None:
    text = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    assert "DataKnifeAI/sunobe/.github/workflows/mirror.yml@main" in text
    assert "github-workflows" not in text
    assert "db98461dab59608a362f9966ba16edb0f33c2b9a" not in text
    assert "GITLAB_TOKEN: ${{ secrets.GITLAB_TOKEN }}" in text
    assert "wait_for: make verify" not in text


@pytest.mark.skipif(not WORKFLOWS_ROOT.is_dir(), reason="sibling github-workflows checkout")
def test_reusable_workflow_delegates_to_composite_action() -> None:
    path = WORKFLOWS_ROOT / ".github/workflows/sayagaki-review.yml"
    text = path.read_text(encoding="utf-8")
    assert "name: Sayagaki review\n" in text
    assert "name: Reusable" not in text
    assert "Reusable Sayagaki" not in text
    assert (
        "DataKnifeAI/github-workflows/.github/actions/sayagaki-review@main"
        in text
    )
    assert "uses: ./.github/actions/sayagaki-review" not in text
    assert "run:" not in text
    assert "issue_comment" in text
    assert "@sayagaki" in text
    assert "@dkai-sayagaki" in text
    assert "review_drafts:" in text
    assert "default: true" in text.split("review_drafts:")[1].split("secrets:")[0]
    assert "wait_for:" in text
    assert "wait-for-checks@main" in text
    assert "3cab3a8e0b764425dd54697c59a63cadff11dce7" not in text
    assert "6a4664f7d605b54ea9d44e5502fbb004d4ad4eeb" not in text


@pytest.mark.skipif(not WORKFLOWS_ROOT.is_dir(), reason="sibling github-workflows checkout")
def test_product_example_runs_review_on_every_pull_request_base() -> None:
    text = (WORKFLOWS_ROOT / "docs/examples/sayagaki-review.yml").read_text(encoding="utf-8")
    assert "pull_request:" in text
    assert "branches: [main]" not in text


@pytest.mark.skipif(not WORKFLOWS_ROOT.is_dir(), reason="sibling github-workflows checkout")
def test_legacy_reusable_workflow_name_forwards() -> None:
    text = (
        WORKFLOWS_ROOT / ".github/workflows/reusable-sayagaki-review.yml"
    ).read_text(encoding="utf-8")
    assert "name: Sayagaki review\n" in text
    assert "Reusable Sayagaki" not in text
    assert (
        "DataKnifeAI/github-workflows/.github/workflows/sayagaki-review.yml@main"
        in text
    )
    assert "run:" not in text
    assert "3cab3a8e0b764425dd54697c59a63cadff11dce7" not in text


@pytest.mark.skipif(not WORKFLOWS_ROOT.is_dir(), reason="sibling github-workflows checkout")
def test_composite_action_invokes_package_cli_only() -> None:
    text = (
        WORKFLOWS_ROOT / ".github/actions/sayagaki-review/action.yml"
    ).read_text(encoding="utf-8")
    assert "python3 - <<" not in text
    assert "python - <<" not in text
    assert "curl " not in text
    assert "actions/setup-python" not in text
    assert "github-install" not in text
    assert "pip install" not in text
    for sub in (
        "github-check-config",
        "github-review",
        "github-publish",
        "github-command",
    ):
        assert f"python3 -P -m sayagaki {sub}" in text
    assert "github.event_name != 'issue_comment'" in text
    assert "github.event_name == 'workflow_dispatch'" in text
    submit = text.split("Submit the pull request review")[1].split("Handle a review command")[0]
    assert "workflow_dispatch" in submit
    assert "sayagaki" in text
    assert "github.event.repository.default_branch" not in text
    assert "run: |" not in text


@pytest.mark.skipif(not WORKFLOWS_ROOT.is_dir(), reason="sibling github-workflows checkout")
def test_composite_action_checks_out_sayagaki_before_head() -> None:
    text = (
        WORKFLOWS_ROOT / ".github/actions/sayagaki-review/action.yml"
    ).read_text(encoding="utf-8")
    assert "repository: ${{ inputs.sayagaki_repository }}" in text
    assert "ref: ${{ inputs.sayagaki_ref }}" in text
    head = text.index("ref: ${{ github.event.pull_request.head.sha || github.sha }}")
    publisher = text.index("path: sayagaki-publisher")
    assert head < publisher


def test_git_runs_in_github_workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, object] = {}

    def fake_run(cmd, **kwargs):
        seen["cwd"] = kwargs.get("cwd")
        class Result:
            stdout = "deadbeef\n"
        return Result()

    monkeypatch.setenv("GITHUB_WORKSPACE", str(tmp_path))
    monkeypatch.setattr("sayagaki.github_ci.subprocess.run", fake_run)
    from sayagaki.github_ci import _git

    assert _git("rev-parse", "HEAD") == "deadbeef"
    assert seen["cwd"] == tmp_path


class _Response:
    def __init__(self, body: str) -> None:
        self._body = body.encode("utf-8")

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> "_Response":
        return self

    def __exit__(self, *args: object) -> None:
        return None


def _review_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    review_path = tmp_path / "review.json"
    monkeypatch.setenv("SAYAGAKI_URL", "http://example.invalid")
    monkeypatch.setenv("SAYAGAKI_API_TOKEN", "token")
    monkeypatch.setenv("REVIEW_JSON", str(review_path))
    monkeypatch.setenv("HEAD_SHA", "deadbeef")
    monkeypatch.setenv("BASE_REF", "main")
    monkeypatch.setenv("GITHUB_REPOSITORY", "DataKnifeAI/sayagaki")
    monkeypatch.setenv("GITHUB_HEAD_REF", "cursor/example")
    monkeypatch.setenv("PR_NUMBER", "5")
    monkeypatch.setattr(
        "sayagaki.github_ci._git",
        lambda *args: "deadbeef" if args[:2] == ("rev-parse", "HEAD") else "diff --git",
    )
    return review_path


def test_pull_request_number_looks_up_open_pr_by_head_sha(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from sayagaki import github_ci

    monkeypatch.delenv("PR_NUMBER", raising=False)
    monkeypatch.delenv("GITHUB_EVENT_PATH", raising=False)
    monkeypatch.setenv("HEAD_SHA", "deadbeef")
    monkeypatch.setattr(
        github_ci,
        "_github_json",
        lambda url, headers, payload=None: [
            {"number": 27, "head": {"sha": "deadbeef"}},
        ],
    )
    assert github_ci._pull_request_number("DataKnifeAI/sayagaki", "token") == "27"


def test_github_review_request_changes_does_not_fail_the_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    review_path = _review_env(tmp_path, monkeypatch)
    payload = {
        "verdict": "request_changes",
        "summary": "1 blocking finding.",
        "head_sha": "deadbeef",
        "findings": [{"blocking": True, "title": "bug"}],
    }

    def fake_urlopen(request, timeout=180):
        sent = json.loads(request.data.decode("utf-8"))
        assert sent["pull_request"] == "5"
        return _Response(json.dumps(payload))

    monkeypatch.setattr("sayagaki.github_ci.urllib.request.urlopen", fake_urlopen)
    assert github_review() == 0
    assert json.loads(review_path.read_text(encoding="utf-8"))["verdict"] == "request_changes"


def test_github_review_spend_cap_writes_a_skipped_comment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    review_path = _review_env(tmp_path, monkeypatch)

    def fake_urlopen(request, timeout=180):
        raise urllib.error.HTTPError(
            request.full_url,
            429,
            "Too Many Requests",
            hdrs={},
            fp=io.BytesIO(
                b'{"error": "4 model reviews for pr:5 in the last hour, cap 4"}'
            ),
        )

    monkeypatch.setattr("sayagaki.github_ci.urllib.request.urlopen", fake_urlopen)
    assert github_review() == 0
    data = json.loads(review_path.read_text(encoding="utf-8"))
    assert data["verdict"] == "skipped"
    assert "cap 4" in data["summary"]


def test_github_review_bad_response_fails_the_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    review_path = _review_env(tmp_path, monkeypatch)

    def fake_urlopen(request, timeout=180):
        return _Response(json.dumps({"verdict": "error", "summary": "lost write"}))

    monkeypatch.setattr("sayagaki.github_ci.urllib.request.urlopen", fake_urlopen)
    assert github_review() == 1
    assert review_path.is_file()


def test_github_review_timeout_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    review_path = _review_env(tmp_path, monkeypatch)
    seen: dict[str, object] = {}

    def fake_urlopen(request, timeout=180):
        seen["timeout"] = timeout
        raise TimeoutError("timed out")

    monkeypatch.setattr("sayagaki.github_ci.urllib.request.urlopen", fake_urlopen)
    assert github_review() == 1
    assert seen["timeout"] == 300
    assert "timed out" in capsys.readouterr().out.lower()
    assert not review_path.exists() or review_path.stat().st_size == 0


def test_github_review_rejects_mismatched_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SAYAGAKI_URL", "http://example.invalid")
    monkeypatch.setenv("SAYAGAKI_API_TOKEN", "token")
    monkeypatch.setenv("REVIEW_JSON", str(tmp_path / "review.json"))
    monkeypatch.setenv("HEAD_SHA", "deadbeef")
    monkeypatch.setattr("sayagaki.github_ci._git", lambda *args: "cafebabe")
    assert github_review() == 1


def test_github_publish_skips_missing_payload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("REVIEW_JSON", str(tmp_path / "missing.json"))
    assert github_publish() == 0


def test_right_lines_from_patch_covers_added_and_context() -> None:
    patch = "\n".join(
        [
            "@@ -1,3 +1,4 @@",
            " keep",
            "-gone",
            "+added",
            " tail",
        ]
    )
    assert right_lines_from_patch(patch) == {1, 2, 3}


def test_review_comments_use_diff_lines_and_skip_open_threads() -> None:
    payload = {
        "findings": [
            {
                "path": "app.py",
                "line": 2,
                "severity": "major",
                "title": "Broken total",
                "detail": "Tax missing",
                "fingerprint": "fp-open",
                "blocking": True,
            },
            {
                "path": "app.py",
                "line": 99,
                "severity": "major",
                "title": "Outside the hunk",
                "fingerprint": "fp-file",
                "blocking": True,
            },
            {
                "path": "missing.py",
                "line": 1,
                "severity": "major",
                "title": "Not in this diff",
                "fingerprint": "fp-missing",
                "blocking": True,
            },
            {
                "path": "app.py",
                "line": 2,
                "severity": "minor",
                "title": "Style note",
                "fingerprint": "fp-note",
                "blocking": False,
            },
        ]
    }
    files = {
        "app.py": {
            "filename": "app.py",
            "patch": "@@ -1,2 +1,2 @@\n keep\n+added\n",
        }
    }
    comments = _review_comments(
        payload,
        files,
        [{"key": "fp-open", "resolved": False, "id": "THREAD"}],
    )
    assert comments == []


def test_github_publish_posts_threads_and_resolves_stale(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "review.json"
    path.write_text(
        """{
          "verdict": "request_changes",
          "summary": "1 blocking finding.",
          "head_sha": "deadbeef",
          "findings": [
            {
              "path": "app.py",
              "line": 2,
              "severity": "major",
              "title": "Broken total",
              "detail": "Tax missing",
              "fingerprint": "fp-new",
              "blocking": true
            },
            {
              "path": "sayagaki",
              "line": 1,
              "severity": "major",
              "title": "Incomplete scout coverage",
              "fingerprint": "fp-cover",
              "blocking": true
            }
          ]
        }""",
        encoding="utf-8",
    )
    calls: list[tuple[str, str, dict | None]] = []

    class FakeResponse:
        def __init__(self, payload: object) -> None:
            self._payload = json.dumps(payload).encode("utf-8")

        def read(self) -> bytes:
            return self._payload

        def __enter__(self):
            return self

        def __exit__(self, *args: object) -> None:
            return None

    def fake_urlopen(request, timeout=60):
        url = request.full_url
        method = request.get_method()
        payload = json.loads(request.data.decode("utf-8")) if request.data else None
        calls.append((method, url, payload))
        if url.endswith("/files?per_page=100&page=1"):
            return FakeResponse(
                [{"filename": "app.py", "patch": "@@ -1,2 +1,2 @@\n keep\n+added\n"}]
            )
        if url.endswith("/graphql") and payload and "reviewThreads" in payload["query"]:
            return FakeResponse(
                {
                    "data": {
                        "repository": {
                            "pullRequest": {
                                "reviewThreads": {
                                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                                    "nodes": [
                                        {
                                            "id": "THREAD_OLD",
                                            "isResolved": False,
                                            "comments": {
                                                "nodes": [
                                                    {
                                                        "author": {"login": "github-actions"},
                                                        "body": "old\n<!-- sayagaki:fp-old -->\n",
                                                    }
                                                ]
                                            },
                                        }
                                    ],
                                }
                            }
                        }
                    }
                }
            )
        if url.endswith("/reviews"):
            return FakeResponse({"id": 1})
        if url.endswith("/comments"):
            return FakeResponse({"id": 2})
        if url.endswith("/graphql"):
            return FakeResponse(
                {"data": {"resolveReviewThread": {"thread": {"isResolved": True}}}}
            )
        raise AssertionError(url)

    monkeypatch.setenv("REVIEW_JSON", str(path))
    monkeypatch.setenv("GITHUB_REPOSITORY", "DataKnifeAI/sayagaki")
    monkeypatch.setenv("GH_TOKEN", "token")
    monkeypatch.setenv("PR_NUMBER", "4")
    monkeypatch.setenv("PR_HEAD_SHA", "deadbeef")
    monkeypatch.setattr("sayagaki.github_ci.urllib.request.urlopen", fake_urlopen)
    assert github_publish() == 0
    review_posts = [item for item in calls if item[1].endswith("/reviews")]
    assert len(review_posts) == 1
    posted = review_posts[0][2] or {}
    assert posted["event"] == "REQUEST_CHANGES"
    assert posted["comments"][0]["path"] == "app.py"
    assert posted["comments"][0]["line"] == 2
    assert "<!-- sayagaki:fp-new -->" in posted["comments"][0]["body"]
    file_comments = [item[2] for item in calls if item[1].endswith("/comments")]
    assert file_comments[0]["subject_type"] == "file"
    assert file_comments[0]["path"] == "app.py"
    assert "<!-- sayagaki:fp-cover -->" in file_comments[0]["body"]
    resolved = [
        item[2]
        for item in calls
        if item[1].endswith("/graphql")
        and item[2]
        and "resolveReviewThread" in item[2]["query"]
    ]
    assert resolved[0]["variables"]["id"] == "THREAD_OLD"


def test_github_publish_keeps_approve_when_thread_resolve_is_forbidden(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "review.json"
    path.write_text(
        """{
          "verdict": "comment",
          "summary": "No blocking findings.",
          "head_sha": "deadbeef",
          "findings": []
        }""",
        encoding="utf-8",
    )
    calls: list[tuple[str, str, dict | None]] = []

    class FakeResponse:
        def __init__(self, payload: object) -> None:
            self._payload = json.dumps(payload).encode("utf-8")

        def read(self) -> bytes:
            return self._payload

        def __enter__(self):
            return self

        def __exit__(self, *args: object) -> None:
            return None

    def fake_urlopen(request, timeout=60):
        url = request.full_url
        payload = json.loads(request.data.decode("utf-8")) if request.data else None
        calls.append((request.get_method(), url, payload))
        if url.endswith("/files?per_page=100&page=1"):
            return FakeResponse([])
        if url.endswith("/graphql") and payload and "reviewThreads" in payload["query"]:
            return FakeResponse(
                {
                    "data": {
                        "repository": {
                            "pullRequest": {
                                "reviewThreads": {
                                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                                    "nodes": [
                                        {
                                            "id": "THREAD_OLD",
                                            "isResolved": False,
                                            "comments": {
                                                "nodes": [
                                                    {
                                                        "author": {"login": "github-actions"},
                                                        "body": "old\\n<!-- sayagaki:fp-old -->\\n",
                                                    }
                                                ]
                                            },
                                        }
                                    ],
                                }
                            }
                        }
                    }
                }
            )
        if url.endswith("/reviews"):
            return FakeResponse({"id": 1})
        if url.endswith("/graphql"):
            return FakeResponse(
                {
                    "errors": [
                        {
                            "type": "FORBIDDEN",
                            "message": "Resource not accessible by integration",
                        }
                    ]
                }
            )
        raise AssertionError(url)

    monkeypatch.setenv("REVIEW_JSON", str(path))
    monkeypatch.setenv("GITHUB_REPOSITORY", "DataKnifeAI/sayagaki")
    monkeypatch.setenv("GH_TOKEN", "token")
    monkeypatch.setenv("PR_NUMBER", "13")
    monkeypatch.setenv("PR_HEAD_SHA", "deadbeef")
    monkeypatch.setattr("sayagaki.github_ci.urllib.request.urlopen", fake_urlopen)
    assert github_publish() == 0
    review_posts = [item for item in calls if item[1].endswith("/reviews")]
    posted = review_posts[0][2] or {}
    assert posted["event"] == "APPROVE"
    resolved = [
        item[2]
        for item in calls
        if item[1].endswith("/graphql")
        and item[2]
        and "resolveReviewThread" in item[2]["query"]
    ]
    assert resolved[0]["variables"]["id"] == "THREAD_OLD"


def test_github_publish_falls_back_to_comment_when_approve_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "review.json"
    path.write_text(
        """{
          "verdict": "comment",
          "summary": "4 note(s). Nothing here blocks the change.",
          "head_sha": "deadbeef",
          "findings": []
        }""",
        encoding="utf-8",
    )
    events: list[str] = []

    class FakeResponse:
        def __init__(self, payload: object) -> None:
            self._payload = json.dumps(payload).encode("utf-8")

        def read(self) -> bytes:
            return self._payload

        def __enter__(self):
            return self

        def __exit__(self, *args: object) -> None:
            return None

    def fake_urlopen(request, timeout=60):
        url = request.full_url
        payload = json.loads(request.data.decode("utf-8")) if request.data else None
        if url.endswith("/files?per_page=100&page=1"):
            return FakeResponse([])
        if url.endswith("/graphql"):
            return FakeResponse(
                {
                    "data": {
                        "repository": {
                            "pullRequest": {
                                "reviewThreads": {
                                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                                    "nodes": [],
                                }
                            }
                        }
                    }
                }
            )
        if url.endswith("/reviews"):
            event = str((payload or {}).get("event") or "")
            events.append(event)
            if event == "APPROVE":
                raise urllib.error.HTTPError(
                    url,
                    403,
                    "Forbidden",
                    hdrs={},
                    fp=io.BytesIO(b'{"message":"Can not approve this pull request"}'),
                )
            assert "does not approve the pull request" in str((payload or {}).get("body") or "")
            return FakeResponse({"id": 1, "state": "COMMENTED"})
        raise AssertionError(url)

    monkeypatch.setenv("REVIEW_JSON", str(path))
    monkeypatch.setenv("GITHUB_REPOSITORY", "DataKnifeAI/sayagaki")
    monkeypatch.setenv("GH_TOKEN", "token")
    monkeypatch.setenv("PR_NUMBER", "30")
    monkeypatch.setenv("PR_HEAD_SHA", "deadbeef")
    monkeypatch.setattr("sayagaki.github_ci.urllib.request.urlopen", fake_urlopen)
    assert github_publish() == 0
    assert events == ["APPROVE", "COMMENT"]
    logged = capsys.readouterr().out
    assert "GitHub HTTP 403" in logged


def test_github_publish_does_not_comment_fallback_on_approve_network_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "review.json"
    path.write_text(
        """{
          "verdict": "comment",
          "summary": "No blocking findings.",
          "head_sha": "deadbeef",
          "findings": []
        }""",
        encoding="utf-8",
    )
    events: list[str] = []

    class FakeResponse:
        def __init__(self, payload: object) -> None:
            self._payload = json.dumps(payload).encode("utf-8")

        def read(self) -> bytes:
            return self._payload

        def __enter__(self):
            return self

        def __exit__(self, *args: object) -> None:
            return None

    def fake_urlopen(request, timeout=60):
        url = request.full_url
        payload = json.loads(request.data.decode("utf-8")) if request.data else None
        if url.endswith("/files?per_page=100&page=1"):
            return FakeResponse([])
        if url.endswith("/graphql"):
            return FakeResponse(
                {
                    "data": {
                        "repository": {
                            "pullRequest": {
                                "reviewThreads": {
                                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                                    "nodes": [],
                                }
                            }
                        }
                    }
                }
            )
        if url.endswith("/reviews"):
            event = str((payload or {}).get("event") or "")
            events.append(event)
            if event == "APPROVE":
                raise urllib.error.URLError("timed out")
            raise AssertionError(event)
        raise AssertionError(url)

    monkeypatch.setenv("REVIEW_JSON", str(path))
    monkeypatch.setenv("GITHUB_REPOSITORY", "DataKnifeAI/sayagaki")
    monkeypatch.setenv("GH_TOKEN", "token")
    monkeypatch.setenv("PR_NUMBER", "30")
    monkeypatch.setenv("PR_HEAD_SHA", "deadbeef")
    monkeypatch.setattr("sayagaki.github_ci.urllib.request.urlopen", fake_urlopen)
    assert github_publish() == 1
    assert events == ["APPROVE"]
    assert "COMMENT" not in events


def test_github_publish_does_not_downgrade_rejected_request_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "review.json"
    path.write_text(
        """{
          "verdict": "request_changes",
          "summary": "1 blocking finding(s) need a fix before merge.",
          "head_sha": "deadbeef",
          "findings": [
            {
              "path": "deploy/nprd-apps/ci-rbac.yaml",
              "line": 75,
              "severity": "major",
              "title": "Broken total",
              "fingerprint": "fp-new",
              "blocking": true
            }
          ]
        }""",
        encoding="utf-8",
    )
    events: list[str] = []

    class FakeResponse:
        def __init__(self, payload: object) -> None:
            self._payload = json.dumps(payload).encode("utf-8")

        def read(self) -> bytes:
            return self._payload

        def __enter__(self):
            return self

        def __exit__(self, *args: object) -> None:
            return None

    def fake_urlopen(request, timeout=60):
        url = request.full_url
        payload = json.loads(request.data.decode("utf-8")) if request.data else None
        if url.endswith("/files?per_page=100&page=1"):
            return FakeResponse(
                [
                    {
                        "filename": "deploy/nprd-apps/ci-rbac.yaml",
                        "patch": "@@ -1,2 +1,2 @@\\n keep\\n+added\\n",
                    }
                ]
            )
        if url.endswith("/graphql"):
            return FakeResponse(
                {
                    "data": {
                        "repository": {
                            "pullRequest": {
                                "reviewThreads": {
                                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                                    "nodes": [],
                                }
                            }
                        }
                    }
                }
            )
        if url.endswith("/reviews"):
            event = str((payload or {}).get("event") or "")
            events.append(event)
            if event == "REQUEST_CHANGES":
                raise urllib.error.HTTPError(
                    url,
                    422,
                    "Unprocessable Entity",
                    hdrs={},
                    fp=io.BytesIO(
                        b'{"message":"Unprocessable Entity",'
                        b'"errors":[{"resource":"PullRequestReview"}]}'
                    ),
                )
            raise AssertionError(event)
        if url.endswith("/comments"):
            raise AssertionError("must not fall back to an issue comment")
        raise AssertionError(url)

    monkeypatch.setenv("REVIEW_JSON", str(path))
    monkeypatch.setenv("GITHUB_REPOSITORY", "DataKnifeAI/bolster")
    monkeypatch.setenv("GH_TOKEN", "token")
    monkeypatch.setenv("PR_NUMBER", "19")
    monkeypatch.setenv("PR_HEAD_SHA", "deadbeef")
    monkeypatch.setattr("sayagaki.github_ci.urllib.request.urlopen", fake_urlopen)
    assert github_publish() == 1
    assert events
    assert all(event == "REQUEST_CHANGES" for event in events)
    assert "COMMENT" not in events


def test_github_publish_skips_error_verdict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "review.json"
    path.write_text(
        '{"verdict":"error","summary":"lost race","findings":[{"blocking":true,"title":"x"}]}',
        encoding="utf-8",
    )
    monkeypatch.setenv("REVIEW_JSON", str(path))
    assert github_publish() == 0


@pytest.mark.skipif(not WORKFLOWS_ROOT.is_dir(), reason="sibling github-workflows checkout")
def test_composite_action_publishes_on_request_changes_exit() -> None:
    text = (
        WORKFLOWS_ROOT / ".github/actions/sayagaki-review/action.yml"
    ).read_text(encoding="utf-8")
    assert "continue-on-error: true" in text
    assert "steps.review.outputs.exit_code != '0'" in text
    assert "exit ${{ steps.review.outputs.exit_code }}" in text
    assert "GITHUB_EVENT_ACTION" not in text


def test_dispatch_publish_posts_replayed_request_changes() -> None:
    text = (ROOT / ".github/workflows/review.yml").read_text(encoding="utf-8")
    assert "publish-dispatch:" not in text
    assert "github-install" not in text
    assert "workflow_dispatch:" in text


def test_thread_key_accepts_github_app_login() -> None:
    from sayagaki.github_ci import _thread_key

    key = _thread_key(
        {
            "comments": {
                "nodes": [
                    {
                        "author": {"login": "dkai-sayagaki[bot]"},
                        "body": "pin\\n<!-- sayagaki:fp-pin -->\\n",
                        "databaseId": 4411,
                    }
                ]
            }
        }
    )
    assert key == "fp-pin"


def test_github_command_skips_non_command_comments(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sayagaki.github_ci import github_command

    event = tmp_path / "event.json"
    event.write_text(
        json.dumps(
            {
                "action": "created",
                "issue": {"number": 20, "pull_request": {}},
                "comment": {
                    "body": "looks good",
                    "user": {"login": "lee"},
                    "author_association": "MEMBER",
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))

    def fail_open(*args: object, **kwargs: object) -> None:
        raise AssertionError("non-command comments must not call GitHub or hosted review")

    monkeypatch.setattr("sayagaki.github_ci.urllib.request.urlopen", fail_open)
    assert github_command() == 0


def test_github_command_fails_closed_without_event_payload(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from sayagaki.github_ci import github_command

    monkeypatch.delenv("GITHUB_EVENT_PATH", raising=False)

    def fail_open(*args: object, **kwargs: object) -> None:
        raise AssertionError("missing event payload must fail before network calls")

    monkeypatch.setattr("sayagaki.github_ci.urllib.request.urlopen", fail_open)
    assert github_command() == 1
    assert "GITHUB_EVENT_PATH" in capsys.readouterr().out


def test_github_command_fails_closed_on_invalid_event_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from sayagaki.github_ci import github_command

    event = tmp_path / "event.json"
    event.write_text("{not-json", encoding="utf-8")
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))

    def fail_open(*args: object, **kwargs: object) -> None:
        raise AssertionError("invalid event JSON must fail before network calls")

    monkeypatch.setattr("sayagaki.github_ci.urllib.request.urlopen", fail_open)
    assert github_command() == 1
    assert "valid JSON" in capsys.readouterr().out


def test_github_command_requires_review_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from sayagaki.github_ci import github_command

    event = tmp_path / "event.json"
    event.write_text(
        json.dumps(
            {
                "action": "created",
                "issue": {"number": 20, "pull_request": {}},
                "comment": {
                    "body": "@sayagaki approve",
                    "user": {"login": "lee"},
                    "author_association": "MEMBER",
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    monkeypatch.setenv("SAYAGAKI_URL", "http://example.invalid")
    monkeypatch.setenv("SAYAGAKI_API_TOKEN", "token")
    monkeypatch.setenv("GITHUB_REPOSITORY", "DataKnifeAI/sayagaki")
    monkeypatch.setenv("GH_TOKEN", "token")
    monkeypatch.delenv("REVIEW_JSON", raising=False)

    def fail_open(*args: object, **kwargs: object) -> None:
        raise AssertionError("missing REVIEW_JSON must fail before network calls")

    monkeypatch.setattr("sayagaki.github_ci.urllib.request.urlopen", fail_open)
    assert github_command() == 1
    assert "REVIEW_JSON" in capsys.readouterr().out


def test_github_command_approve_posts_an_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sayagaki.github_ci import github_command

    event = tmp_path / "event.json"
    event.write_text(
        json.dumps(
            {
                "action": "created",
                "issue": {"number": 20, "pull_request": {"url": "https://api.github.com/repos/DataKnifeAI/sayagaki/pulls/20"}},
                "comment": {
                    "body": "@sayagaki approve",
                    "user": {"login": "lee"},
                    "author_association": "MEMBER",
                },
            }
        ),
        encoding="utf-8",
    )
    review_path = tmp_path / "review.json"
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    monkeypatch.setenv("SAYAGAKI_URL", "http://example.invalid")
    monkeypatch.setenv("SAYAGAKI_API_TOKEN", "token")
    monkeypatch.setenv("REVIEW_JSON", str(review_path))
    monkeypatch.setenv("GITHUB_REPOSITORY", "DataKnifeAI/sayagaki")
    monkeypatch.setenv("GH_TOKEN", "token")
    monkeypatch.setenv("APPROVE", "true")
    calls: list[tuple[str, str, dict | None]] = []

    class FakeResponse:
        def __init__(self, payload: object) -> None:
            self._payload = json.dumps(payload).encode("utf-8")

        def read(self) -> bytes:
            return self._payload

        def __enter__(self):
            return self

        def __exit__(self, *args: object) -> None:
            return None

    def fake_urlopen(request, timeout=60):
        url = request.full_url
        payload = json.loads(request.data.decode("utf-8")) if request.data else None
        calls.append((request.get_method(), url, payload))
        if url.endswith("/pulls/20"):
            return FakeResponse(
                {
                    "number": 20,
                    "head": {"sha": "deadbeef", "ref": "topic"},
                    "base": {"ref": "main"},
                }
            )
        if url.endswith("/v1/command"):
            assert payload is not None
            assert payload["fingerprints"] == ["fp-pin"]
            assert payload["head_sha"] == "deadbeef"
            return FakeResponse(
                {
                    "verdict": "comment",
                    "summary": "Operator dismissed 1 finding(s).",
                    "head_sha": "deadbeef",
                    "findings": [],
                }
            )
        if url.endswith("/files?per_page=100&page=1"):
            return FakeResponse([])
        if url.endswith("/graphql") and payload and "reviewThreads" in payload["query"]:
            return FakeResponse(
                {
                    "data": {
                        "repository": {
                            "pullRequest": {
                                "reviewThreads": {
                                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                                    "nodes": [
                                        {
                                            "id": "THREAD_PIN",
                                            "isResolved": False,
                                            "comments": {
                                                "nodes": [
                                                    {
                                                        "author": {"login": "dkai-sayagaki[bot]"},
                                                        "body": "pin\n<!-- sayagaki:fp-pin -->\n",
                                                        "databaseId": 4411,
                                                    }
                                                ]
                                            },
                                        }
                                    ],
                                }
                            }
                        }
                    }
                }
            )
        if url.endswith("/reviews"):
            return FakeResponse({"id": 1})
        if url.endswith("/graphql"):
            return FakeResponse(
                {"data": {"resolveReviewThread": {"thread": {"isResolved": True}}}}
            )
        raise AssertionError(url)

    monkeypatch.setattr("sayagaki.github_ci.urllib.request.urlopen", fake_urlopen)
    assert github_command() == 0
    commands = [item for item in calls if item[1].endswith("/v1/command")]
    assert len(commands) == 1
    reviews = [item for item in calls if item[1].endswith("/reviews")]
    assert reviews[0][2]["event"] == "APPROVE"


def test_github_command_review_posts_a_recovery_round(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sayagaki.github_ci import github_command

    event = tmp_path / "event.json"
    event.write_text(
        json.dumps(
            {
                "action": "created",
                "issue": {
                    "number": 19,
                    "pull_request": {"url": "https://api.github.com/repos/DataKnifeAI/sayagaki/pulls/19"},
                },
                "comment": {
                    "body": "@sayagaki review topped up credits",
                    "user": {"login": "lee"},
                    "author_association": "MEMBER",
                },
            }
        ),
        encoding="utf-8",
    )
    review_path = tmp_path / "review.json"
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    monkeypatch.setenv("SAYAGAKI_URL", "http://example.invalid")
    monkeypatch.setenv("SAYAGAKI_API_TOKEN", "token")
    monkeypatch.setenv("REVIEW_JSON", str(review_path))
    monkeypatch.setenv("GITHUB_REPOSITORY", "DataKnifeAI/sayagaki")
    monkeypatch.setenv("GH_TOKEN", "token")
    monkeypatch.setattr("sayagaki.github_ci.github_publish", lambda: 0)
    git_calls: list[tuple[str, ...]] = []
    head = {"sha": "mainsha"}

    def fake_git(*args: str) -> str:
        git_calls.append(args)
        if args[:2] == ("rev-parse", "HEAD"):
            return head["sha"]
        if args[:2] == ("checkout", "--detach"):
            head["sha"] = "deadbeef"
            return ""
        if args[0] == "fetch":
            return ""
        return "diff --git"

    monkeypatch.setattr("sayagaki.github_ci._git", fake_git)
    calls: list[tuple[str, str, dict | None]] = []

    class FakeResponse:
        def __init__(self, payload: object) -> None:
            self._payload = json.dumps(payload).encode("utf-8")

        def read(self) -> bytes:
            return self._payload

        def __enter__(self):
            return self

        def __exit__(self, *args: object) -> None:
            return None

    def fake_urlopen(request, timeout=60):
        url = request.full_url
        payload = json.loads(request.data.decode("utf-8")) if request.data else None
        calls.append((request.get_method(), url, payload))
        if url.endswith("/pulls/19"):
            return FakeResponse(
                {
                    "number": 19,
                    "head": {"sha": "deadbeef", "ref": "topic"},
                    "base": {"ref": "main"},
                }
            )
        if url.endswith("/v1/review"):
            assert payload is not None
            assert payload["again"] is True
            assert payload["recovery"] is True
            assert payload["reason"] == "topped up credits"
            assert payload["pull_request"] == "19"
            return FakeResponse(
                {
                    "verdict": "skipped",
                    "summary": "ok",
                    "head_sha": "deadbeef",
                    "findings": [],
                    "calls": [],
                }
            )
        raise AssertionError(url)

    monkeypatch.setattr("sayagaki.github_ci.urllib.request.urlopen", fake_urlopen)
    assert github_command() == 0
    assert ("fetch", "origin", "pull/19/head") in git_calls
    assert ("checkout", "--detach", "FETCH_HEAD") in git_calls
    assert not any(item[1].endswith("/v1/command") for item in calls)
    assert any(item[1].endswith("/v1/review") for item in calls)

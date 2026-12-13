import os
import subprocess
import sys
from pathlib import Path

import pytest

from sayagaki.github_ci import (
    _python_m,
    github_check_config,
    github_install,
    github_publish,
    github_review,
    require_publisher,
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


def test_sayagaki_review_caller_points_at_github_workflows() -> None:
    text = (ROOT / ".github/workflows/review.yml").read_text(encoding="utf-8")
    assert "DataKnifeAI/github-workflows/.github/workflows/reusable-sayagaki-review.yml" in text
    assert "sayagaki_ref:" in text
    assert not (ROOT / ".github/workflows/reusable-review.yml").exists()
    assert not (ROOT / ".github/actions/review/action.yml").exists()


@pytest.mark.skipif(not WORKFLOWS_ROOT.is_dir(), reason="sibling github-workflows checkout")
def test_reusable_workflow_delegates_to_composite_action() -> None:
    text = (
        WORKFLOWS_ROOT / ".github/workflows/reusable-sayagaki-review.yml"
    ).read_text(encoding="utf-8")
    assert (
        "DataKnifeAI/github-workflows/.github/actions/sayagaki-review@" in text
    )
    assert "uses: ./.github/actions/sayagaki-review" not in text
    assert "run:" not in text


@pytest.mark.skipif(not WORKFLOWS_ROOT.is_dir(), reason="sibling github-workflows checkout")
def test_composite_action_invokes_package_cli_only() -> None:
    text = (
        WORKFLOWS_ROOT / ".github/actions/sayagaki-review/action.yml"
    ).read_text(encoding="utf-8")
    assert "python3 - <<" not in text
    assert "python - <<" not in text
    assert "curl " not in text
    for sub in (
        "github-install",
        "github-check-config",
        "github-review",
        "github-publish",
    ):
        assert sub in text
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

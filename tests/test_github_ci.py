from pathlib import Path

import pytest

from sayagaki.github_ci import github_publish, github_review, require_publisher

ROOT = Path(__file__).resolve().parents[1]


def test_require_publisher_imports_helper() -> None:
    require_publisher()


def test_github_workflows_call_package_cli() -> None:
    files = [
        ROOT / ".github/actions/review/action.yml",
        ROOT / ".github/workflows/reusable-review.yml",
    ]
    for path in files:
        text = path.read_text(encoding="utf-8")
        assert "python3 - <<" not in text
        assert "python - <<" not in text
        assert "python3 -m sayagaki github-review" in text
        assert "python3 -m sayagaki github-publish" in text
        assert "github.event.repository.default_branch" not in text


def test_reusable_workflow_checks_out_workflow_revision() -> None:
    text = (ROOT / ".github/workflows/reusable-review.yml").read_text(encoding="utf-8")
    assert "repository: ${{ job.workflow_repository }}" in text
    assert "ref: ${{ job.workflow_sha }}" in text
    head = text.index("ref: ${{ github.event.pull_request.head.sha || github.sha }}")
    publisher = text.index("path: sayagaki-publisher")
    assert head < publisher


def test_composite_action_checks_out_action_revision() -> None:
    text = (ROOT / ".github/actions/review/action.yml").read_text(encoding="utf-8")
    assert "repository: ${{ github.action_repository || github.repository }}" in text
    assert "ref: ${{ inputs.runtime_ref || github.action_ref || github.workflow_sha }}" in text
    head = text.index("ref: ${{ github.event.pull_request.head.sha || github.sha }}")
    publisher = text.index("path: sayagaki-publisher")
    assert head < publisher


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

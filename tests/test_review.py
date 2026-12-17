import subprocess
from pathlib import Path

import pytest

from sayagaki.approval import review_event
from sayagaki.config import Settings
from sayagaki.diff import ReviewDiff, collect_diff
from sayagaki.fingerprint import fingerprint_for, stamp
from sayagaki.models import Finding, ModelCall
from sayagaki.review import RoundLimit, merge_scouts, replay_stored_review, run_review
from sayagaki.store import coverage_checkpoint, load_state, prior_review, save_state


class FakeClient:
    def __init__(self, scripts: dict[str, dict]) -> None:
        self.scripts = scripts
        self.roles: list[str] = []

    def complete(self, *, role: str, model: str, system: str, user: str):
        self.roles.append(role)
        payload = self.scripts.get(role, {"findings": []})
        call = ModelCall(
            role=role,
            model=model,
            ok=True,
            latency_ms=5,
            prompt_tokens=10,
            completion_tokens=4,
        )
        return payload, call


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        api_key="test",
        base_url="http://example.invalid/v1",
        scout_a="scout-a",
        scout_b="scout-b",
        adjudicator="judge",
        effort="low",
        timeout_s=5,
        max_diff_chars=1000,
        max_rounds=2,
        repo=tmp_path,
    )


def _diff(tmp_path: Path) -> ReviewDiff:
    return ReviewDiff(
        repo=tmp_path,
        base_ref="main",
        base_sha="aaa",
        head_sha="bbb",
        branch="work",
        text="+ return total\n",
        files=[],
        incremental=False,
        truncated=False,
    )


def test_consensus_blocks_and_style_note_does_not(tmp_path: Path) -> None:
    bug = {
        "path": "cart.py",
        "line": 12,
        "severity": "major",
        "category": "correctness",
        "title": "Total ignores tax",
        "detail": "checkout total omits tax",
        "evidence": "return subtotal",
    }
    client = FakeClient(
        {
            "scout_a": {"findings": [bug]},
            "scout_b": {"findings": [bug]},
            "adjudicator": {"findings": []},
        }
    )
    appraisal = run_review(
        _settings(tmp_path),
        _diff(tmp_path),
        client,
        verify=False,
        gates_only=False,
        again=False,
    )
    assert appraisal.verdict == "request_changes"
    assert appraisal.findings[0].confirmed is True
    assert "adjudicator" in client.roles


def test_disputed_finding_needs_adjudicator(tmp_path: Path) -> None:
    only_a = {
        "path": "cart.py",
        "line": 8,
        "severity": "major",
        "category": "correctness",
        "title": "Empty cart divides by zero",
        "detail": "average divides by item count",
        "evidence": "total / len(items)",
    }
    client = FakeClient(
        {
            "scout_a": {"findings": [only_a]},
            "scout_b": {"findings": []},
            "adjudicator": {
                "findings": [
                    {
                        "fingerprint": "",
                        "keep": True,
                        "severity": "major",
                        "detail": "division is unguarded",
                    }
                ]
            },
        }
    )
    # Adjudicator matches by fingerprint. Capture it by running merge first.
    left = stamp(
        [
            Finding(
                path="cart.py",
                line=8,
                severity="major",
                category="correctness",
                title="Empty cart divides by zero",
                detail="",
            )
        ]
    )[0]
    client.scripts["adjudicator"]["findings"][0]["fingerprint"] = left.fingerprint
    appraisal = run_review(
        _settings(tmp_path),
        _diff(tmp_path),
        client,
        verify=False,
        gates_only=False,
        again=False,
    )
    assert appraisal.verdict == "request_changes"
    assert appraisal.findings[0].source == "adjudicator"


def test_round_limit_on_same_head(tmp_path: Path) -> None:
    client = FakeClient({"scout_a": {"findings": []}, "scout_b": {"findings": []}})
    settings = _settings(tmp_path)
    diff = _diff(tmp_path)
    run_review(settings, diff, client, verify=False, gates_only=False, again=False)
    diff.text = f"{diff.text}\n"
    run_review(settings, diff, client, verify=False, gates_only=False, again=False)
    diff.text = f"{diff.text}\n"
    try:
        run_review(settings, diff, client, verify=False, gates_only=False, again=False)
    except RoundLimit:
        return
    raise AssertionError("third model round on the same head should stop")


def test_new_head_does_not_hit_round_limit(tmp_path: Path) -> None:
    client = FakeClient({"scout_a": {"findings": []}, "scout_b": {"findings": []}})
    settings = _settings(tmp_path)
    diff = _diff(tmp_path)
    run_review(settings, diff, client, verify=False, gates_only=False, again=False)
    diff.text = f"{diff.text}\n"
    run_review(settings, diff, client, verify=False, gates_only=False, again=False)
    diff.head_sha = "ccc"
    run_review(settings, diff, client, verify=False, gates_only=False, again=False)


def test_replay_rejects_legacy_clean_without_coverage(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    diff = _diff(tmp_path)
    save_state(
        settings.state_path,
        {
            "reviews": {
                "work|main": {
                    "rounds": 1,
                    "last_head": "bbb",
                    "closed": [],
                    "findings": [],
                    "verdict": "comment",
                    "summary": "No defects found in this appraisal.",
                }
            }
        },
    )
    assert replay_stored_review(settings, diff) is None


def test_replay_persists_truncated_from_store(tmp_path: Path) -> None:
    client = FakeClient({"scout_a": {"findings": []}, "scout_b": {"findings": []}})
    settings = _settings(tmp_path)
    diff = _diff(tmp_path)
    diff.truncated = True
    run_review(settings, diff, client, verify=False, gates_only=False, again=False)
    diff.truncated = False
    replayed = replay_stored_review(settings, diff)
    assert replayed is not None
    assert replayed.truncated is True


def test_replay_truncated_legacy_store_falls_back_to_diff(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    diff = _diff(tmp_path)
    diff.truncated = True
    save_state(
        settings.state_path,
        {
            "reviews": {
                "work|main": {
                    "rounds": 1,
                    "last_head": "bbb",
                    "closed": [],
                    "findings": [],
                    "verdict": "comment",
                    "summary": "No defects found in this appraisal.",
                    "coverage_complete": True,
                    "snapshot_hash": "legacy",
                }
            }
        },
    )
    replayed = replay_stored_review(settings, diff)
    assert replayed is not None
    assert replayed.truncated is True



def test_replay_stored_review_returns_committed_head(tmp_path: Path) -> None:
    client = FakeClient({"scout_a": {"findings": []}, "scout_b": {"findings": []}})
    settings = _settings(tmp_path)
    diff = _diff(tmp_path)
    first = run_review(settings, diff, client, verify=False, gates_only=False, again=False)
    replayed = replay_stored_review(settings, diff)
    assert replayed is not None
    assert replayed.verdict == first.verdict
    assert replayed.round == first.round
    assert replayed.notes[0].startswith("Replayed the stored appraisal")


def test_same_head_skips_a_second_model_review(tmp_path: Path) -> None:
    client = FakeClient({"scout_a": {"findings": []}, "scout_b": {"findings": []}})
    settings = _settings(tmp_path)
    diff = _diff(tmp_path)
    first = run_review(settings, diff, client, verify=False, gates_only=False, again=False)
    second = run_review(settings, diff, client, verify=False, gates_only=False, again=False)
    assert first.round == 1
    assert second.round == 1
    assert sorted(client.roles) == ["scout_a", "scout_b"]
    assert len(client.roles) == 2
    assert "already reviewed" in second.notes[0] or "Same head" in second.notes[0]


def test_same_head_with_changed_content_is_reviewed_again(tmp_path: Path) -> None:
    client = FakeClient({"scout_a": {"findings": []}, "scout_b": {"findings": []}})
    settings = _settings(tmp_path)
    diff = _diff(tmp_path)
    run_review(settings, diff, client, verify=False, gates_only=False, again=False)
    diff.text = "+ return total + tax\n"
    second = run_review(settings, diff, client, verify=False, gates_only=False, again=False)
    assert second.round == 2
    assert client.roles == ["scout_a", "scout_b", "scout_a", "scout_b"]


def test_verified_appraisal_is_reused_without_verify(tmp_path: Path) -> None:
    client = FakeClient({"scout_a": {"findings": []}, "scout_b": {"findings": []}})
    settings = _settings(tmp_path)
    diff = _diff(tmp_path)
    run_review(settings, diff, client, verify=True, gates_only=False, again=False)
    roles_after_verify = list(client.roles)
    second = run_review(settings, diff, client, verify=False, gates_only=False, again=False)
    assert second.round == 1
    assert client.roles == roles_after_verify
    assert "already reviewed" in second.notes[0] or "Same head" in second.notes[0]


def test_truncated_review_is_redone_when_diff_limit_grows(tmp_path: Path) -> None:
    client = FakeClient({"scout_a": {"findings": []}, "scout_b": {"findings": []}})
    settings = _settings(tmp_path)
    first = _diff(tmp_path)
    first.text = "A" * 20 + "\n\n[sayagaki: diff truncated]\n"
    first.truncated = True
    first.snapshot_hash = "full-same"
    run_review(settings, first, client, verify=False, gates_only=False, again=False)
    second = _diff(tmp_path)
    second.text = "A" * 20
    second.truncated = False
    second.snapshot_hash = "full-same"
    appraisal = run_review(settings, second, client, verify=False, gates_only=False, again=False)
    assert appraisal.round == 2
    assert client.roles == ["scout_a", "scout_b", "scout_a", "scout_b"]


def test_unverified_appraisal_is_not_reused_for_verify(tmp_path: Path) -> None:
    client = FakeClient({"scout_a": {"findings": []}, "scout_b": {"findings": []}})
    settings = _settings(tmp_path)
    diff = _diff(tmp_path)
    run_review(settings, diff, client, verify=False, gates_only=False, again=False)
    (tmp_path / "Makefile").write_text("verify:\n\tfalse\n", encoding="utf-8")
    second = run_review(settings, diff, client, verify=True, gates_only=False, again=False)
    assert second.verdict == "request_changes"
    assert any(item.title == "make verify failed" for item in second.findings)


def test_legacy_state_without_hash_reuses_unchanged_head(tmp_path: Path) -> None:
    client = FakeClient({"scout_a": {"findings": []}, "scout_b": {"findings": []}})
    settings = _settings(tmp_path)
    diff = _diff(tmp_path)
    run_review(settings, diff, client, verify=False, gates_only=False, again=False)
    run_review(settings, diff, client, verify=False, gates_only=False, again=True)
    state = load_state(settings.state_path)
    item = state["reviews"]["work|main"]
    item.pop("content_hash", None)
    item.pop("snapshot_hash", None)
    save_state(settings.state_path, state)
    cached = run_review(settings, diff, client, verify=False, gates_only=False, again=False)
    assert cached.round == 2
    assert client.roles == ["scout_a", "scout_b", "scout_a", "scout_b"]


def test_truncated_prefix_does_not_reuse_same_snapshot_different_text(tmp_path: Path) -> None:
    client = FakeClient({"scout_a": {"findings": []}, "scout_b": {"findings": []}})
    settings = _settings(tmp_path)
    first = _diff(tmp_path)
    first.text = "A" * 20
    first.truncated = True
    first.snapshot_hash = "full-same"
    run_review(settings, first, client, verify=False, gates_only=False, again=False)
    second = _diff(tmp_path)
    second.text = "B" * 20
    second.truncated = True
    second.snapshot_hash = "full-same"
    appraisal = run_review(settings, second, client, verify=False, gates_only=False, again=False)
    assert appraisal.round == 2
    assert client.roles == ["scout_a", "scout_b", "scout_a", "scout_b"]


def test_truncated_prefix_does_not_reuse_different_full_diff(tmp_path: Path) -> None:
    client = FakeClient({"scout_a": {"findings": []}, "scout_b": {"findings": []}})
    settings = _settings(tmp_path)
    first = _diff(tmp_path)
    first.text = "A" * 20
    first.truncated = True
    first.snapshot_hash = "full-one"
    run_review(settings, first, client, verify=False, gates_only=False, again=False)
    second = _diff(tmp_path)
    second.text = "A" * 20
    second.truncated = True
    second.snapshot_hash = "full-two"
    appraisal = run_review(settings, second, client, verify=False, gates_only=False, again=False)
    assert appraisal.round == 2
    assert client.roles == ["scout_a", "scout_b", "scout_a", "scout_b"]


def test_repeat_after_incremental_review_reuses_snapshot(tmp_path: Path) -> None:
    def git(*args: str) -> None:
        subprocess.run(["git", "-C", str(tmp_path), *args], check=True, capture_output=True)

    git("init", "-b", "main")
    git("config", "user.email", "dev@example.com")
    git("config", "user.name", "Dev")
    (tmp_path / "app.py").write_text("print('one')\n", encoding="utf-8")
    git("add", "app.py")
    git("commit", "-m", "init")
    init_sha = subprocess.run(
        ["git", "-C", str(tmp_path), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    (tmp_path / "app.py").write_text("print('two')\n", encoding="utf-8")
    git("add", "app.py")
    git("commit", "-m", "two")
    client = FakeClient({"scout_a": {"findings": []}, "scout_b": {"findings": []}})
    settings = _settings(tmp_path)
    first = collect_diff(tmp_path, base=init_sha)
    run_review(settings, first, client, verify=False, gates_only=False, again=False)
    (tmp_path / "app.py").write_text("print('three')\n", encoding="utf-8")
    git("add", "app.py")
    git("commit", "-m", "three")
    incremental = collect_diff(tmp_path, base=init_sha, since=first.head_sha)
    assert incremental.incremental is True
    run_review(settings, incremental, client, verify=False, gates_only=False, again=False)
    repeat = collect_diff(tmp_path, base=init_sha, since=incremental.head_sha)
    assert repeat.incremental is False
    cached = run_review(settings, repeat, client, verify=False, gates_only=False, again=False)
    assert cached.round == 1
    assert client.roles == ["scout_a", "scout_b", "scout_a", "scout_b"]


def test_incomplete_same_head_is_appraised_again(tmp_path: Path) -> None:
    class ScoutBFail:
        def __init__(self) -> None:
            self.roles: list[str] = []

        def complete(self, *, role: str, model: str, system: str, user: str):
            self.roles.append(role)
            if role == "scout_b":
                return {}, ModelCall(role=role, model=model, ok=False, latency_ms=5, error="down")
            return {"findings": []}, ModelCall(role=role, model=model, ok=True, latency_ms=5)

    settings = _settings(tmp_path)
    diff = _diff(tmp_path)
    first_client = ScoutBFail()
    first = run_review(settings, diff, first_client, verify=False, gates_only=False, again=False)
    assert first.verdict == "request_changes"
    second_client = FakeClient({"scout_a": {"findings": []}, "scout_b": {"findings": []}})
    second = run_review(
        settings, diff, second_client, verify=False, gates_only=False, again=False
    )
    assert second.verdict == "comment"
    assert sorted(second_client.roles) == ["scout_a", "scout_b"]
    review = next(iter((load_state(settings.state_path).get("reviews") or {}).values()))
    assert review.get("coverage_complete") is True


def test_old_clean_cache_without_coverage_is_not_current(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    diff = _diff(tmp_path)
    save_state(
        settings.state_path,
        {
            "reviews": {
                "work|main": {
                    "rounds": 1,
                    "last_head": "bbb",
                    "closed": [],
                    "findings": [],
                    "verdict": "comment",
                    "summary": "No defects found in this appraisal.",
                }
            }
        },
    )
    client = FakeClient({"scout_a": {"findings": []}, "scout_b": {"findings": []}})
    appraisal = run_review(settings, diff, client, verify=False, gates_only=False, again=False)
    assert sorted(client.roles) == ["scout_a", "scout_b"]
    assert appraisal.verdict == "comment"
    assert "Same head" not in " ".join(appraisal.notes)
    review = prior_review(load_state(settings.state_path), "work|main")
    assert review.get("rounds") == 1


def test_again_still_requests_a_new_appraisal(tmp_path: Path) -> None:
    client = FakeClient({"scout_a": {"findings": []}, "scout_b": {"findings": []}})
    settings = _settings(tmp_path)
    diff = _diff(tmp_path)
    run_review(settings, diff, client, verify=False, gates_only=False, again=False)
    run_review(settings, diff, client, verify=False, gates_only=False, again=True)
    assert client.roles.count("scout_a") == 2
    assert client.roles.count("scout_b") == 2


def test_incomplete_review_carries_forward_open_findings(tmp_path: Path) -> None:
    open_bug = {
        "path": "cart.py",
        "line": 4,
        "severity": "major",
        "category": "correctness",
        "title": "Total ignores tax",
        "detail": "checkout total omits tax",
        "evidence": "return subtotal",
        "fingerprint": "fp-open-bug",
        "blocking": True,
    }
    settings = _settings(tmp_path)
    state = load_state(settings.state_path)
    state["reviews"] = {
        "work|main": {
            "rounds": 1,
            "last_head": "bbb",
            "closed": [],
            "findings": [open_bug],
            "coverage_complete": True,
        }
    }
    save_state(settings.state_path, state)

    class ScoutBFail:
        def complete(self, *, role: str, model: str, system: str, user: str):
            if role == "scout_b":
                return {}, ModelCall(role=role, model=model, ok=False, latency_ms=1, error="down")
            return {"findings": []}, ModelCall(role=role, model=model, ok=True, latency_ms=1)

    diff = _diff(tmp_path)
    diff.head_sha = "ccc"
    appraisal = run_review(
        settings,
        diff,
        ScoutBFail(),
        verify=False,
        gates_only=False,
        again=False,
    )
    assert any(item.fingerprint == "fp-open-bug" for item in appraisal.findings)
    assert any(item.title == "Incomplete scout coverage" for item in appraisal.findings)


def test_incomplete_appraisal_keeps_prior_blocking_severity(tmp_path: Path) -> None:
    bug_fp = fingerprint_for(
        Finding(
            path="cart.py",
            line=4,
            severity="major",
            category="correctness",
            title="Total ignores tax",
            detail="",
        )
    )
    open_bug = {
        "path": "cart.py",
        "line": 4,
        "severity": "major",
        "category": "correctness",
        "title": "Total ignores tax",
        "detail": "checkout total omits tax",
        "evidence": "return subtotal",
        "fingerprint": bug_fp,
        "blocking": True,
    }
    minor_repeat = {
        "path": "cart.py",
        "line": 4,
        "severity": "minor",
        "category": "correctness",
        "title": "Total ignores tax",
        "detail": "downgraded repeat",
        "evidence": "return subtotal",
    }
    settings = _settings(tmp_path)
    state = load_state(settings.state_path)
    state["reviews"] = {
        "work|main": {
            "rounds": 1,
            "last_head": "bbb",
            "closed": [],
            "findings": [open_bug],
            "coverage_complete": True,
        }
    }
    save_state(settings.state_path, state)

    class JudgeFail:
        def complete(self, *, role: str, model: str, system: str, user: str):
            if role == "adjudicator":
                return {}, ModelCall(
                    role=role, model=model, ok=False, latency_ms=5, error="unparseable reply"
                )
            if role == "scout_a":
                return {"findings": [minor_repeat]}, ModelCall(
                    role=role, model=model, ok=True, latency_ms=5
                )
            return {"findings": []}, ModelCall(role=role, model=model, ok=True, latency_ms=5)

    diff = _diff(tmp_path)
    diff.head_sha = "ccc"
    appraisal = run_review(
        settings,
        diff,
        JudgeFail(),
        verify=False,
        gates_only=False,
        again=False,
    )
    assert appraisal.verdict == "request_changes"
    repeated = next(item for item in appraisal.findings if item.fingerprint == bug_fp)
    assert repeated.severity == "major"
    assert repeated.blocking


def test_failed_adjudicator_same_head_is_not_cached(tmp_path: Path) -> None:
    bug = {
        "path": "cart.py",
        "line": 8,
        "severity": "major",
        "category": "correctness",
        "title": "Empty cart divides by zero",
        "detail": "average divides by item count",
        "evidence": "total / len(items)",
    }

    class JudgeFail:
        def __init__(self) -> None:
            self.roles: list[str] = []

        def complete(self, *, role: str, model: str, system: str, user: str):
            self.roles.append(role)
            if role == "adjudicator":
                return {}, ModelCall(
                    role=role, model=model, ok=False, latency_ms=5, error="unparseable reply"
                )
            if role == "scout_a":
                return {"findings": [bug]}, ModelCall(role=role, model=model, ok=True, latency_ms=5)
            return {"findings": []}, ModelCall(role=role, model=model, ok=True, latency_ms=5)

    settings = _settings(tmp_path)
    diff = _diff(tmp_path)
    first = JudgeFail()
    run_review(settings, diff, first, verify=False, gates_only=False, again=False)
    review = prior_review(load_state(settings.state_path), "work|main")
    assert review.get("coverage_complete") is False

    second = FakeClient({"scout_a": {"findings": []}, "scout_b": {"findings": []}})
    third = run_review(settings, diff, second, verify=False, gates_only=False, again=False)
    assert sorted(second.roles) == ["scout_a", "scout_b"]
    assert "Same head" not in " ".join(third.notes)


def test_dual_scout_failure_requests_changes(tmp_path: Path) -> None:
    class BothFail:
        def complete(self, *, role: str, model: str, system: str, user: str):
            return {}, ModelCall(role=role, model=model, ok=False, latency_ms=1, error="down")

    appraisal = run_review(
        _settings(tmp_path),
        _diff(tmp_path),
        BothFail(),
        verify=False,
        gates_only=False,
        again=False,
    )
    assert appraisal.verdict == "request_changes"
    assert any(item.title == "Incomplete scout coverage" for item in appraisal.findings)


def test_credit_shortage_skips_without_blocking(tmp_path: Path) -> None:
    error = (
        "HTTP 403: Workspace monthly budget of $10.00 exceeded. "
        "Contact your org admin."
    )

    class OutOfCredits:
        def complete(self, *, role: str, model: str, system: str, user: str):
            return {}, ModelCall(role=role, model=model, ok=False, latency_ms=1, error=error)

    appraisal = run_review(
        _settings(tmp_path),
        _diff(tmp_path),
        OutOfCredits(),
        verify=False,
        gates_only=False,
        again=False,
    )
    assert appraisal.verdict == "skipped"
    assert not any(item.blocking for item in appraisal.findings)
    assert not any(item.title == "Incomplete scout coverage" for item in appraisal.findings)
    assert "credits" in appraisal.summary.lower()
    assert review_event(appraisal.to_dict()) is None


_BUDGET_ERROR = (
    "HTTP 403: Workspace monthly budget of $10.00 exceeded. "
    "Contact your org admin."
)


def test_rate_limit_quota_is_not_a_credit_skip(tmp_path: Path) -> None:
    error = "HTTP 429: Rate limit exceeded: free-models-per-day quota"

    class RateLimited:
        def complete(self, *, role: str, model: str, system: str, user: str):
            return {}, ModelCall(role=role, model=model, ok=False, latency_ms=1, error=error)

    appraisal = run_review(
        _settings(tmp_path),
        _diff(tmp_path),
        RateLimited(),
        verify=False,
        gates_only=False,
        again=False,
    )
    assert appraisal.verdict == "request_changes"
    assert any(item.title == "Incomplete scout coverage" for item in appraisal.findings)


def test_credit_word_without_wallet_status_is_not_a_skip(tmp_path: Path) -> None:
    error = "HTTP 500: failed to credit usage to the workspace"

    class ServerError:
        def complete(self, *, role: str, model: str, system: str, user: str):
            return {}, ModelCall(role=role, model=model, ok=False, latency_ms=1, error=error)

    appraisal = run_review(
        _settings(tmp_path),
        _diff(tmp_path),
        ServerError(),
        verify=False,
        gates_only=False,
        again=False,
    )
    assert appraisal.verdict == "request_changes"
    assert any(item.title == "Incomplete scout coverage" for item in appraisal.findings)


def test_forbidden_credit_usage_is_not_a_skip(tmp_path: Path) -> None:
    error = "HTTP 403: failed to credit usage to the workspace"

    class AccountingError:
        def complete(self, *, role: str, model: str, system: str, user: str):
            return {}, ModelCall(role=role, model=model, ok=False, latency_ms=1, error=error)

    appraisal = run_review(
        _settings(tmp_path),
        _diff(tmp_path),
        AccountingError(),
        verify=False,
        gates_only=False,
        again=False,
    )
    assert appraisal.verdict == "request_changes"
    assert any(item.title == "Incomplete scout coverage" for item in appraisal.findings)


def test_credit_gap_skips_partial_coverage(tmp_path: Path) -> None:
    note = {
        "path": "cart.py",
        "line": 12,
        "severity": "minor",
        "category": "style",
        "title": "Total is a magic number",
        "detail": "checkout uses a literal",
        "evidence": "return 0",
    }
    fingerprint = stamp(
        [
            Finding(
                path=note["path"],
                line=note["line"],
                severity=note["severity"],
                category=note["category"],
                title=note["title"],
                detail=note["detail"],
            )
        ]
    )[0].fingerprint

    class OneScoutBudget:
        def complete(self, *, role: str, model: str, system: str, user: str):
            if role == "scout_b":
                return {}, ModelCall(
                    role=role, model=model, ok=False, latency_ms=1, error=_BUDGET_ERROR
                )
            if role == "adjudicator":
                return {
                    "findings": [
                        {
                            "fingerprint": fingerprint,
                            "keep": True,
                            "severity": "minor",
                            "detail": note["detail"],
                        }
                    ]
                }, ModelCall(role=role, model=model, ok=True, latency_ms=1)
            return {"findings": [note]}, ModelCall(role=role, model=model, ok=True, latency_ms=1)

    appraisal = run_review(
        _settings(tmp_path),
        _diff(tmp_path),
        OneScoutBudget(),
        verify=False,
        gates_only=False,
        again=False,
    )
    assert appraisal.verdict == "skipped"
    assert not any(item.title == "Incomplete scout coverage" for item in appraisal.findings)
    assert "credits" in appraisal.summary.lower()
    assert review_event(appraisal.to_dict()) is None


def test_credit_gap_plus_adjudicator_down_still_requests_changes(tmp_path: Path) -> None:
    note = {
        "path": "cart.py",
        "line": 12,
        "severity": "minor",
        "category": "style",
        "title": "Total is a magic number",
        "detail": "checkout uses a literal",
        "evidence": "return 0",
    }

    class ScoutBudgetJudgeDown:
        def complete(self, *, role: str, model: str, system: str, user: str):
            if role == "scout_b":
                return {}, ModelCall(
                    role=role, model=model, ok=False, latency_ms=1, error=_BUDGET_ERROR
                )
            if role == "adjudicator":
                return {}, ModelCall(
                    role=role,
                    model=model,
                    ok=False,
                    latency_ms=1,
                    error="HTTP 500: adjudicator unavailable",
                )
            return {"findings": [note]}, ModelCall(role=role, model=model, ok=True, latency_ms=1)

    appraisal = run_review(
        _settings(tmp_path),
        _diff(tmp_path),
        ScoutBudgetJudgeDown(),
        verify=False,
        gates_only=False,
        again=False,
    )
    assert appraisal.verdict == "request_changes"
    assert any(item.title == "Incomplete adjudication" for item in appraisal.findings)
    assert review_event(appraisal.to_dict()) == "REQUEST_CHANGES"


def test_mixed_down_and_credit_still_requests_changes(tmp_path: Path) -> None:
    class MixedFail:
        def complete(self, *, role: str, model: str, system: str, user: str):
            error = _BUDGET_ERROR if role == "scout_b" else "down"
            return {}, ModelCall(role=role, model=model, ok=False, latency_ms=1, error=error)

    appraisal = run_review(
        _settings(tmp_path),
        _diff(tmp_path),
        MixedFail(),
        verify=False,
        gates_only=False,
        again=False,
    )
    assert appraisal.verdict == "request_changes"
    assert any(item.title == "Incomplete scout coverage" for item in appraisal.findings)


def test_incomplete_adjudicator_schema_blocks_coverage(tmp_path: Path) -> None:
    bug = {
        "path": "cart.py",
        "line": 8,
        "severity": "major",
        "category": "correctness",
        "title": "Empty cart divides by zero",
        "detail": "average divides by item count",
        "evidence": "total / len(items)",
    }
    other = {
        "path": "cart.py",
        "line": 12,
        "severity": "major",
        "category": "correctness",
        "title": "Tax is ignored",
        "detail": "total omits tax",
        "evidence": "return subtotal",
    }

    class IncompleteJudge:
        def complete(self, *, role: str, model: str, system: str, user: str):
            if role == "adjudicator":
                return {"findings": []}, ModelCall(
                    role=role, model=model, ok=True, latency_ms=5
                )
            if role == "scout_a":
                return {"findings": [bug]}, ModelCall(role=role, model=model, ok=True, latency_ms=5)
            return {"findings": [other]}, ModelCall(role=role, model=model, ok=True, latency_ms=5)

    settings = _settings(tmp_path)
    diff = _diff(tmp_path)
    appraisal = run_review(
        settings, diff, IncompleteJudge(), verify=False, gates_only=False, again=False
    )
    assert appraisal.verdict == "request_changes"
    review = prior_review(load_state(settings.state_path), "work|main")
    assert review.get("coverage_complete") is False


def test_unavailable_adjudicator_keeps_disputed_blockers(tmp_path: Path) -> None:
    bug = {
        "path": "cart.py",
        "line": 8,
        "severity": "major",
        "category": "correctness",
        "title": "Empty cart divides by zero",
        "detail": "average divides by item count",
        "evidence": "total / len(items)",
    }

    class JudgeFail:
        def complete(self, *, role: str, model: str, system: str, user: str):
            if role == "adjudicator":
                return {}, ModelCall(
                    role=role, model=model, ok=False, latency_ms=5, error="unparseable reply"
                )
            if role == "scout_a":
                return {"findings": [bug]}, ModelCall(role=role, model=model, ok=True, latency_ms=5)
            return {"findings": []}, ModelCall(role=role, model=model, ok=True, latency_ms=5)

    appraisal = run_review(
        _settings(tmp_path),
        _diff(tmp_path),
        JudgeFail(),
        verify=False,
        gates_only=False,
        again=False,
    )
    assert appraisal.verdict == "request_changes"
    assert any(item.blocking and item.severity == "major" for item in appraisal.findings)


def test_gates_only_does_not_carry_prior_model_findings(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    save_state(
        settings.state_path,
        {
            "reviews": {
                "work|main": {
                    "rounds": 1,
                    "last_head": "aaa",
                    "closed": [],
                    "findings": [
                        {
                            "path": "cart.py",
                            "line": 4,
                            "severity": "major",
                            "category": "correctness",
                            "title": "Total ignores tax",
                            "detail": "",
                            "evidence": "",
                            "fingerprint": "fp-open-bug",
                            "blocking": True,
                        }
                    ],
                    "coverage_complete": True,
                }
            }
        },
    )
    appraisal = run_review(
        settings,
        _diff(tmp_path),
        None,
        verify=False,
        gates_only=True,
        again=False,
    )
    assert appraisal.verdict == "comment"
    assert appraisal.findings == []
    stored = prior_review(load_state(settings.state_path), "work|main")
    assert stored.get("findings")[0]["fingerprint"] == "fp-open-bug"


def test_incomplete_coverage_does_not_keep_an_incremental_checkpoint() -> None:
    assert coverage_checkpoint({"last_head": "abc", "coverage_complete": False}) is None
    assert coverage_checkpoint({"last_head": "abc"}) is None
    assert coverage_checkpoint({"last_head": "abc", "coverage_complete": True}) == "abc"


def test_scout_empty_findings_list_is_valid(tmp_path: Path) -> None:
    client = FakeClient({"scout_a": {"findings": []}, "scout_b": {"findings": []}})
    settings = _settings(tmp_path)
    diff = _diff(tmp_path)
    appraisal = run_review(settings, diff, client, verify=False, gates_only=False, again=False)
    assert appraisal.verdict == "comment"
    assert not any(item.title == "Incomplete scout coverage" for item in appraisal.findings)


def test_scout_retry_recovers_one_failed_reply(tmp_path: Path) -> None:
    class FlakyScoutB:
        def __init__(self) -> None:
            self.scout_b_calls = 0
            self.roles: list[str] = []

        def complete(self, *, role: str, model: str, system: str, user: str):
            self.roles.append(role)
            if role == "scout_b":
                self.scout_b_calls += 1
                if self.scout_b_calls == 1:
                    return {}, ModelCall(
                        role=role, model=model, ok=False, latency_ms=1, error="unparseable reply"
                    )
            return {"findings": []}, ModelCall(role=role, model=model, ok=True, latency_ms=1)

    client = FlakyScoutB()
    settings = _settings(tmp_path)
    appraisal = run_review(
        settings, _diff(tmp_path), client, verify=False, gates_only=False, again=False
    )
    assert client.scout_b_calls == 2
    assert [call.ok for call in appraisal.calls if call.role == "scout_b"] == [False, True]
    assert appraisal.verdict == "comment"
    assert not any(item.title == "Incomplete scout coverage" for item in appraisal.findings)
    review = prior_review(load_state(settings.state_path), "work|main")
    assert review.get("coverage_complete") is True


def test_scout_reply_without_findings_list_is_incomplete(tmp_path: Path) -> None:
    client = FakeClient(
        {"scout_a": {"findings": [{"nope": True}]}, "scout_b": {"findings": []}}
    )
    settings = _settings(tmp_path)
    diff = _diff(tmp_path)
    appraisal = run_review(settings, diff, client, verify=False, gates_only=False, again=False)
    assert appraisal.verdict == "request_changes"
    assert any(item.title == "Incomplete scout coverage" for item in appraisal.findings)
    review = prior_review(load_state(settings.state_path), "work|main")
    assert review.get("coverage_complete") is False


def test_lost_store_write_returns_error_verdict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("sayagaki.review.save_review_record", lambda *args, **kwargs: False)
    client = FakeClient({"scout_a": {"findings": []}, "scout_b": {"findings": []}})
    settings = _settings(tmp_path)
    diff = _diff(tmp_path)
    appraisal = run_review(settings, diff, client, verify=False, gates_only=False, again=False)
    assert appraisal.verdict == "error"
    assert "not stored" in appraisal.summary
    assert prior_review(load_state(settings.state_path), "work|main") == {}


def _disputed_finding(*, severity: str, title: str) -> dict:
    return {
        "path": "cart.py",
        "line": 8,
        "severity": severity,
        "category": "correctness",
        "title": title,
        "detail": "average divides by item count",
        "evidence": "total / len(items)",
    }


def _stamped_disputed(*, severity: str, title: str) -> Finding:
    return stamp(
        [
            Finding(
                path="cart.py",
                line=8,
                severity=severity,
                category="correctness",
                title=title,
                detail="",
            )
        ]
    )[0]


@pytest.mark.parametrize("keep", [0, 1])
def test_numeric_keep_is_not_a_valid_adjudication(tmp_path: Path, keep: int) -> None:
    only_a = _disputed_finding(severity="major", title="Empty cart divides by zero")
    left = _stamped_disputed(severity="major", title="Empty cart divides by zero")
    client = FakeClient(
        {
            "scout_a": {"findings": [only_a]},
            "scout_b": {"findings": []},
            "adjudicator": {
                "findings": [
                    {
                        "fingerprint": left.fingerprint,
                        "keep": keep,
                        "severity": "major",
                        "detail": "division is unguarded",
                    }
                ]
            },
        }
    )
    appraisal = run_review(
        _settings(tmp_path),
        _diff(tmp_path),
        client,
        verify=False,
        gates_only=False,
        again=False,
    )
    assert appraisal.verdict == "request_changes"
    assert any(item.fingerprint == left.fingerprint for item in appraisal.findings)
    assert any(
        item.title == "Incomplete adjudication" and item.blocking for item in appraisal.findings
    )
    review = prior_review(load_state(_settings(tmp_path).state_path), "work|main")
    assert review.get("coverage_complete") is False
    assert review_event(appraisal.to_dict()) != "APPROVE"


def test_boolean_keep_true_and_false_are_preserved(tmp_path: Path) -> None:
    only_a = _disputed_finding(severity="major", title="Empty cart divides by zero")
    left = _stamped_disputed(severity="major", title="Empty cart divides by zero")
    keep_true = FakeClient(
        {
            "scout_a": {"findings": [only_a]},
            "scout_b": {"findings": []},
            "adjudicator": {
                "findings": [
                    {
                        "fingerprint": left.fingerprint,
                        "keep": True,
                        "severity": "major",
                        "detail": "division is unguarded",
                    }
                ]
            },
        }
    )
    kept = run_review(
        _settings(tmp_path),
        _diff(tmp_path),
        keep_true,
        verify=False,
        gates_only=False,
        again=False,
    )
    assert kept.verdict == "request_changes"
    assert any(
        item.fingerprint == left.fingerprint and item.source == "adjudicator"
        for item in kept.findings
    )
    assert prior_review(load_state(_settings(tmp_path).state_path), "work|main").get(
        "coverage_complete"
    ) is True

    drop_path = tmp_path / "drop"
    drop_path.mkdir()
    keep_false = FakeClient(
        {
            "scout_a": {"findings": [only_a]},
            "scout_b": {"findings": []},
            "adjudicator": {
                "findings": [
                    {
                        "fingerprint": left.fingerprint,
                        "keep": False,
                        "severity": "major",
                        "detail": "not shown by the diff",
                    }
                ]
            },
        }
    )
    dropped = run_review(
        _settings(drop_path),
        _diff(drop_path),
        keep_false,
        verify=False,
        gates_only=False,
        again=False,
    )
    assert dropped.verdict == "comment"
    assert not any(item.fingerprint == left.fingerprint for item in dropped.findings)
    assert prior_review(load_state(_settings(drop_path).state_path), "work|main").get(
        "coverage_complete"
    ) is True


def test_padded_adjudicator_fingerprint_keeps_disputed_major(tmp_path: Path) -> None:
    only_a = _disputed_finding(severity="major", title="Empty cart divides by zero")
    left = _stamped_disputed(severity="major", title="Empty cart divides by zero")
    client = FakeClient(
        {
            "scout_a": {"findings": [only_a]},
            "scout_b": {"findings": []},
            "adjudicator": {
                "findings": [
                    {
                        "fingerprint": f" {left.fingerprint} ",
                        "keep": True,
                        "severity": "major",
                        "detail": "division is unguarded",
                    }
                ]
            },
        }
    )
    appraisal = run_review(
        _settings(tmp_path),
        _diff(tmp_path),
        client,
        verify=False,
        gates_only=False,
        again=False,
    )
    assert appraisal.verdict == "request_changes"
    assert any(
        item.fingerprint == left.fingerprint and item.blocking for item in appraisal.findings
    )
    assert prior_review(load_state(_settings(tmp_path).state_path), "work|main").get(
        "coverage_complete"
    ) is True
    assert review_event(appraisal.to_dict()) == "REQUEST_CHANGES"


def test_padded_keep_false_drops_confirmed_major(tmp_path: Path) -> None:
    bug = {
        "path": "cart.py",
        "line": 12,
        "severity": "major",
        "category": "correctness",
        "title": "Total ignores tax",
        "detail": "checkout total omits tax",
        "evidence": "return subtotal",
    }
    confirmed = stamp(
        [
            Finding(
                path="cart.py",
                line=12,
                severity="major",
                category="correctness",
                title="Total ignores tax",
                detail="",
            )
        ]
    )[0]
    client = FakeClient(
        {
            "scout_a": {"findings": [bug]},
            "scout_b": {"findings": [bug]},
            "adjudicator": {
                "findings": [
                    {
                        "fingerprint": f" {confirmed.fingerprint} ",
                        "keep": False,
                        "severity": "major",
                        "detail": "not shown by the diff",
                    }
                ]
            },
        }
    )
    appraisal = run_review(
        _settings(tmp_path),
        _diff(tmp_path),
        client,
        verify=False,
        gates_only=False,
        again=False,
    )
    assert not any(item.fingerprint == confirmed.fingerprint for item in appraisal.findings)
    assert appraisal.verdict == "comment"


@pytest.mark.parametrize("keep", [0, 1])
def test_numeric_keep_on_confirmed_major_is_incomplete_adjudication(
    tmp_path: Path, keep: int
) -> None:
    bug = {
        "path": "cart.py",
        "line": 12,
        "severity": "major",
        "category": "correctness",
        "title": "Total ignores tax",
        "detail": "checkout total omits tax",
        "evidence": "return subtotal",
    }
    confirmed = stamp(
        [
            Finding(
                path="cart.py",
                line=12,
                severity="major",
                category="correctness",
                title="Total ignores tax",
                detail="",
            )
        ]
    )[0]
    client = FakeClient(
        {
            "scout_a": {"findings": [bug]},
            "scout_b": {"findings": [bug]},
            "adjudicator": {
                "findings": [
                    {
                        "fingerprint": confirmed.fingerprint,
                        "keep": keep,
                        "severity": "major",
                        "detail": "division is unguarded",
                    }
                ]
            },
        }
    )
    appraisal = run_review(
        _settings(tmp_path),
        _diff(tmp_path),
        client,
        verify=False,
        gates_only=False,
        again=False,
    )
    assert appraisal.verdict == "request_changes"
    assert any(
        item.fingerprint == confirmed.fingerprint and item.blocking for item in appraisal.findings
    )
    assert any(
        item.title == "Incomplete adjudication" and item.blocking for item in appraisal.findings
    )
    review = prior_review(load_state(_settings(tmp_path).state_path), "work|main")
    assert review.get("coverage_complete") is False
    assert review_event(appraisal.to_dict()) != "APPROVE"


def test_missing_adjudicator_findings_on_confirmed_major_is_incomplete(
    tmp_path: Path,
) -> None:
    bug = {
        "path": "cart.py",
        "line": 12,
        "severity": "major",
        "category": "correctness",
        "title": "Total ignores tax",
        "detail": "checkout total omits tax",
        "evidence": "return subtotal",
    }
    confirmed = stamp(
        [
            Finding(
                path="cart.py",
                line=12,
                severity="major",
                category="correctness",
                title="Total ignores tax",
                detail="",
            )
        ]
    )[0]

    class MissingFindings:
        def complete(self, *, role: str, model: str, system: str, user: str):
            if role == "adjudicator":
                return {}, ModelCall(role=role, model=model, ok=True, latency_ms=5)
            return {"findings": [bug]}, ModelCall(role=role, model=model, ok=True, latency_ms=5)

    appraisal = run_review(
        _settings(tmp_path),
        _diff(tmp_path),
        MissingFindings(),
        verify=False,
        gates_only=False,
        again=False,
    )
    assert appraisal.verdict == "request_changes"
    assert any(item.fingerprint == confirmed.fingerprint for item in appraisal.findings)
    gate = next(item for item in appraisal.findings if item.title == "Incomplete adjudication")
    assert gate.blocking
    review = prior_review(load_state(_settings(tmp_path).state_path), "work|main")
    assert review.get("coverage_complete") is False


def test_invalid_adjudicator_on_disputed_minor_does_not_approve(tmp_path: Path) -> None:
    only_a = _disputed_finding(severity="minor", title="Empty cart divides by zero")
    left = _stamped_disputed(severity="minor", title="Empty cart divides by zero")

    class InvalidJudge:
        def complete(self, *, role: str, model: str, system: str, user: str):
            if role == "adjudicator":
                return {"findings": []}, ModelCall(role=role, model=model, ok=True, latency_ms=5)
            if role == "scout_a":
                return {"findings": [only_a]}, ModelCall(
                    role=role, model=model, ok=True, latency_ms=5
                )
            return {"findings": []}, ModelCall(role=role, model=model, ok=True, latency_ms=5)

    appraisal = run_review(
        _settings(tmp_path),
        _diff(tmp_path),
        InvalidJudge(),
        verify=False,
        gates_only=False,
        again=False,
    )
    assert appraisal.verdict == "request_changes"
    assert any(item.fingerprint == left.fingerprint for item in appraisal.findings)
    gate = next(item for item in appraisal.findings if item.title == "Incomplete adjudication")
    assert gate.blocking
    assert gate.detail
    assert gate.title != "Incomplete scout coverage"
    assert not any(item.title == "Incomplete scout coverage" for item in appraisal.findings)
    assert review_event(appraisal.to_dict()) != "APPROVE"
    review = prior_review(load_state(_settings(tmp_path).state_path), "work|main")
    assert review.get("coverage_complete") is False


def test_merge_marks_consensus() -> None:
    finding = Finding(
        path="a.py",
        line=3,
        severity="minor",
        category="correctness",
        title="Off by one",
        detail="",
    )
    confirmed, disputed = merge_scouts(stamp([finding]), stamp([finding]))
    assert len(confirmed) == 1
    assert disputed == []

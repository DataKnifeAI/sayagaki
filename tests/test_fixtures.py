from pathlib import Path

from sayagaki.config import Settings
from sayagaki.diff import ReviewDiff, diff_from_text
from sayagaki.models import ModelCall
from sayagaki.review import run_review
from sayagaki.store import load_state, save_state

_ASSIGNED_SECRET = "api" + '_key = "' + "super-secret-value" + '"'
SECRET_DIFF = (
    "diff --git a/app.py b/app.py\n"
    "--- a/app.py\n"
    "+++ b/app.py\n"
    "@@ -0,0 +1,1 @@\n"
    f"+{_ASSIGNED_SECRET}\n"
)

CLEAN_DIFF = (
    "diff --git a/app.py b/app.py\n"
    "--- a/app.py\n"
    "+++ b/app.py\n"
    "@@ -1,1 +1,2 @@\n"
    " print('ok')\n"
    "+print('done')\n"
)

CONTRACT_DIFF = (
    "diff --git a/client.py b/client.py\n"
    "--- a/client.py\n"
    "+++ b/client.py\n"
    "@@ -4,3 +4,3 @@\n"
    " def total(order):\n"
    "-    return order.subtotal + order.tax\n"
    "+    return order.subtotal\n"
)


class FakeClient:
    def __init__(self, scripts: dict[str, dict]) -> None:
        self.scripts = scripts
        self.roles: list[str] = []

    def complete(self, *, role: str, model: str, system: str, user: str):
        self.roles.append(role)
        payload = self.scripts.get(role, {"findings": []})
        call = ModelCall(role=role, model=model, ok=True, latency_ms=5)
        return payload, call


class OneScoutParseFailure:
    def complete(self, *, role: str, model: str, system: str, user: str):
        if role == "scout_b":
            return {}, ModelCall(
                role=role,
                model=model,
                ok=False,
                latency_ms=5,
                error="Expecting value: line 1 column 1 (char 0)",
            )
        return {"findings": []}, ModelCall(role=role, model=model, ok=True, latency_ms=5)


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        api_key="test",
        base_url="http://example.invalid/v1",
        scout_a="scout-a",
        scout_b="scout-b",
        adjudicator="judge",
        effort="low",
        timeout_s=5,
        max_diff_chars=4000,
        max_rounds=2,
        repo=tmp_path,
    )


def _diff(tmp_path: Path, text: str) -> ReviewDiff:
    return diff_from_text(
        text,
        repo=tmp_path,
        base_ref="main",
        head_sha="fixture-head",
        branch="work",
        max_chars=4000,
    )


def test_secret_gate_hit_is_blocking(tmp_path: Path) -> None:
    appraisal = run_review(
        _settings(tmp_path),
        _diff(tmp_path, SECRET_DIFF),
        None,
        verify=False,
        gates_only=True,
        again=False,
    )
    assert appraisal.verdict == "request_changes"
    assert any(item.category == "secret" and item.blocking for item in appraisal.findings)
    assert all(item.evidence != "super-secret-value" for item in appraisal.findings)


def test_contract_defect_requests_changes(tmp_path: Path) -> None:
    bug = {
        "path": "client.py",
        "line": 5,
        "severity": "major",
        "category": "contract",
        "title": "Total drops tax from the contract",
        "detail": "callers that expect tax in the total receive only the subtotal",
        "evidence": "return order.subtotal",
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
        _diff(tmp_path, CONTRACT_DIFF),
        client,
        verify=False,
        gates_only=False,
        again=False,
    )
    assert appraisal.verdict == "request_changes"
    assert appraisal.findings[0].category == "contract"
    assert sorted(client.roles[:2]) == ["scout_a", "scout_b"]
    assert len(client.roles[:2]) == 2


def test_clean_diff_is_a_comment(tmp_path: Path) -> None:
    client = FakeClient({"scout_a": {"findings": []}, "scout_b": {"findings": []}})
    appraisal = run_review(
        _settings(tmp_path),
        _diff(tmp_path, CLEAN_DIFF),
        client,
        verify=False,
        gates_only=False,
        again=False,
    )
    assert appraisal.verdict == "comment"
    assert appraisal.findings == []
    assert "adjudicator" not in client.roles


def test_note_only_case_does_not_block(tmp_path: Path) -> None:
    note = {
        "path": "app.py",
        "line": 2,
        "severity": "minor",
        "category": "correctness",
        "title": "Done message is unused",
        "detail": "the extra print is unused by callers",
        "evidence": "print('done')",
    }
    client = FakeClient({"scout_a": {"findings": [note]}, "scout_b": {"findings": [note]}})
    appraisal = run_review(
        _settings(tmp_path),
        _diff(tmp_path, CLEAN_DIFF),
        client,
        verify=False,
        gates_only=False,
        again=False,
    )
    assert appraisal.verdict == "comment"
    assert appraisal.findings
    assert all(item.blocking is False for item in appraisal.findings)


def test_one_scout_parse_failure_is_not_a_clean_comment(tmp_path: Path) -> None:
    appraisal = run_review(
        _settings(tmp_path),
        _diff(tmp_path, CLEAN_DIFF),
        OneScoutParseFailure(),
        verify=False,
        gates_only=False,
        again=False,
    )
    assert appraisal.verdict == "request_changes"
    assert any(
        item.title == "Incomplete scout coverage" and item.blocking for item in appraisal.findings
    )
    assert any("Incomplete scout coverage" in note for note in appraisal.notes)


def test_closed_fingerprint_does_not_suppress_incomplete_coverage(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    first = run_review(
        settings,
        _diff(tmp_path, CLEAN_DIFF),
        OneScoutParseFailure(),
        verify=False,
        gates_only=False,
        again=False,
    )
    coverage = next(item for item in first.findings if item.title == "Incomplete scout coverage")
    state = load_state(settings.state_path)
    review = next(iter((state.get("reviews") or {}).values()))
    review["closed"] = [coverage.fingerprint]
    save_state(settings.state_path, state)
    diff = _diff(tmp_path, CLEAN_DIFF)
    diff.head_sha = "fixture-head-2"
    second = run_review(
        settings,
        diff,
        OneScoutParseFailure(),
        verify=False,
        gates_only=False,
        again=True,
    )
    assert second.verdict == "request_changes"
    assert any(
        item.title == "Incomplete scout coverage" and item.blocking for item in second.findings
    )

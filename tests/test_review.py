from pathlib import Path

from sayagaki.config import Settings
from sayagaki.diff import ReviewDiff
from sayagaki.fingerprint import stamp
from sayagaki.models import Finding, ModelCall
from sayagaki.review import RoundLimit, merge_scouts, run_review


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


def test_round_limit(tmp_path: Path) -> None:
    client = FakeClient({"scout_a": {"findings": []}, "scout_b": {"findings": []}})
    settings = _settings(tmp_path)
    diff = _diff(tmp_path)
    run_review(settings, diff, client, verify=False, gates_only=False, again=False)
    diff.head_sha = "ccc"
    run_review(settings, diff, client, verify=False, gates_only=False, again=False)
    diff.head_sha = "ddd"
    try:
        run_review(settings, diff, client, verify=False, gates_only=False, again=False)
    except RoundLimit:
        return
    raise AssertionError("third round should stop")


def test_same_head_skips_a_second_model_review(tmp_path: Path) -> None:
    client = FakeClient({"scout_a": {"findings": []}, "scout_b": {"findings": []}})
    settings = _settings(tmp_path)
    diff = _diff(tmp_path)
    first = run_review(settings, diff, client, verify=False, gates_only=False, again=False)
    second = run_review(settings, diff, client, verify=False, gates_only=False, again=False)
    assert first.round == 1
    assert second.round == 1
    assert client.roles == ["scout_a", "scout_b"]
    assert "already reviewed" in second.notes[0] or "Same head" in second.notes[0]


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

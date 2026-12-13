from pathlib import Path

from sayagaki.models import Finding
from sayagaki.store import load_state, prior_review, review_record, save_review_record, save_state


def test_save_review_record_rejects_concurrent_round_change(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    key = "work|main"
    save_state(path, {"reviews": {key: {"rounds": 1, "last_head": "aaa", "findings": []}}})

    record = review_record(
        prior_review(load_state(path), key),
        head_sha="bbb",
        findings=[],
        changed_paths=set(),
        coverage_complete=True,
    )
    save_state(path, {"reviews": {key: {"rounds": 2, "last_head": "aaa", "findings": []}}})

    assert not save_review_record(
        path,
        key,
        record,
        expect_last_head="aaa",
        expect_rounds=1,
    )
    assert int(prior_review(load_state(path), key).get("rounds") or 0) == 2


def test_save_review_record_rejects_concurrent_head_change(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    key = "work|main"
    save_state(path, {"reviews": {key: {"rounds": 1, "last_head": "aaa", "findings": []}}})

    record = review_record(
        prior_review(load_state(path), key),
        head_sha="bbb",
        findings=[
            Finding(
                path="a.py",
                line=1,
                severity="minor",
                category="correctness",
                title="Note",
                detail="",
                fingerprint="fp",
            )
        ],
        changed_paths=set(),
        coverage_complete=True,
    )
    save_state(path, {"reviews": {key: {"rounds": 1, "last_head": "ccc", "findings": []}}})

    assert not save_review_record(
        path,
        key,
        record,
        expect_last_head="aaa",
        expect_rounds=1,
    )
    assert prior_review(load_state(path), key).get("last_head") == "ccc"
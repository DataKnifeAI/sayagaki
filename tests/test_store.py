import threading
from pathlib import Path

from sayagaki.models import Finding
from sayagaki.store import (
    dismiss_findings,
    load_state,
    prior_review,
    review_record,
    save_review_record,
    save_state,
)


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


def test_save_review_record_rejects_stale_revision_on_same_head(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    key = "work|main"
    save_state(
        path,
        {
            "reviews": {
                key: {
                    "rounds": 1,
                    "last_head": "aaa",
                    "findings": [],
                    "coverage_complete": False,
                    "revision": 3,
                }
            }
        },
    )
    previous = prior_review(load_state(path), key)
    first = review_record(
        previous,
        head_sha="aaa",
        findings=[],
        changed_paths=set(),
        coverage_complete=True,
    )
    assert save_review_record(
        path,
        key,
        first,
        expect_last_head="aaa",
        expect_rounds=1,
        expect_revision=3,
    )
    stored = prior_review(load_state(path), key)
    assert stored.get("revision") == 4
    assert stored.get("rounds") == 1
    assert stored.get("last_head") == "aaa"

    stale = review_record(
        previous,
        head_sha="aaa",
        findings=[
            Finding(
                path="a.py",
                line=1,
                severity="major",
                category="correctness",
                title="Stale blocker",
                detail="",
                fingerprint="stale",
                blocking=True,
            )
        ],
        changed_paths=set(),
        coverage_complete=False,
    )
    assert not save_review_record(
        path,
        key,
        stale,
        expect_last_head="aaa",
        expect_rounds=1,
        expect_revision=3,
    )
    kept = prior_review(load_state(path), key)
    assert kept.get("revision") == 4
    assert kept.get("coverage_complete") is True
    assert kept.get("findings") == []


def test_save_review_record_keeps_other_branch_keys(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    save_state(
        path,
        {
            "reviews": {
                "work|main": {"rounds": 1, "last_head": "aaa", "findings": [], "revision": 1},
                "other|main": {
                    "rounds": 1,
                    "last_head": "zzz",
                    "findings": [{"fingerprint": "keep-me", "title": "Open"}],
                    "revision": 2,
                },
            }
        },
    )
    record = review_record(
        prior_review(load_state(path), "work|main"),
        head_sha="bbb",
        findings=[],
        changed_paths=set(),
        coverage_complete=True,
    )
    assert save_review_record(
        path,
        "work|main",
        record,
        expect_last_head="aaa",
        expect_rounds=1,
        expect_revision=1,
    )
    other = prior_review(load_state(path), "other|main")
    assert other.get("last_head") == "zzz"
    assert other.get("findings")[0]["fingerprint"] == "keep-me"


def test_save_review_record_serializes_overlapping_writers(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    key = "work|main"
    save_state(
        path,
        {"reviews": {key: {"rounds": 1, "last_head": "aaa", "findings": [], "revision": 1}}},
    )
    barrier = threading.Barrier(2)
    results: list[bool] = []

    def writer(head: str) -> None:
        record = review_record(
            prior_review(load_state(path), key),
            head_sha=head,
            findings=[],
            changed_paths=set(),
            coverage_complete=True,
        )
        barrier.wait()
        results.append(
            save_review_record(
                path,
                key,
                record,
                expect_last_head="aaa",
                expect_rounds=1,
                expect_revision=1,
            )
        )

    threads = [
        threading.Thread(target=writer, args=("bbb",)),
        threading.Thread(target=writer, args=("ccc",)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(results) == [False, True]
    stored = prior_review(load_state(path), key)
    assert stored.get("revision") == 2
    assert stored.get("last_head") in {"bbb", "ccc"}


def test_dismiss_findings_closes_model_fingerprints_and_keeps_gates() -> None:
    previous = {
        "rounds": 1,
        "last_head": "aaa",
        "closed": [],
        "findings": [
            {
                "fingerprint": "fp-pin",
                "blocking": True,
                "source": "model",
                "title": "Mutable pin",
            },
            {
                "fingerprint": "fp-cover",
                "blocking": True,
                "source": "gate",
                "title": "Incomplete scout coverage",
            },
            {
                "fingerprint": "fp-note",
                "blocking": False,
                "source": "model",
                "title": "Name is vague",
            },
        ],
        "verdict": "request_changes",
        "summary": "2 blocking findings.",
    }
    stored = dismiss_findings(previous, {"fp-pin", "fp-cover"})
    assert stored["closed"] == ["fp-pin"]
    fps = [item["fingerprint"] for item in stored["findings"]]
    assert fps == ["fp-cover", "fp-note"]
    assert stored["verdict"] == "request_changes"
    assert stored["last_head"] == "aaa"
    assert stored["rounds"] == 1

    cleared = dismiss_findings(stored, {"fp-cover"})
    assert cleared["verdict"] == "request_changes"
    assert [item["fingerprint"] for item in cleared["findings"]] == ["fp-cover", "fp-note"]

    approved = dismiss_findings(stored, {"fp-note"})
    assert approved["closed"] == ["fp-note", "fp-pin"]
    assert approved["verdict"] == "request_changes"

    last = dismiss_findings(
        {
            **previous,
            "findings": [previous["findings"][0]],
        },
        {"fp-pin"},
    )
    assert last["findings"] == []
    assert last["verdict"] == "comment"

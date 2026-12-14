import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sayagaki.spend import admit_review, load_ledger, record_review, spend_blocked


def test_hourly_cap_blocks_the_next_review(tmp_path: Path) -> None:
    ledger = tmp_path / "spend.json"
    now = datetime(2026, 12, 12, 16, 0, tzinfo=UTC)
    for index in range(6):
        record_review(
            ledger,
            repository="DataKnifeAI/sayagaki",
            head_sha=f"sha{index}",
            now=now - timedelta(minutes=index),
        )
    blocked = spend_blocked(
        ledger,
        repository="DataKnifeAI/freya",
        hour_limit=6,
        day_limit=8,
        now=now,
    )
    assert blocked is not None
    assert "last hour" in blocked


def test_pr_hour_cap_does_not_block_another_pull_request(tmp_path: Path) -> None:
    ledger = tmp_path / "spend.json"
    now = datetime(2026, 12, 12, 16, 0, tzinfo=UTC)
    for index in range(4):
        record_review(
            ledger,
            repository="DataKnifeAI/sayagaki",
            head_sha=f"sha{index}",
            pr_key="pr:5",
            now=now - timedelta(minutes=index),
        )
    assert (
        spend_blocked(
            ledger,
            repository="DataKnifeAI/sayagaki",
            hour_limit=20,
            day_limit=0,
            pr_key="pr:5",
            pr_hour_limit=4,
            now=now,
        )
        is not None
    )
    assert (
        spend_blocked(
            ledger,
            repository="DataKnifeAI/sayagaki",
            hour_limit=20,
            day_limit=0,
            pr_key="pr:6",
            pr_hour_limit=4,
            now=now,
        )
        is None
    )


def test_repo_day_cap_does_not_block_another_repo(tmp_path: Path) -> None:
    ledger = tmp_path / "spend.json"
    now = datetime(2026, 12, 12, 16, 0, tzinfo=UTC)
    for index in range(8):
        record_review(
            ledger,
            repository="DataKnifeAI/sayagaki",
            head_sha=f"sha{index}",
            now=now - timedelta(hours=2, minutes=index),
        )
    assert (
        spend_blocked(
            ledger,
            repository="DataKnifeAI/sayagaki",
            hour_limit=6,
            day_limit=8,
            now=now,
        )
        is not None
    )
    assert (
        spend_blocked(
            ledger,
            repository="DataKnifeAI/freya",
            hour_limit=6,
            day_limit=8,
            now=now,
        )
        is None
    )


def test_day_cap_off_does_not_block(tmp_path: Path) -> None:
    ledger = tmp_path / "spend.json"
    now = datetime(2026, 12, 12, 16, 0, tzinfo=UTC)
    for index in range(8):
        record_review(
            ledger,
            repository="DataKnifeAI/sayagaki",
            head_sha=f"sha{index}",
            now=now - timedelta(hours=2, minutes=index),
        )
    assert (
        spend_blocked(
            ledger,
            repository="DataKnifeAI/sayagaki",
            hour_limit=24,
            day_limit=0,
            now=now,
        )
        is None
    )


def test_advisory_channel_does_not_consume_github_hourly_cap(tmp_path: Path) -> None:
    ledger = tmp_path / "spend.json"
    now = datetime(2026, 12, 12, 16, 0, tzinfo=UTC)
    for index in range(6):
        record_review(
            ledger,
            repository="DataKnifeAI/sayagaki",
            head_sha=f"adv{index}",
            channel="advisory",
            now=now - timedelta(minutes=index),
        )
    assert (
        spend_blocked(
            ledger,
            repository="DataKnifeAI/sayagaki",
            hour_limit=6,
            day_limit=8,
            channel="github",
            now=now,
        )
        is None
    )


def test_admit_review_serializes_concurrent_charges(tmp_path: Path) -> None:
    ledger = tmp_path / "spend.json"
    now = datetime(2026, 12, 12, 16, 0, tzinfo=UTC)
    for index in range(5):
        record_review(
            ledger,
            repository="DataKnifeAI/sayagaki",
            head_sha=f"sha{index}",
            now=now - timedelta(minutes=index),
        )
    barrier = threading.Barrier(2)
    results: list[str | None] = []

    def worker(head: str) -> None:
        barrier.wait()
        results.append(
            admit_review(
                ledger,
                repository="DataKnifeAI/sayagaki",
                head_sha=head,
                hour_limit=6,
                day_limit=8,
                now=now,
            )
        )

    threads = [
        threading.Thread(target=worker, args=("aaa",)),
        threading.Thread(target=worker, args=("bbb",)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert results.count(None) == 1
    assert any(item and "last hour" in item for item in results)
    assert len(load_ledger(ledger)) == 6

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


def test_recovery_allows_two_more_after_the_pr_hour_cap(tmp_path: Path) -> None:
    ledger = tmp_path / "spend.json"
    now = datetime(2026, 12, 12, 16, 0, tzinfo=UTC)
    for index in range(4):
        record_review(
            ledger,
            repository="DataKnifeAI/sayagaki",
            head_sha=f"sha{index}",
            pr_key="pr:19",
            now=now - timedelta(minutes=index),
        )
    assert (
        spend_blocked(
            ledger,
            repository="DataKnifeAI/sayagaki",
            hour_limit=24,
            day_limit=0,
            pr_key="pr:19",
            pr_hour_limit=4,
            recovery=True,
            recovery_limit=2,
            now=now,
        )
        is None
    )
    first = admit_review(
        ledger,
        repository="DataKnifeAI/sayagaki",
        head_sha="rec1",
        hour_limit=24,
        day_limit=0,
        pr_key="pr:19",
        pr_hour_limit=4,
        recovery=True,
        recovery_limit=2,
        reason="topped up credits",
        now=now,
    )
    second = admit_review(
        ledger,
        repository="DataKnifeAI/sayagaki",
        head_sha="rec2",
        hour_limit=24,
        day_limit=0,
        pr_key="pr:19",
        pr_hour_limit=4,
        recovery=True,
        recovery_limit=2,
        now=now,
    )
    third = admit_review(
        ledger,
        repository="DataKnifeAI/sayagaki",
        head_sha="rec3",
        hour_limit=24,
        day_limit=0,
        pr_key="pr:19",
        pr_hour_limit=4,
        recovery=True,
        recovery_limit=2,
        now=now,
    )
    assert first is None
    assert second is None
    assert third is not None
    assert "recovery" in third
    entries = load_ledger(ledger)
    recoveries = [item for item in entries if item.get("recovery")]
    assert len(recoveries) == 2
    assert recoveries[0].get("reason") == "topped up credits"


def test_recovery_does_not_bypass_the_org_hour_cap(tmp_path: Path) -> None:
    ledger = tmp_path / "spend.json"
    now = datetime(2026, 12, 12, 16, 0, tzinfo=UTC)
    for index in range(6):
        record_review(
            ledger,
            repository="DataKnifeAI/sayagaki",
            head_sha=f"sha{index}",
            pr_key="pr:19",
            now=now - timedelta(minutes=index),
        )
    blocked = spend_blocked(
        ledger,
        repository="DataKnifeAI/sayagaki",
        hour_limit=6,
        day_limit=0,
        pr_key="pr:19",
        pr_hour_limit=4,
        recovery=True,
        recovery_limit=2,
        now=now,
    )
    assert blocked is not None
    assert "last hour" in blocked
    assert "recovery" not in blocked


def test_normal_admit_cannot_use_recovery_slots(tmp_path: Path) -> None:
    ledger = tmp_path / "spend.json"
    now = datetime(2026, 12, 12, 16, 0, tzinfo=UTC)
    for index in range(4):
        record_review(
            ledger,
            repository="DataKnifeAI/sayagaki",
            head_sha=f"sha{index}",
            pr_key="pr:19",
            now=now - timedelta(minutes=index),
        )
    blocked = spend_blocked(
        ledger,
        repository="DataKnifeAI/sayagaki",
        hour_limit=24,
        day_limit=0,
        pr_key="pr:19",
        pr_hour_limit=4,
        recovery=False,
        recovery_limit=2,
        now=now,
    )
    assert blocked is not None
    assert "cap 4" in blocked


def test_recovery_flag_under_the_pr_cap_does_not_consume_a_slot(tmp_path: Path) -> None:
    ledger = tmp_path / "spend.json"
    now = datetime(2026, 12, 12, 16, 0, tzinfo=UTC)
    assert (
        admit_review(
            ledger,
            repository="DataKnifeAI/sayagaki",
            head_sha="rec0",
            hour_limit=24,
            day_limit=0,
            pr_key="pr:19",
            pr_hour_limit=4,
            recovery=True,
            recovery_limit=2,
            reason="early retry",
            now=now,
        )
        is None
    )
    entries = load_ledger(ledger)
    assert len(entries) == 1
    assert not entries[0].get("recovery")
    assert "reason" not in entries[0]

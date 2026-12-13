from datetime import UTC, datetime, timedelta
from pathlib import Path

from sayagaki.spend import record_review, spend_blocked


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

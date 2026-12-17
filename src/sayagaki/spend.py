"""Review spend caps, counted from a ledger so a restart does not reset them.

The shape follows Inferge's hourly act fuse and Pulseblade's pilot budget:
a rolling hour cap for every model review, and a rolling hour cap per pull request.
A per-repository day cap stays available and is off when the limit is 0.
"""

from __future__ import annotations

import fcntl
import json
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any


class SpendLimit(RuntimeError):
    """Raised when a review would pass a spend cap."""


def _now(now: datetime | None) -> datetime:
    stamp = now or datetime.now(UTC)
    if stamp.tzinfo is None:
        return stamp.replace(tzinfo=UTC)
    return stamp


_LEDGER_LOCK = "_sayagaki-ledger.lock"


@contextmanager
def ledger_lock(path: Path) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.parent / _LEDGER_LOCK
    with lock_path.open("a+", encoding="utf-8") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def admit_review(
    path: Path,
    *,
    repository: str,
    head_sha: str,
    hour_limit: int,
    day_limit: int,
    channel: str = "github",
    pr_key: str = "",
    pr_hour_limit: int = 0,
    recovery: bool = False,
    recovery_limit: int = 0,
    reason: str = "",
    now: datetime | None = None,
) -> str | None:
    """Check spend caps and record the charge under one ledger lock."""
    with ledger_lock(path):
        blocked = spend_blocked(
            path,
            repository=repository,
            hour_limit=hour_limit,
            day_limit=day_limit,
            channel=channel,
            pr_key=pr_key,
            pr_hour_limit=pr_hour_limit,
            recovery=recovery,
            recovery_limit=recovery_limit,
            now=now,
        )
        if blocked:
            return blocked
        using_recovery = False
        if recovery and pr_key:
            using_recovery = (
                spend_blocked(
                    path,
                    repository=repository,
                    hour_limit=hour_limit,
                    day_limit=day_limit,
                    channel=channel,
                    pr_key=pr_key,
                    pr_hour_limit=pr_hour_limit,
                    recovery=False,
                    recovery_limit=0,
                    now=now,
                )
                is not None
            )
        record_review(
            path,
            repository=repository,
            head_sha=head_sha,
            channel=channel,
            pr_key=pr_key,
            recovery=using_recovery,
            reason=reason if using_recovery else "",
            now=now,
        )
        return None


def load_ledger(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    if not isinstance(data, list):
        return []
    return [item for item in data if isinstance(item, dict)]


def save_ledger(path: Path, entries: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(entries, indent=2) + "\n", encoding="utf-8")


def _parse(stamp: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(stamp)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed


def _channel(item: dict[str, Any]) -> str:
    return str(item.get("channel") or "github")


def spend_blocked(
    path: Path,
    *,
    repository: str,
    hour_limit: int,
    day_limit: int,
    channel: str = "github",
    pr_key: str = "",
    pr_hour_limit: int = 0,
    recovery: bool = False,
    recovery_limit: int = 0,
    now: datetime | None = None,
) -> str | None:
    stamp = _now(now)
    entries = load_ledger(path)
    hour_cutoff = stamp - timedelta(hours=1)
    day_cutoff = stamp - timedelta(hours=24)
    hour_used = 0
    day_used = 0
    pr_hour_used = 0
    recovery_used = 0
    for item in entries:
        created = _parse(str(item.get("at") or ""))
        if created is None:
            continue
        if created >= hour_cutoff and _channel(item) == channel:
            hour_used += 1
        if (
            pr_key
            and created >= hour_cutoff
            and _channel(item) == channel
            and str(item.get("repository") or "") == repository
            and str(item.get("pr_key") or "") == pr_key
        ):
            pr_hour_used += 1
            if item.get("recovery"):
                recovery_used += 1
        if (
            created >= day_cutoff
            and _channel(item) == channel
            and str(item.get("repository") or "") == repository
        ):
            day_used += 1
    if hour_limit <= 0:
        return "max_reviews_per_hour=0 (model review disabled)"
    if hour_used >= hour_limit:
        return f"{hour_used} model reviews in the last hour, cap {hour_limit}"
    if pr_key and pr_hour_limit <= 0:
        return "max_reviews_per_pr_per_hour=0 (model review disabled)"
    if pr_key and pr_hour_used >= pr_hour_limit:
        if recovery and recovery_limit > 0 and recovery_used < recovery_limit:
            return None
        if recovery and recovery_limit > 0:
            return (
                f"{recovery_used} recovery reviews for {repository} {pr_key} "
                f"in the last hour, cap {recovery_limit}"
            )
        return (
            f"{pr_hour_used} model reviews for {repository} {pr_key} "
            f"in the last hour, cap {pr_hour_limit}"
        )
    if day_limit > 0 and day_used >= day_limit:
        return (
            f"{day_used} model reviews for {repository} in the last day, cap {day_limit}"
        )
    return None


def record_review(
    path: Path,
    *,
    repository: str,
    head_sha: str,
    channel: str = "github",
    pr_key: str = "",
    recovery: bool = False,
    reason: str = "",
    now: datetime | None = None,
) -> None:
    stamp = _now(now)
    entries = load_ledger(path)
    cutoff = stamp - timedelta(hours=24)
    kept = []
    for item in entries:
        created = _parse(str(item.get("at") or ""))
        if created is not None and created >= cutoff:
            kept.append(item)
    entry: dict[str, Any] = {
        "at": stamp.isoformat(),
        "repository": repository,
        "head_sha": head_sha,
        "channel": channel,
        "pr_key": pr_key,
    }
    if recovery:
        entry["recovery"] = True
        note = reason.strip()[:240]
        if note:
            entry["reason"] = note
    kept.append(entry)
    save_ledger(path, kept)

"""Local round and fingerprint memory."""

from __future__ import annotations

import fcntl
import json
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from sayagaki.models import BLOCKING, Finding

_SEVERITY_RANK = {"info": 0, "minor": 1, "major": 2, "critical": 3}


def _severity_rank(severity: str) -> int:
    return _SEVERITY_RANK.get(severity, 1)


def _raise_blocking_severity(prior: Finding, current: Finding) -> None:
    if _severity_rank(prior.severity) <= _severity_rank(current.severity):
        if prior.blocking and not current.blocking:
            current.blocking = prior.category != "style" and prior.severity in BLOCKING
        return
    current.severity = prior.severity
    current.blocking = prior.severity in BLOCKING and current.category != "style"


def review_key(branch: str, base_ref: str) -> str:
    return f"{branch}|{base_ref}"


def load_state(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {"reviews": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"reviews": {}}
    if not isinstance(data, dict):
        return {"reviews": {}}
    data.setdefault("reviews", {})
    return data


def save_state(path: Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


@contextmanager
def state_lock(path: Path) -> Iterator[None]:
    """Exclusive lock for the review-state file across hosted threads and CLI processes."""
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_name(path.name + ".lock")
    with lock_path.open("a+", encoding="utf-8") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def record_revision(previous: dict[str, Any]) -> int:
    try:
        return int(previous.get("revision") or 0)
    except (TypeError, ValueError):
        return 0


def prior_review(state: dict[str, Any], key: str) -> dict[str, Any]:
    reviews = state.get("reviews") or {}
    item = reviews.get(key) or {}
    return item if isinstance(item, dict) else {}


def coverage_complete(previous: dict[str, Any]) -> bool:
    return previous.get("coverage_complete") is True


def coverage_checkpoint(previous: dict[str, Any]) -> str | None:
    """Return the last fully covered head. Incomplete coverage forces a full retry."""
    if not coverage_complete(previous):
        return None
    head = str(previous.get("last_head") or "").strip()
    return head or None


def finding_from_dict(item: dict[str, Any]) -> Finding | None:
    fingerprint = str(item.get("fingerprint") or "").strip()
    if not fingerprint:
        return None
    try:
        line = int(item.get("line") or 1)
    except (TypeError, ValueError):
        line = 1
    return Finding(
        path=str(item.get("path") or ""),
        line=max(line, 1),
        severity=str(item.get("severity") or "minor"),
        category=str(item.get("category") or "correctness"),
        title=str(item.get("title") or ""),
        detail=str(item.get("detail") or ""),
        evidence=str(item.get("evidence") or ""),
        source=str(item.get("source") or "model"),
        blocking=bool(item.get("blocking")),
        fingerprint=fingerprint,
        confirmed=bool(item.get("confirmed")),
    )


def carry_forward_open(
    previous: dict[str, Any], findings: list[Finding], *, coverage_complete_now: bool
) -> list[Finding]:
    if coverage_complete_now:
        return findings
    closed = set(previous.get("closed") or [])
    open_before = {
        str(item.get("fingerprint")): item
        for item in previous.get("findings") or []
        if isinstance(item, dict) and item.get("fingerprint")
    }
    current = {item.fingerprint for item in findings}
    merged = list(findings)
    for fingerprint, item in open_before.items():
        if fingerprint in closed:
            continue
        carried = finding_from_dict(item)
        if carried is None:
            continue
        if fingerprint in current:
            if carried.blocking or carried.severity in BLOCKING:
                for finding in merged:
                    if finding.fingerprint == fingerprint:
                        _raise_blocking_severity(carried, finding)
                        break
            continue
        merged.append(carried)
    return merged


def _rounds_after(previous: dict[str, Any], *, head_sha: str, coverage_complete_now: bool) -> int:
    prev_rounds = int(previous.get("rounds") or 0)
    if prev_rounds <= 0:
        return 1
    same_head = str(previous.get("last_head") or "") == head_sha
    if not same_head:
        return 1
    if not coverage_complete(previous):
        return prev_rounds if coverage_complete_now else prev_rounds + 1
    return prev_rounds + 1


def review_record(
    previous: dict[str, Any],
    *,
    head_sha: str,
    findings: list[Finding],
    changed_paths: set[str],
    summary: str = "",
    coverage_complete: bool = False,
    truncated: bool = False,
    content_hash: str = "",
    snapshot_hash: str = "",
    verified: bool = False,
    reviewed_chars: int = 0,
    calls: list[Any] | None = None,
) -> dict[str, Any]:
    closed = set(previous.get("closed") or [])
    open_before = {
        item.get("fingerprint"): item
        for item in previous.get("findings") or []
        if isinstance(item, dict) and item.get("fingerprint")
    }
    still_open = {item.fingerprint for item in findings}
    if coverage_complete:
        for fingerprint, item in open_before.items():
            path = str(item.get("path") or "")
            if fingerprint not in still_open and path in changed_paths:
                closed.add(fingerprint)
    stored = findings
    if not coverage_complete:
        stored = carry_forward_open(previous, findings, coverage_complete_now=False)
    return {
        "rounds": _rounds_after(
            previous, head_sha=head_sha, coverage_complete_now=coverage_complete
        ),
        "last_head": head_sha,
        "content_hash": content_hash,
        "snapshot_hash": snapshot_hash,
        "verified": bool(verified),
        "truncated": bool(truncated),
        "reviewed_chars": int(reviewed_chars) if truncated else 0,
        "closed": sorted(closed),
        "findings": [item.to_dict() for item in stored],
        "verdict": "request_changes" if any(item.blocking for item in stored) else "comment",
        "summary": summary,
        "coverage_complete": bool(coverage_complete),
        "calls": _stored_call_dicts(calls),
        "revision": record_revision(previous),
    }


def _stored_call_dicts(calls: list[Any] | None) -> list[dict[str, Any]]:
    stored: list[dict[str, Any]] = []
    for item in calls or []:
        if isinstance(item, dict):
            stored.append(dict(item))
            continue
        to_dict = getattr(item, "__dict__", None)
        if isinstance(to_dict, dict):
            stored.append(
                {
                    "role": str(getattr(item, "role", "") or ""),
                    "model": str(getattr(item, "model", "") or ""),
                    "ok": bool(getattr(item, "ok", False)),
                    "latency_ms": int(getattr(item, "latency_ms", 0) or 0),
                    "prompt_tokens": int(getattr(item, "prompt_tokens", 0) or 0),
                    "completion_tokens": int(getattr(item, "completion_tokens", 0) or 0),
                    "cost_usd": float(getattr(item, "cost_usd", 0) or 0),
                    "error": str(getattr(item, "error", "") or ""),
                }
            )
    return stored


def dismiss_findings(previous: dict[str, Any], fingerprints: set[str]) -> dict[str, Any]:
    """Close operator-dismissed fingerprints on the current head.

    Gate findings stay open. The head and round counters do not change.
    """
    closed = {str(item) for item in (previous.get("closed") or []) if item}
    remaining: list[dict[str, Any]] = []
    for item in previous.get("findings") or []:
        if not isinstance(item, dict):
            continue
        fingerprint = str(item.get("fingerprint") or "").strip()
        source = str(item.get("source") or "")
        if fingerprint in fingerprints and source != "gate":
            closed.add(fingerprint)
            continue
        remaining.append(item)
    stored = dict(previous)
    stored["closed"] = sorted(closed)
    stored["findings"] = remaining
    stored["verdict"] = (
        "request_changes" if any(item.get("blocking") for item in remaining) else "comment"
    )
    return stored


def save_review_record(
    path: Path,
    key: str,
    record: dict[str, Any],
    *,
    expect_last_head: str,
    expect_rounds: int,
    expect_revision: int | None = None,
) -> bool:
    with state_lock(path):
        state = load_state(path)
        current = prior_review(state, key)
        if str(current.get("last_head") or "") != expect_last_head:
            return False
        if int(current.get("rounds") or 0) != expect_rounds:
            return False
        current_revision = record_revision(current)
        if expect_revision is not None and current_revision != expect_revision:
            return False
        stored = dict(record)
        stored["revision"] = current_revision + 1
        reviews = dict(state.get("reviews") or {})
        reviews[key] = stored
        state["reviews"] = reviews
        save_state(path, state)
        return True

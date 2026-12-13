"""Local round and fingerprint memory."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from sayagaki.models import Finding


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
    path.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")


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


def remember(
    state: dict[str, Any],
    key: str,
    *,
    head_sha: str,
    findings: list[Finding],
    changed_paths: set[str],
    summary: str = "",
    coverage_complete: bool = False,
) -> dict[str, Any]:
    previous = prior_review(state, key)
    closed = set(previous.get("closed") or [])
    open_before = {
        item.get("fingerprint"): item
        for item in previous.get("findings") or []
        if isinstance(item, dict) and item.get("fingerprint")
    }
    still_open = {item.fingerprint for item in findings}
    for fingerprint, item in open_before.items():
        path = str(item.get("path") or "")
        if fingerprint not in still_open and path in changed_paths:
            closed.add(fingerprint)
    state.setdefault("reviews", {})[key] = {
        "rounds": int(previous.get("rounds") or 0) + 1,
        "last_head": head_sha,
        "closed": sorted(closed),
        "findings": [item.to_dict() for item in findings],
        "verdict": "request_changes" if any(item.blocking for item in findings) else "comment",
        "summary": summary,
        "coverage_complete": bool(coverage_complete),
    }
    return state

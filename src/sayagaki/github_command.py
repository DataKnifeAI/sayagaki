"""Parse operator commands on Sayagaki GitHub review threads."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

COMMAND_RE = re.compile(
    r"^\s*@(?:sayagaki|dkai-sayagaki)\s+(resolve|approve)\s*$",
    re.IGNORECASE,
)
REVIEW_RE = re.compile(
    r"^\s*@(?:sayagaki|dkai-sayagaki)\s+review(?:\s+(.*?))?\s*$",
    re.IGNORECASE,
)
WRITE_ASSOCIATIONS = {"OWNER", "MEMBER", "COLLABORATOR"}
BOT_LOGINS = {"dkai-sayagaki", "dkai-sayagaki[bot]", "github-actions", "github-actions[bot]"}


@dataclass(frozen=True)
class ReviewCommand:
    action: str
    scope: str
    pull_request: str
    in_reply_to_id: int | None = None
    reason: str = ""


def parse_review_command(event: dict[str, Any]) -> ReviewCommand | None:
    """Return a resolve, approve, or review command, or None when the comment is not one."""
    if str(event.get("action") or "") != "created":
        return None
    comment = event.get("comment")
    if not isinstance(comment, dict):
        return None
    login = str(((comment.get("user") or {}).get("login")) or "").strip().lower()
    if login in BOT_LOGINS:
        return None
    association = str(comment.get("author_association") or "").upper()
    if association not in WRITE_ASSOCIATIONS:
        return None
    body = str(comment.get("body") or "")
    match = COMMAND_RE.match(body)
    review_match = None if match is not None else REVIEW_RE.match(body)
    if match is None and review_match is None:
        return None
    action = match.group(1).lower() if match is not None else "review"
    reason = (review_match.group(1) or "").strip() if review_match is not None else ""
    in_reply = comment.get("in_reply_to_id")
    try:
        reply_id = int(in_reply) if in_reply is not None else None
    except (TypeError, ValueError):
        reply_id = None
    pull_request = _pull_request_number(event)
    if not pull_request:
        return None
    if reply_id is not None:
        if action != "resolve":
            return None
        return ReviewCommand(
            action="resolve",
            scope="thread",
            pull_request=pull_request,
            in_reply_to_id=reply_id,
        )
    issue = event.get("issue")
    if isinstance(issue, dict) and "pull_request" not in issue:
        return None
    return ReviewCommand(action=action, scope="all", pull_request=pull_request, reason=reason)


def _pull_request_number(event: dict[str, Any]) -> str:
    pull = event.get("pull_request")
    if isinstance(pull, dict) and pull.get("number"):
        return str(pull["number"])
    issue = event.get("issue")
    if isinstance(issue, dict) and "pull_request" in issue and issue.get("number"):
        return str(issue["number"])
    return ""


def fingerprints_to_close(command: ReviewCommand, threads: list[dict[str, Any]]) -> set[str]:
    """Fingerprints the operator command should dismiss on the stored appraisal."""
    if command.scope == "thread":
        for thread in threads:
            ids = thread.get("comment_ids") or []
            if command.in_reply_to_id in ids:
                key = str(thread.get("key") or "").strip()
                return {key} if key else set()
        return set()
    return {
        str(thread.get("key") or "").strip()
        for thread in threads
        if thread.get("key") and not thread.get("resolved")
    }

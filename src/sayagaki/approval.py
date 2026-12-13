"""Map an appraisal to a GitHub pull request review."""

from __future__ import annotations


def review_event(payload: dict) -> str | None:
    """Return APPROVE, REQUEST_CHANGES, or None when the payload is not an appraisal."""
    if not isinstance(payload, dict):
        return None
    verdict = str(payload.get("verdict") or "")
    if verdict == "error":
        return None
    findings = payload.get("findings") or []
    blocking = any(isinstance(item, dict) and item.get("blocking") for item in findings)
    if verdict == "request_changes" or blocking:
        return "REQUEST_CHANGES"
    if verdict == "comment":
        return "APPROVE"
    return None


def publish_github_review(
    payload: dict, *, approve: bool = True, pr_head_sha: str = ""
) -> tuple[str, dict, str]:
    """Build the GitHub API body for an appraisal.

    Returns ``(label, body, kind)`` where ``kind`` is ``review`` or ``comment``.
    """
    body = review_body(payload)
    event = review_event(payload) or ""
    if event == "APPROVE" and not approve:
        event = ""
    head_sha = str(payload.get("head_sha") or "").strip()
    expected = pr_head_sha.strip()
    if expected and head_sha and head_sha != "unknown" and expected != head_sha:
        stale = (
            f"{body}\n\n_Review skipped: appraisal is for `{head_sha[:12]}` "
            f"but the pull request head is `{expected[:12]}`._"
        )
        return "stale_head", {"body": stale}, "comment"
    if event in {"APPROVE", "REQUEST_CHANGES"}:
        posted: dict = {"body": body, "event": event}
        if head_sha and head_sha != "unknown":
            posted["commit_id"] = head_sha
        return event, posted, "review"
    return event or "comment", {"body": body}, "comment"


def review_body(payload: dict) -> str:
    lines = [
        "## Sayagaki appraisal",
        "",
        f"**Verdict:** {payload.get('verdict', 'error')}",
        f"**Summary:** {payload.get('summary') or payload.get('error') or 'No summary.'}",
        "",
    ]
    event = review_event(payload)
    if event == "APPROVE":
        lines.append("Approved. No blocking findings.")
        lines.append("")
    elif event == "REQUEST_CHANGES":
        lines.append("Changes requested for blocking findings.")
        lines.append("")
    findings = payload.get("findings") or []
    if not findings:
        lines.append("No findings.")
    for item in findings:
        if not isinstance(item, dict):
            continue
        where = f"{item.get('path')}:{item.get('line')}"
        lines.append(f"- `{item.get('severity')}` `{where}` — {item.get('title')}")
    lines.append("")
    return "\n".join(lines)

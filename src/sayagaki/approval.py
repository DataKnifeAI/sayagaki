"""Map an appraisal to a GitHub pull request review."""

from __future__ import annotations

SAYGAKI_MARK = "<!-- sayagaki:{key} -->"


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


def finding_key(item: dict) -> str:
    """Stable id for one finding so a later review can match its thread."""
    fingerprint = str(item.get("fingerprint") or "").strip()
    if fingerprint:
        return fingerprint
    path = str(item.get("path") or "").strip()
    line = str(item.get("line") or "").strip()
    title = str(item.get("title") or "").strip()
    return f"{path}:{line}:{title}"


def finding_marker(item: dict) -> str:
    return SAYGAKI_MARK.format(key=finding_key(item))


def finding_comment_body(item: dict) -> str:
    """Body for one resolvable review thread."""
    severity = str(item.get("severity") or "minor").strip() or "minor"
    title = str(item.get("title") or "Finding").strip() or "Finding"
    detail = str(item.get("detail") or "").strip()
    evidence = str(item.get("evidence") or "").strip()
    lines = [f"**{severity}** {title}", ""]
    if detail:
        lines.extend([detail, ""])
    if evidence:
        lines.extend(["Evidence:", "", f"```\n{evidence}\n```", ""])
    lines.append(finding_marker(item))
    return "\n".join(lines).strip() + "\n"


def publish_github_review(
    payload: dict,
    *,
    approve: bool = True,
    pr_head_sha: str = "",
    comments: list[dict] | None = None,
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
        if comments:
            posted["comments"] = comments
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
    cost_line = review_cost_line(payload)
    if cost_line:
        lines.extend(["", cost_line])
    lines.append("")
    return "\n".join(lines)


def review_cost_line(payload: dict) -> str:
    """One line for the model spend of this appraisal."""
    calls = payload.get("calls") or []
    if not isinstance(calls, list) or not calls:
        return ""
    prompt = 0
    completion = 0
    cost = 0.0
    priced = False
    for call in calls:
        if not isinstance(call, dict):
            continue
        prompt += int(call.get("prompt_tokens") or 0)
        completion += int(call.get("completion_tokens") or 0)
        raw = call.get("cost_usd")
        try:
            amount = float(raw)
        except (TypeError, ValueError):
            amount = 0.0
        if amount:
            priced = True
            cost += amount
    tokens = f"{prompt}+{completion} tokens"
    if priced:
        return f"Review cost: ${cost:.4f} ({tokens}, {len(calls)} model calls)."
    return f"Review cost: unavailable ({tokens}, {len(calls)} model calls)."

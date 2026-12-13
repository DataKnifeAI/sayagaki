"""Map an appraisal to a GitHub pull request review."""

from __future__ import annotations


def review_event(payload: dict) -> str | None:
    """Return APPROVE, REQUEST_CHANGES, or None when the payload is not an appraisal."""
    if not isinstance(payload, dict):
        return None
    verdict = str(payload.get("verdict") or "")
    findings = payload.get("findings") or []
    blocking = any(isinstance(item, dict) and item.get("blocking") for item in findings)
    if verdict == "request_changes" or blocking:
        return "REQUEST_CHANGES"
    if verdict == "comment":
        return "APPROVE"
    return None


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

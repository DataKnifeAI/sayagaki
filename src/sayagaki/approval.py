"""Map an appraisal to a GitHub pull request review."""

from __future__ import annotations

from collections import defaultdict

from sayagaki.models import CATEGORY_LABELS, FINDING_TYPES, SEVERITIES

SAYGAKI_MARK = "<!-- sayagaki:{key} -->"
REVIEW_KEYWORD = "sayagaki-review"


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
    lines = [f"<!-- {REVIEW_KEYWORD} -->", "", f"**{severity}** {title}", ""]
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
        "## Review Report",
        "",
        f"<!-- {REVIEW_KEYWORD} -->",
        "",
        f"**Verdict:** {payload.get('verdict', 'error')}",
        f"**Summary:** {payload.get('summary') or payload.get('error') or 'No summary.'}",
        "",
    ]
    findings = [item for item in (payload.get("findings") or []) if isinstance(item, dict)]
    if not findings:
        lines.append("No findings.")
        lines.append("")
    else:
        lines.extend(_findings_bar(findings))
        lines.extend(_grouped_findings(findings))
        lines.extend(_rubric_lines())
    lines.extend([*review_stats_lines(payload), ""])
    return "\n".join(lines)


def review_cost_line(payload: dict) -> str:
    """One line for the model spend of this appraisal."""
    stats = _call_stats(payload)
    if stats is None:
        return ""
    tokens = f"{stats['prompt']}+{stats['completion']} tokens"
    calls = stats["calls"]
    if stats["priced"]:
        return f"Review cost: ${stats['cost']:.4f} ({tokens}, {calls} model calls)."
    return f"Review cost: unavailable ({tokens}, {calls} model calls)."


def review_stats_lines(payload: dict) -> list[str]:
    """Cost, model, and call stats for the published review comment."""
    lines = ["### Review stats"]
    round_no = payload.get("round")
    if round_no not in {None, ""}:
        lines.append(f"- Round: {round_no}")
    if "incremental" in payload:
        lines.append(f"- Mode: {'incremental' if payload.get('incremental') else 'full'}")
    if payload.get("truncated"):
        lines.append("- Diff: truncated")
    head = str(payload.get("head_sha") or "").strip()
    if head and head != "unknown":
        lines.append(f"- Head: `{head[:12]}`")
    floor = str(payload.get("blocking_floor") or "major").strip() or "major"
    lines.append(f"- Floor: {floor}")
    stats = _call_stats(payload)
    if stats is None:
        lines.append("- Cost: unavailable")
        lines.append("- Models: unavailable")
        return lines
    if stats["priced"]:
        lines.append(f"- Cost: ${stats['cost']:.4f}")
    else:
        lines.append("- Cost: unavailable")
    lines.append(f"- Tokens: {stats['prompt']}+{stats['completion']}")
    lines.append(f"- Latency: {stats['latency_ms']} ms")
    lines.append(f"- Calls: {stats['calls']}")
    lines.append("- Models:")
    for call in stats["rows"]:
        status = "ok" if call.get("ok", True) else f"failed: {call.get('error') or 'no reply'}"
        cost = ""
        try:
            amount = float(call.get("cost_usd") or 0)
        except (TypeError, ValueError):
            amount = 0.0
        if amount:
            cost = f" · ${amount:.4f}"
        lines.append(
            f"  - {call.get('role') or 'model'} `{call.get('model') or 'unknown'}` "
            f"{status} · {int(call.get('latency_ms') or 0)} ms · "
            f"{int(call.get('prompt_tokens') or 0)}"
            f"+{int(call.get('completion_tokens') or 0)} tokens"
            f"{cost}"
        )
    return lines


def _call_stats(payload: dict) -> dict | None:
    calls = payload.get("calls") or []
    if not isinstance(calls, list) or not calls:
        return None
    rows = [call for call in calls if isinstance(call, dict)]
    if not rows:
        return None
    prompt = 0
    completion = 0
    latency = 0
    cost = 0.0
    priced = False
    for call in rows:
        prompt += int(call.get("prompt_tokens") or 0)
        completion += int(call.get("completion_tokens") or 0)
        latency += int(call.get("latency_ms") or 0)
        raw = call.get("cost_usd")
        try:
            amount = float(raw)
        except (TypeError, ValueError):
            amount = 0.0
        if amount:
            priced = True
            cost += amount
    return {
        "rows": rows,
        "prompt": prompt,
        "completion": completion,
        "latency_ms": latency,
        "cost": cost,
        "priced": priced,
        "calls": len(rows),
    }


_RUBRIC = (
    ("Correctness", "Bugs, broken branches, failing edges."),
    ("Security", "Authz and RBAC that grants or drops the wrong access."),
    ("Secret", "Keys, tokens, and credentials in the diff."),
    ("Contract", "API, CRD, or test contracts the diff breaks."),
    ("Coverage", "Scouts that skipped files, or tests the change needed and did not add."),
    ("Maintainability", "Structure that will rot; not a style nit."),
    ("Style", "Naming and formatting. Notes only — never REQUEST_CHANGES."),
)


_BAR_WIDTH = 20


def _findings_bar(findings: list[dict]) -> list[str]:
    counts = {sev: 0 for sev in SEVERITIES}
    for item in findings:
        sev = str(item.get("severity") or "").strip().lower()
        if sev in counts:
            counts[sev] += 1
    peak = max(counts.values()) or 1
    lines = ["### Findings by severity", "", "<pre>"]
    for sev in SEVERITIES:
        n = counts[sev]
        filled = 0 if n == 0 else min(_BAR_WIDTH, max(1, round(n * _BAR_WIDTH / peak)))
        bar = "█" * filled + "░" * (_BAR_WIDTH - filled)
        lines.append(f"{sev:<8}  {bar}  {n}")
    lines.extend(["</pre>", ""])
    return lines


def _grouped_findings(findings: list[dict]) -> list[str]:
    by_sev: dict[str, list[dict]] = {sev: [] for sev in SEVERITIES}
    for item in findings:
        sev = str(item.get("severity") or "minor").strip().lower()
        if sev not in by_sev:
            sev = "minor"
        by_sev[sev].append(item)
    lines: list[str] = []
    for sev in SEVERITIES:
        items = by_sev[sev]
        if not items:
            continue
        open_attr = " open" if sev in {"critical", "major"} else ""
        lines.append(f"<details{open_attr}>")
        lines.append(f"<summary>{sev} ({len(items)})</summary>")
        lines.append("")
        by_type: dict[str, list[dict]] = defaultdict(list)
        order: list[str] = []
        for item in items:
            cat = str(item.get("category") or "correctness").strip().lower() or "correctness"
            if cat not in by_type:
                order.append(cat)
            by_type[cat].append(item)
        type_order = [key for key in FINDING_TYPES if key in by_type] + [
            key for key in order if key not in FINDING_TYPES
        ]
        for cat in type_order:
            label = CATEGORY_LABELS.get(cat, cat.replace("_", " ").title())
            lines.append(f"#### {label}")
            lines.append("")
            for item in by_type[cat]:
                where = f"{item.get('path')}:{item.get('line')}"
                title = str(item.get("title") or "Finding").strip() or "Finding"
                lines.append(f"- `{where}` — {title}")
            lines.append("")
        lines.append("</details>")
        lines.append("")
    return lines


def _rubric_lines() -> list[str]:
    lines = [
        "<details>",
        "<summary>What this review checks</summary>",
        "",
    ]
    for title, detail in _RUBRIC:
        lines.append(f"**{title}.** {detail}")
        lines.append("")
    lines.append("</details>")
    lines.append("")
    return lines


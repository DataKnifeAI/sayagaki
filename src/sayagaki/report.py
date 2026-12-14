"""Render an appraisal."""

from __future__ import annotations

import json

from sayagaki.models import Appraisal


def render_json(appraisal: Appraisal) -> str:
    return json.dumps(appraisal.to_dict(), indent=2) + "\n"


def render_markdown(appraisal: Appraisal) -> str:
    lines = [
        "# Sayagaki appraisal",
        "",
        f"**Verdict:** {appraisal.verdict}",
        f"**Summary:** {appraisal.summary}",
        f"**Round:** {appraisal.round}",
        f"**Branch:** {appraisal.branch} @ {appraisal.head_sha[:12]}",
        f"**Base:** {appraisal.base_ref}",
        f"**Incremental:** {'yes' if appraisal.incremental else 'no'}",
    ]
    if appraisal.truncated:
        lines.append("**Diff:** truncated to the configured budget")
    if appraisal.notes:
        lines.extend(["", "## Notes"])
        lines.extend(f"- {note}" for note in appraisal.notes)
    lines.extend(["", "## Findings"])
    if not appraisal.findings:
        lines.append("None.")
    for item in appraisal.findings:
        flag = "blocking" if item.blocking else "note"
        lines.append(
            f"- `{item.severity}` {flag} `{item.path}:{item.line}` — {item.title}"
        )
        if item.detail:
            lines.append(f"  - {item.detail}")
    if appraisal.calls:
        lines.extend(["", "## Models"])
        for call in appraisal.calls:
            status = "ok" if call.ok else f"failed: {call.error}"
            cost = f" · ${call.cost_usd:.4f}" if call.cost_usd else ""
            lines.append(
                f"- {call.role} `{call.model}` {status} · {call.latency_ms} ms · "
                f"{call.prompt_tokens}+{call.completion_tokens} tokens{cost}"
            )
    lines.append("")
    return "\n".join(lines)

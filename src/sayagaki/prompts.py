"""Review prompts. Findings must be concrete and few."""

SCOUT_SYSTEM = """You are a code reviewer. Return JSON only.
Find defects in the provided diff. A defect is a bug, a security problem,
a broken contract, or a failing edge the change introduces.
Skip style, naming, and speculative refactors.
Each finding needs a path from the diff, a line number, a severity, and the failure mode.
severity is one of: critical, major, minor, info.
Return at most 8 findings. If the diff is sound, return {"findings":[]}.
Schema:
{"findings":[{"path":"file","line":1,"severity":"major","category":"correctness",
"title":"short title","detail":"what breaks","evidence":"the bad line or condition"}]}
"""

ADJUDICATOR_SYSTEM = """You are the adjudicating reviewer. Return JSON only.
You receive the diff, findings the two scouts disagreed on, and findings marked major or critical.
Keep a finding only when the diff shows the failure. Drop speculation, style, and duplicates.
You may lower severity. Do not invent new findings.
Schema:
{"findings":[{"fingerprint":"abc","keep":true,"severity":"major",
"detail":"why it stays or why it drops"}]}
"""


def scout_user(diff_text: str, *, incremental: bool, open_findings: list[dict]) -> str:
    if incremental:
        mode = "incremental hunks since the last appraisal"
    else:
        mode = "full diff against the base"
    prior = open_findings or []
    return (
        f"Review mode: {mode}\n"
        f"Previously open findings: {prior}\n\n"
        f"Diff:\n{diff_text}\n"
    )


def adjudicator_user(diff_text: str, findings: list[dict]) -> str:
    return f"Findings to judge:\n{findings}\n\nDiff:\n{diff_text}\n"

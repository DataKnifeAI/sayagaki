"""Deterministic gates that run before any model call."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

from sayagaki.diff import ReviewDiff
from sayagaki.models import Finding

SECRET_PATTERNS = (
    ("private-key", re.compile(r"-----BEGIN (?:RSA |OPENSSH |EC )?PRIVATE KEY-----")),
    ("aws-key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("github-token", re.compile(r"\bgh[pousr]_[A-Za-z0-9_]{20,}\b")),
    ("slack-token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b")),
    (
        "assigned-secret",
        re.compile(
            r"""(?i)(api[_-]?key|secret|token|password)\s*[:=]\s*['\"][^'\"]{8,}['\"]"""
        ),
    ),
)


def scan_secrets(diff: ReviewDiff) -> list[Finding]:
    findings: list[Finding] = []
    for change in diff.files:
        for line_no, text in change.added_lines:
            for name, pattern in SECRET_PATTERNS:
                if pattern.search(text):
                    findings.append(
                        Finding(
                            path=change.path,
                            line=line_no,
                            severity="critical",
                            category="secret",
                            title=f"Possible secret added ({name})",
                            detail=(
                        "The added line matches a secret pattern. "
                        "Remove it and rotate the credential."
                    ),
                            evidence="[redacted]",
                            source="gate",
                            blocking=True,
                        )
                    )
                    break
    return findings


def has_verify_target(repo: Path) -> bool:
    makefile = repo / "Makefile"
    if not makefile.is_file():
        return False
    try:
        text = makefile.read_text(encoding="utf-8")
    except OSError:
        return False
    return bool(re.search(r"(?m)^verify\s*:", text))


def run_verify(repo: Path, timeout_s: float = 180) -> Finding | None:
    if not has_verify_target(repo):
        return Finding(
            path="Makefile",
            line=1,
            severity="info",
            category="verify",
            title="No make verify target",
            detail="This repository has no verify gate, so the model review continued.",
            evidence="",
            source="gate",
            blocking=False,
        )
    try:
        result = subprocess.run(
            ["make", "verify"],
            cwd=repo,
            check=False,
            capture_output=True,
            text=True,
            timeout=timeout_s,
        )
    except subprocess.TimeoutExpired:
        return Finding(
            path="Makefile",
            line=1,
            severity="major",
            category="verify",
            title="make verify timed out",
            detail=f"The verify gate did not finish within {int(timeout_s)} seconds.",
            evidence="",
            source="gate",
            blocking=True,
        )
    if result.returncode == 0:
        return None
    output = (result.stdout + "\n" + result.stderr).strip()
    return Finding(
        path="Makefile",
        line=1,
        severity="major",
        category="verify",
        title="make verify failed",
        detail="The repository verify gate failed. Fix that before asking the models to review.",
        evidence=output[-1200:],
        source="gate",
        blocking=True,
    )

"""Stable finding fingerprints."""

from __future__ import annotations

import hashlib
import re

from sayagaki.models import DEFAULT_FLOOR, Finding, finding_blocks


def normalize_title(title: str) -> str:
    text = title.lower()
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return " ".join(text.split())


def fingerprint_for(finding: Finding) -> str:
    line_bucket = max(finding.line, 0) // 8
    raw = f"{finding.path}|{finding.category}|{normalize_title(finding.title)}|{line_bucket}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def stamp(findings: list[Finding], *, floor: str = DEFAULT_FLOOR) -> list[Finding]:
    for item in findings:
        if not item.fingerprint:
            item.fingerprint = fingerprint_for(item)
        item.blocking = finding_blocks(item.severity, item.category, floor)
    return findings

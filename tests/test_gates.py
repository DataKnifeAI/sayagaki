from pathlib import Path

from sayagaki.diff import FileChange, ReviewDiff
from sayagaki.gates import scan_secrets


def _diff(line: str) -> ReviewDiff:
    return ReviewDiff(
        repo=Path("."),
        base_ref="main",
        base_sha="a",
        head_sha="b",
        branch="work",
        text="",
        files=[FileChange(path="settings.py", added_lines=[(4, line)])],
        incremental=False,
        truncated=False,
    )


def test_secret_scan_flags_assigned_key() -> None:
    findings = scan_secrets(_diff('api_key = "super-secret-value"'))
    assert len(findings) == 1
    assert findings[0].blocking is True
    assert findings[0].evidence == "[redacted]"


def test_secret_scan_ignores_normal_line() -> None:
    assert scan_secrets(_diff("timeout = 30")) == []

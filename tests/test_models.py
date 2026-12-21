from sayagaki.fingerprint import stamp
from sayagaki.models import Finding, finding_blocks


def test_finding_blocks_respects_floor_and_never_style_or_info() -> None:
    assert finding_blocks("major", "correctness", "major")
    assert finding_blocks("critical", "secret", "critical")
    assert not finding_blocks("major", "correctness", "critical")
    assert finding_blocks("minor", "security", "minor")
    assert not finding_blocks("minor", "correctness", "major")
    assert not finding_blocks("major", "style", "major")
    assert not finding_blocks("critical", "style", "critical")
    assert not finding_blocks("info", "correctness", "minor")


def test_stamp_applies_blocking_floor() -> None:
    items = stamp(
        [
            Finding("a.py", 1, "major", "correctness", "bug", "detail"),
            Finding("a.py", 2, "minor", "correctness", "edge", "detail"),
            Finding("a.py", 3, "major", "style", "rename", "detail"),
        ],
        floor="minor",
    )
    assert items[0].blocking
    assert items[1].blocking
    assert not items[2].blocking
    critical_only = stamp(
        [Finding("a.py", 1, "major", "correctness", "bug", "detail")],
        floor="critical",
    )
    assert not critical_only[0].blocking

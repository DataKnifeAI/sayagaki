from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SKILL = ROOT / "skills" / "sayagaki" / "SKILL.md"
PROJECT_SKILL = ROOT / ".cursor" / "skills" / "sayagaki" / "SKILL.md"


def test_skill_describes_pre_github_review() -> None:
    text = SKILL.read_text(encoding="utf-8")
    assert text.startswith("---\nname: sayagaki\n")
    assert "before a pull request" in text.lower() or "before GitHub" in text
    assert "review_local" in text
    assert "review_diff" in text
    assert "SAYAGAKI_URL" in text
    assert "SAYAGAKI_API_TOKEN" in text
    assert "sayagaki mcp" in text
    assert "sayagaki review --json" in text
    assert "Do not" in text
    assert "pull request" in text.lower()
    lowered = text.lower()
    assert "open, comment on, approve" in lowered


def test_project_skill_matches_packaged_skill() -> None:
    assert PROJECT_SKILL.read_text(encoding="utf-8") == SKILL.read_text(encoding="utf-8")

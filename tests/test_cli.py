import subprocess
from pathlib import Path

from sayagaki.cli import main


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


def test_gates_only_reports_secret(tmp_path: Path, capsys) -> None:
    _git(tmp_path, "init", "-b", "main")
    _git(tmp_path, "config", "user.email", "dev@example.com")
    _git(tmp_path, "config", "user.name", "Dev")
    (tmp_path / "app.py").write_text("print('ok')\n", encoding="utf-8")
    _git(tmp_path, "add", "app.py")
    _git(tmp_path, "commit", "-m", "init")
    (tmp_path / "app.py").write_text('api_key = "super-secret-value"\n', encoding="utf-8")

    code = main(["review", "--repo", str(tmp_path), "--gates-only", "--base", "HEAD"])
    captured = capsys.readouterr()
    assert code == 2
    assert "Possible secret" in captured.out
    assert "super-secret-value" not in captured.out

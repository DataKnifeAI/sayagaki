import json
import subprocess
from datetime import datetime, timedelta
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


def test_token_create_list_revoke(tmp_path: Path, capsys, monkeypatch) -> None:
    monkeypatch.setenv("SAYAGAKI_STATE_DIR", str(tmp_path))
    code = main(["token", "create", "--name", "github-org", "--channel", "github"])
    created = json.loads(capsys.readouterr().out)
    assert code == 0
    assert created["token"].startswith("sgk_")
    assert created["name"] == "github-org"
    created_at = datetime.fromisoformat(created["created"])
    expires = datetime.fromisoformat(created["expires"])
    assert (expires - created_at) == timedelta(days=90)
    plaintext = created["token"]

    code = main(["token", "list"])
    listed = json.loads(capsys.readouterr().out)
    assert code == 0
    assert listed[0]["id"] == created["id"]
    assert "token" not in listed[0]
    assert "hash" not in listed[0]
    assert plaintext not in json.dumps(listed)

    code = main(["token", "revoke", created["id"]])
    revoked = json.loads(capsys.readouterr().out)
    assert code == 0
    assert revoked["revoked"] is True

    code = main(["token", "list"])
    listed = json.loads(capsys.readouterr().out)
    assert code == 0
    assert listed[0]["revoked"] is not None


def test_token_create_requires_state_dir(monkeypatch, capsys) -> None:
    monkeypatch.delenv("SAYAGAKI_STATE_DIR", raising=False)
    code = main(["token", "create", "--name", "github-org"])
    captured = capsys.readouterr()
    assert code == 3
    assert "SAYAGAKI_STATE_DIR" in captured.err

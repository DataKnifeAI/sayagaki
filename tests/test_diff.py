import subprocess
from pathlib import Path

from sayagaki.diff import collect_diff, parse_files


def test_parse_files_tracks_added_lines() -> None:
    diff = """diff --git a/app.py b/app.py
--- a/app.py
+++ b/app.py
@@ -10,3 +10,4 @@
 keep
-old
+new
+more
 tail
"""
    files = parse_files(diff)
    assert len(files) == 1
    assert files[0].path == "app.py"
    assert files[0].added_lines == [(11, "new"), (12, "more")]


def test_parse_new_file() -> None:
    diff = """diff --git a/new.py b/new.py
new file mode 100644
--- /dev/null
+++ b/new.py
@@ -0,0 +1,2 @@
+alpha
+beta
"""
    files = parse_files(diff)
    assert files[0].path == "new.py"
    assert files[0].added_lines[0] == (1, "alpha")
    assert Path(files[0].path).name == "new.py"


def test_untracked_binary_is_listed(tmp_path: Path) -> None:
    subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=sayagaki",
            "-c",
            "user.email=sayagaki@example.com",
            "commit",
            "--allow-empty",
            "-m",
            "init",
        ],
        cwd=tmp_path,
        check=True,
        capture_output=True,
    )
    asset = tmp_path / "docs" / "assets" / "hero.jpg"
    asset.parent.mkdir(parents=True)
    asset.write_bytes(b"\xff\xd8\xff")
    diff = collect_diff(tmp_path, base="HEAD")
    assert "Binary file docs/assets/hero.jpg added" in diff.text

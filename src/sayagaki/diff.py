"""Collect the review diff from a git repository."""

from __future__ import annotations

import subprocess
from dataclasses import dataclass, field
from pathlib import Path

TEXT_SUFFIXES = {
    ".py",
    ".rs",
    ".go",
    ".js",
    ".jsx",
    ".ts",
    ".tsx",
    ".json",
    ".yml",
    ".yaml",
    ".toml",
    ".md",
    ".sh",
    ".css",
    ".html",
    ".sql",
}


class GitError(RuntimeError):
    """Raised when a git command fails."""


@dataclass
class FileChange:
    path: str
    added_lines: list[tuple[int, str]] = field(default_factory=list)


@dataclass
class ReviewDiff:
    repo: Path
    base_ref: str
    base_sha: str
    head_sha: str
    branch: str
    text: str
    files: list[FileChange]
    incremental: bool
    truncated: bool

    @property
    def paths(self) -> set[str]:
        return {item.path for item in self.files}


def git(repo: Path, *args: str, check: bool = True) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=False,
        capture_output=True,
        text=True,
    )
    if check and result.returncode != 0:
        detail = (result.stderr or result.stdout or "git failed").strip()
        raise GitError(detail)
    return result.stdout


def find_repo(start: Path) -> Path:
    out = git(start, "rev-parse", "--show-toplevel")
    return Path(out.strip())


def resolve_base(repo: Path, requested: str | None) -> str:
    if requested:
        git(repo, "rev-parse", "--verify", requested)
        return requested
    for candidate in ("origin/main", "main", "origin/master", "master"):
        probe = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "--verify", candidate],
            check=False,
            capture_output=True,
            text=True,
        )
        if probe.returncode == 0:
            return candidate
    return "HEAD"


def _untracked(repo: Path) -> list[str]:
    out = git(repo, "ls-files", "--others", "--exclude-standard")
    paths = []
    for line in out.splitlines():
        path = line.strip()
        if not path:
            continue
        suffix = Path(path).suffix.lower()
        if suffix and suffix not in TEXT_SUFFIXES:
            continue
        paths.append(path)
    return paths


def _untracked_diff(repo: Path, paths: list[str]) -> str:
    chunks: list[str] = []
    for rel in paths:
        full = repo / rel
        if not full.is_file() or full.stat().st_size > 200_000:
            continue
        try:
            body = full.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        lines = body.splitlines()
        chunks.append(f"diff --git a/{rel} b/{rel}")
        chunks.append("new file mode 100644")
        chunks.append("--- /dev/null")
        chunks.append(f"+++ b/{rel}")
        chunks.append(f"@@ -0,0 +1,{len(lines)} @@")
        chunks.extend(f"+{line}" for line in lines)
    return "\n".join(chunks)


def parse_files(diff_text: str) -> list[FileChange]:
    files: list[FileChange] = []
    current: FileChange | None = None
    new_line = 0
    for raw in diff_text.splitlines():
        if raw.startswith("+++ "):
            path = raw[4:].strip()
            if path.startswith("b/"):
                path = path[2:]
            if path == "/dev/null":
                current = None
                continue
            current = FileChange(path=path)
            files.append(current)
            continue
        if current is None:
            continue
        if raw.startswith("@@"):
            # @@ -a,b +c,d @@
            plus = raw.split("+", 1)[-1]
            start = plus.split(",", 1)[0].split(" ", 1)[0]
            try:
                new_line = int(start)
            except ValueError:
                new_line = 0
            continue
        if raw.startswith("+") and not raw.startswith("+++"):
            current.added_lines.append((new_line, raw[1:]))
            new_line += 1
        elif raw.startswith("-") and not raw.startswith("---"):
            continue
        elif raw.startswith("\\"):
            continue
        else:
            new_line += 1
    return files


def collect_diff(
    repo: Path,
    *,
    base: str | None = None,
    since: str | None = None,
    max_chars: int = 48_000,
) -> ReviewDiff:
    base_ref = resolve_base(repo, base)
    base_sha = git(repo, "merge-base", "HEAD", base_ref).strip() if base_ref != "HEAD" else git(
        repo, "rev-parse", "HEAD"
    ).strip()
    head_sha = git(repo, "rev-parse", "HEAD").strip()
    branch = git(repo, "rev-parse", "--abbrev-ref", "HEAD").strip()

    incremental = False
    diff_from = base_sha
    if since:
        probe = subprocess.run(
            ["git", "-C", str(repo), "merge-base", "--is-ancestor", since, "HEAD"],
            check=False,
            capture_output=True,
            text=True,
        )
        if probe.returncode == 0 and since != head_sha:
            diff_from = since
            incremental = True

    tracked = git(repo, "diff", "--no-color", "--find-renames", diff_from)
    extra = _untracked_diff(repo, _untracked(repo))
    text = "\n".join(part for part in (tracked, extra) if part).strip()
    truncated = False
    if len(text) > max_chars:
        text = text[:max_chars] + "\n\n[sayagaki: diff truncated]\n"
        truncated = True
    return ReviewDiff(
        repo=repo,
        base_ref=base_ref,
        base_sha=base_sha,
        head_sha=head_sha,
        branch=branch,
        text=text,
        files=parse_files(text),
        incremental=incremental,
        truncated=truncated,
    )

"""Runtime settings for the review engine."""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass
from pathlib import Path

from dotenv import dotenv_values, load_dotenv

DEFAULT_BASE_URL = "https://openrouter.ai/api/v1"
DEFAULT_SCOUT_A = "z-ai/glm-5.3-flash"
DEFAULT_SCOUT_B = "qwen/qwen4-35b-a3b"
DEFAULT_ADJUDICATOR = "z-ai/glm-5.4"
DEFAULT_EFFORT = "low"
MODEL_OPTIONS = (
    DEFAULT_SCOUT_A,
    DEFAULT_SCOUT_B,
    DEFAULT_ADJUDICATOR,
)


@dataclass(frozen=True)
class Settings:
    api_key: str
    base_url: str
    scout_a: str
    scout_b: str
    adjudicator: str
    effort: str
    timeout_s: float
    max_diff_chars: int
    max_rounds: int
    repo: Path
    state_dir: Path | None = None
    spend_dir: Path | None = None
    spend_repository: str | None = None
    spend_channel: str = "local"
    max_reviews_per_hour: int = 24
    max_reviews_per_pr_per_hour: int = 4
    max_reviews_per_repo_per_day: int = 0
    max_review_recoveries_per_pr_per_hour: int = 2
    blocking_floor: str = "major"
    spend_pr: str = ""

    @property
    def state_path(self) -> Path:
        if self.state_dir is not None:
            return self.state_dir / "state.json"
        return self.repo / ".sayagaki" / "state.json"

    @property
    def spend_path(self) -> Path:
        if self.spend_dir is not None:
            return self.spend_dir / "spend.json"
        if self.state_dir is not None:
            parts = self.state_dir.parts
            if "__advisory__" in parts:
                root = Path(*parts[: parts.index("__advisory__")])
                return root / "spend.json"
            # Hosted reviews keep one ledger beside the per-repository state dirs.
            return self.state_dir.parent / "spend.json"
        return self.repo / ".sayagaki" / "spend.json"


_DOTENV_KEYS: set[str] = set()


def apply_project_env(repo: Path) -> None:
    """Load this project's .env without keeping a previous project's values."""
    for key in list(_DOTENV_KEYS):
        os.environ.pop(key, None)
    _DOTENV_KEYS.clear()
    path = repo / ".env"
    if not path.is_file():
        return
    raw = dotenv_values(path, interpolate=False)
    launch_kept: set[str] = set()
    blank_for_dotenv: list[str] = []
    for key, value in raw.items():
        if not key or value is None:
            continue
        current = os.environ.get(key)
        if current is not None and str(current).strip():
            launch_kept.add(key)
        elif key in os.environ and not str(current or "").strip():
            blank_for_dotenv.append(key)
    for key in blank_for_dotenv:
        if key not in launch_kept:
            os.environ.pop(key, None)
    # load_dotenv(override=False) expands references against launch values.
    load_dotenv(path, override=False)
    for key, value in raw.items():
        if not key or value is None or key in launch_kept:
            continue
        if key in os.environ:
            _DOTENV_KEYS.add(key)


def project_loaded_key(name: str) -> bool:
    return name in _DOTENV_KEYS


def _toml(repo: Path) -> dict:
    path = repo / "sayagaki.toml"
    if not path.is_file():
        return {}
    with path.open("rb") as handle:
        data = tomllib.load(handle)
    return data if isinstance(data, dict) else {}


def load_settings(repo: Path) -> Settings:
    apply_project_env(repo)
    file_cfg = _toml(repo)
    models = file_cfg.get("models") if isinstance(file_cfg.get("models"), dict) else {}
    review = file_cfg.get("review") if isinstance(file_cfg.get("review"), dict) else {}

    def pick(env_name: str, file_key: str, default: str) -> str:
        env_val = os.environ.get(env_name, "").strip()
        if env_val:
            return env_val
        file_val = str(models.get(file_key) or review.get(file_key) or "").strip()
        return file_val or default

    api_key = (
        os.environ.get("OPENROUTER_API_KEY", "").strip()
        or os.environ.get("OPENAI_API_KEY", "").strip()
    )
    timeout_raw = os.environ.get("SAYAGAKI_TIMEOUT", "").strip() or str(
        review.get("timeout_s") or "60"
    )
    max_chars_raw = (
        os.environ.get("SAYAGAKI_MAX_DIFF_CHARS", "").strip()
        or str(review.get("max_diff_chars") or "48000")
    )
    max_rounds_raw = os.environ.get("SAYAGAKI_MAX_ROUNDS", "").strip() or str(
        review.get("max_rounds") or "2"
    )
    hour_raw = os.environ.get("SAYAGAKI_MAX_REVIEWS_PER_HOUR", "").strip() or str(
        review.get("max_reviews_per_hour") or "24"
    )
    pr_hour_raw = os.environ.get("SAYAGAKI_MAX_REVIEWS_PER_PR_PER_HOUR", "").strip() or str(
        review.get("max_reviews_per_pr_per_hour") or "4"
    )
    day_raw = os.environ.get("SAYAGAKI_MAX_REVIEWS_PER_REPO_PER_DAY", "").strip() or str(
        review.get("max_reviews_per_repo_per_day") or "0"
    )
    recovery_raw = os.environ.get(
        "SAYAGAKI_MAX_REVIEW_RECOVERIES_PER_PR_PER_HOUR", ""
    ).strip() or str(review.get("max_review_recoveries_per_pr_per_hour") or "2")
    return Settings(
        api_key=api_key,
        base_url=os.environ.get("OPENAI_BASE_URL", DEFAULT_BASE_URL).strip() or DEFAULT_BASE_URL,
        scout_a=pick("SAYAGAKI_SCOUT_A", "scout_a", DEFAULT_SCOUT_A),
        scout_b=pick("SAYAGAKI_SCOUT_B", "scout_b", DEFAULT_SCOUT_B),
        adjudicator=pick("SAYAGAKI_ADJUDICATOR", "adjudicator", DEFAULT_ADJUDICATOR),
        effort=pick("SAYAGAKI_EFFORT", "effort", DEFAULT_EFFORT),
        timeout_s=float(timeout_raw),
        max_diff_chars=int(max_chars_raw),
        max_rounds=int(max_rounds_raw),
        repo=repo,
        state_dir=_state_dir(),
        max_reviews_per_hour=int(hour_raw),
        max_reviews_per_pr_per_hour=int(pr_hour_raw),
        max_reviews_per_repo_per_day=int(day_raw),
        max_review_recoveries_per_pr_per_hour=int(recovery_raw),
    )


def _state_dir() -> Path | None:
    raw = os.environ.get("SAYAGAKI_STATE_DIR", "").strip()
    if not raw:
        return None
    return Path(raw)

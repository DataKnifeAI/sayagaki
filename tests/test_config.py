from pathlib import Path

from sayagaki.config import (
    DEFAULT_ADJUDICATOR,
    DEFAULT_SCOUT_A,
    DEFAULT_SCOUT_B,
    MODEL_OPTIONS,
)

ROOT = Path(__file__).resolve().parents[1]


def test_boot_defaults_are_open_weight_roles() -> None:
    assert DEFAULT_SCOUT_A == "z-ai/glm-5.3-flash"
    assert DEFAULT_SCOUT_B == "qwen/qwen4-35b-a3b"
    assert DEFAULT_ADJUDICATOR == "z-ai/glm-5.4"
    assert MODEL_OPTIONS == (DEFAULT_SCOUT_A, DEFAULT_SCOUT_B, DEFAULT_ADJUDICATOR)


def test_sample_cr_models_match_boot_defaults() -> None:
    text = (ROOT / "config/samples/sayagaki_v1alpha1_sayagaki.yaml").read_text(
        encoding="utf-8"
    )
    assert f"scoutA: {DEFAULT_SCOUT_A}" in text
    assert f"scoutB: {DEFAULT_SCOUT_B}" in text
    assert f"adjudicator: {DEFAULT_ADJUDICATOR}" in text
    toml = (ROOT / "sayagaki.toml.example").read_text(encoding="utf-8")
    assert f'adjudicator = "{DEFAULT_ADJUDICATOR}"' in toml
    env = (ROOT / ".env.example").read_text(encoding="utf-8")
    assert f"# SAYAGAKI_ADJUDICATOR={DEFAULT_ADJUDICATOR}" in env

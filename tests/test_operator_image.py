from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_operator_image_cooks_workspace_deps_before_source_build() -> None:
    text = (ROOT / "Dockerfile.operator").read_text(encoding="utf-8")
    assert "cargo-chef" in text
    assert "COPY crates ./crates" in text
    assert "cargo chef cook --release --locked" in text
    assert "cargo build --release --locked -p sayagaki-operator" in text
    assert "CARGO_BUILD_JOBS=2" in text
    assert not any(line.startswith("# syntax=") for line in text.splitlines())

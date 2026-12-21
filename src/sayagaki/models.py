"""Finding and appraisal records."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field

BLOCKING = {"critical", "major"}
DEFAULT_FLOOR = "major"
FLOORS = ("critical", "major", "minor")
SEVERITIES = ("critical", "major", "minor", "info")
FINDING_TYPES = (
    "correctness",
    "security",
    "secret",
    "contract",
    "coverage",
    "maintainability",
    "style",
)
CATEGORY_LABELS = {
    "correctness": "Correctness",
    "security": "Security",
    "secret": "Secret",
    "contract": "Contract",
    "coverage": "Coverage",
    "maintainability": "Maintainability",
    "style": "Style",
}
_SEVERITY_RANK = {"info": 0, "minor": 1, "major": 2, "critical": 3}


def finding_blocks(severity: str, category: str, floor: str = DEFAULT_FLOOR) -> bool:
    if (category or "").strip().lower() == "style":
        return False
    sev = (severity or "").strip().lower()
    if sev == "info" or sev not in _SEVERITY_RANK:
        return False
    fl = (floor or DEFAULT_FLOOR).strip().lower()
    if fl not in FLOORS:
        fl = DEFAULT_FLOOR
    return _SEVERITY_RANK[sev] >= _SEVERITY_RANK[fl]


@dataclass
class Finding:
    path: str
    line: int
    severity: str
    category: str
    title: str
    detail: str
    evidence: str = ""
    source: str = "model"
    blocking: bool = False
    fingerprint: str = ""
    confirmed: bool = False

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class ModelCall:
    role: str
    model: str
    ok: bool
    latency_ms: int
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cost_usd: float = 0.0
    error: str = ""


@dataclass
class Appraisal:
    verdict: str
    summary: str
    findings: list[Finding] = field(default_factory=list)
    calls: list[ModelCall] = field(default_factory=list)
    round: int = 1
    incremental: bool = False
    truncated: bool = False
    base_ref: str = ""
    head_sha: str = ""
    branch: str = ""
    notes: list[str] = field(default_factory=list)
    blocking_floor: str = "major"

    def to_dict(self) -> dict:
        return {
            "verdict": self.verdict,
            "summary": self.summary,
            "round": self.round,
            "blocking_floor": self.blocking_floor,
            "incremental": self.incremental,
            "truncated": self.truncated,
            "base_ref": self.base_ref,
            "head_sha": self.head_sha,
            "branch": self.branch,
            "notes": self.notes,
            "findings": [item.to_dict() for item in self.findings],
            "calls": [asdict(item) for item in self.calls],
        }

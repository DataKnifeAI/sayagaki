"""Admin console: stored reviews, spend metrics, and a volume config overlay."""

from __future__ import annotations

import json
from collections import defaultdict
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from sayagaki.config import MODEL_OPTIONS, Settings
from sayagaki.models import FINDING_TYPES, SEVERITIES
from sayagaki.spend import load_ledger
from sayagaki.store import load_state

CONFIG_FIELDS = (
    "scout_a",
    "scout_b",
    "adjudicator",
    "effort",
    "timeout_s",
    "max_diff_chars",
    "max_rounds",
    "max_reviews_per_hour",
    "max_reviews_per_pr_per_hour",
    "max_reviews_per_repo_per_day",
    "max_review_recoveries_per_pr_per_hour",
    "blocking_floor",
)
_EFFORTS = {"low", "medium", "high"}
_FLOORS = {"critical", "major", "minor"}
_FLOAT_FIELDS = {"timeout_s"}
_INT_FIELDS = {
    "max_diff_chars",
    "max_rounds",
    "max_reviews_per_hour",
    "max_reviews_per_pr_per_hour",
    "max_reviews_per_repo_per_day",
    "max_review_recoveries_per_pr_per_hour",
}


def overlay_path(state_root: Path) -> Path:
    return state_root / "config.json"


def load_overlay(state_root: Path) -> dict[str, Any]:
    path = overlay_path(state_root)
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(data, dict):
        return {}
    parsed: dict[str, Any] = {}
    for key in CONFIG_FIELDS:
        if key not in data:
            continue
        try:
            parsed.update(parse_config_patch({key: data[key]}))
        except ValueError:
            continue
    return parsed


def save_overlay(state_root: Path, overlay: dict[str, Any]) -> None:
    path = overlay_path(state_root)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(overlay, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def apply_overlay(settings: Settings, overlay: dict[str, Any]) -> Settings:
    if not overlay:
        return settings
    kwargs: dict[str, Any] = {}
    for key in CONFIG_FIELDS:
        if key not in overlay:
            continue
        kwargs[key] = overlay[key]
    return replace(settings, **kwargs) if kwargs else settings


def runtime_settings(settings: Settings, state_root: Path) -> Settings:
    return apply_overlay(settings, load_overlay(state_root))


def public_config(settings: Settings) -> dict[str, Any]:
    body = {key: getattr(settings, key) for key in CONFIG_FIELDS}
    body["model_options"] = list(MODEL_OPTIONS)
    return body


def parse_config_patch(payload: dict[str, Any]) -> dict[str, Any]:
    if "api_key" in payload or "OPENROUTER_API_KEY" in payload:
        raise ValueError("api_key cannot be set from the console")
    unknown = [key for key in payload if key not in CONFIG_FIELDS]
    if unknown:
        raise ValueError(f"unknown config field: {unknown[0]}")
    parsed: dict[str, Any] = {}
    for key, value in payload.items():
        if key in _INT_FIELDS:
            parsed[key] = _as_int(key, value)
        elif key in _FLOAT_FIELDS:
            parsed[key] = _as_float(key, value)
        else:
            text = str(value or "").strip()
            if not text:
                raise ValueError(f"{key} is required")
            if key == "effort" and text not in _EFFORTS:
                raise ValueError("effort must be low, medium, or high")
            if key == "blocking_floor" and text not in _FLOORS:
                raise ValueError("blocking_floor must be critical, major, or minor")
            parsed[key] = text
    return parsed


def patch_overlay(state_root: Path, payload: dict[str, Any]) -> dict[str, Any]:
    parsed = parse_config_patch(payload)
    overlay = load_overlay(state_root)
    overlay.update(parsed)
    save_overlay(state_root, overlay)
    return overlay


def list_reviews(state_root: Path) -> dict[str, Any]:
    items = _review_items(state_root)
    ledger = load_ledger(state_root / "spend.json")
    history = [_enrich_review(item, ledger) for item in items]
    history.sort(key=lambda row: str(row.get("updated") or ""), reverse=True)
    live = _live_reviews(history)
    live.sort(key=lambda row: str(row.get("updated") or ""), reverse=True)
    counts = {"total": len(live), "active": 0, "complete": 0, "blocked": 0}
    for item in live:
        counts[item["status"]] = counts.get(item["status"], 0) + 1
    return {"reviews": live, "history": history, "counts": counts}


def metrics(state_root: Path, settings: Settings, *, now: datetime | None = None) -> dict[str, Any]:
    stamp = now or datetime.now(UTC)
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=UTC)
    ledger = load_ledger(state_root / "spend.json")
    records = _review_records(state_root)
    items = []
    for item, _ in records:
        repo = item["repository"]
        row = _enrich_review(item, ledger)
        row["repository"] = repo
        items.append(row)
    calls = 0
    ok_calls = 0
    latency = 0
    tokens = 0
    cost = 0.0
    covered = 0
    blocking = 0
    finding_totals = {key: 0 for key in (*SEVERITIES, *FINDING_TYPES)}
    by_repo: dict[str, dict[str, Any]] = {}
    verdicts = {"comment": 0, "request_changes": 0, "error": 0, "incomplete": 0}
    for item in items:
        if item["coverage_complete"]:
            covered += 1
        cost += float(item["cost_usd"])
        calls += int(item["calls"])
        ok_calls += int(item["ok_calls"])
        latency += int(item["latency_ms"])
        tokens += int(item["tokens"])
        blocking += int(item["blocking"])
        for key in finding_totals:
            finding_totals[key] += int(item.get(key) or 0)
        repo = by_repo.setdefault(
            item["repository"],
            {"repository": item["repository"], "reviews": 0, "cost_usd": 0.0, "calls": 0},
        )
        repo["reviews"] += 1
        repo["cost_usd"] = round(repo["cost_usd"] + float(item["cost_usd"]), 6)
        repo["calls"] += int(item["calls"])
        if not item["coverage_complete"]:
            verdicts["incomplete"] += 1
        elif item["verdict"] == "request_changes":
            verdicts["request_changes"] += 1
        elif item["verdict"] == "error":
            verdicts["error"] += 1
        else:
            verdicts["comment"] += 1
    counts = {"total": len(items), "active": 0, "complete": 0, "blocked": 0}
    for item in items:
        counts[item["status"]] = counts.get(item["status"], 0) + 1
    hour_cutoff = stamp - timedelta(hours=1)
    day_cutoff = stamp - timedelta(hours=24)
    hour_used = 0
    day_used = 0
    hourly_map: dict[str, int] = defaultdict(int)
    for entry in ledger:
        created = _parse_stamp(str(entry.get("at") or ""))
        if created is None:
            continue
        if created >= hour_cutoff:
            hour_used += 1
        if created >= day_cutoff:
            day_used += 1
            bucket = created.replace(minute=0, second=0, microsecond=0).isoformat()
            hourly_map[bucket] += 1
    hour = stamp.replace(minute=0, second=0, microsecond=0)
    hourly = [
        {
            "hour": (hour - timedelta(hours=offset)).isoformat(),
            "count": hourly_map.get((hour - timedelta(hours=offset)).isoformat(), 0),
        }
        for offset in range(23, -1, -1)
    ]
    finished = verdicts["comment"] + verdicts["request_changes"] + verdicts["error"]
    call_ok_rate = (ok_calls / calls) if calls else 0.0
    coverage_rate = (covered / len(items)) if items else 0.0
    avg_latency = (latency / calls) if calls else 0.0
    cost_per_review = (cost / len(items)) if items else 0.0
    return {
        "totals": {
            "reviews": len(items),
            "active": counts["active"],
            "complete": counts["complete"],
            "blocked": counts["blocked"],
            "admissions_hour": hour_used,
            "admissions_day": day_used,
            "cost_usd": round(cost, 6),
            "calls": calls,
            "ok_calls": ok_calls,
            "tokens": tokens,
            "blocking": blocking,
            **finding_totals,
        },
        "efficiency": {
            "call_ok_rate": call_ok_rate,
            "coverage_rate": coverage_rate,
            "avg_latency_ms": avg_latency,
            "cost_per_review": round(cost_per_review, 6),
            "avg_tokens_per_review": (tokens / len(items)) if items else 0.0,
            "blocking_per_review": (blocking / len(items)) if items else 0.0,
            "cost_per_blocking": round(cost / blocking, 6) if blocking else 0.0,
            "comment_rate": (verdicts["comment"] / finished) if finished else 0.0,
            "request_changes_rate": (
                (verdicts["request_changes"] / finished) if finished else 0.0
            ),
        },
        "spend": {
            "hour_limit": settings.max_reviews_per_hour,
            "hour_used": hour_used,
            "pr_hour_limit": settings.max_reviews_per_pr_per_hour,
            "day_limit": settings.max_reviews_per_repo_per_day,
            "day_used": day_used,
        },
        "hourly": hourly,
        "series": _metrics_series(items, stamp),
        "verdicts": verdicts,
        "by_model": _metrics_by_model(records),
        "by_repo": sorted(by_repo.values(), key=lambda row: row["repository"]),
    }


def _review_records(state_root: Path) -> list[tuple[dict[str, Any], list[dict[str, Any]]]]:
    rows: list[tuple[dict[str, Any], list[dict[str, Any]]]] = []
    if not state_root.is_dir():
        return rows
    for path, channel, repository in _state_files(state_root):
        state = load_state(path)
        reviews = state.get("reviews") or {}
        if not isinstance(reviews, dict):
            continue
        for key, record in reviews.items():
            if not isinstance(record, dict):
                continue
            calls = [item for item in (record.get("calls") or []) if isinstance(item, dict)]
            rows.append(
                (
                    _review_row(str(key), record, repository=repository, channel=channel),
                    calls,
                )
            )
    rows.sort(key=lambda pair: (pair[0]["repository"], pair[0]["key"]))
    return rows


def _review_items(state_root: Path) -> list[dict[str, Any]]:
    return [item for item, _ in _review_records(state_root)]


def _finding_counts(findings: list[dict[str, Any]]) -> dict[str, int]:
    counts = {key: 0 for key in (*SEVERITIES, *FINDING_TYPES)}
    for item in findings:
        sev = str(item.get("severity") or "").strip().lower()
        if sev in SEVERITIES:
            counts[sev] += 1
        cat = str(item.get("category") or "").strip().lower()
        if cat in FINDING_TYPES:
            counts[cat] += 1
    return counts


def _empty_bucket(start: datetime) -> dict[str, Any]:
    return {
        "start": start.isoformat(),
        "reviews": 0,
        "cost_usd": 0.0,
        "tokens": 0,
        "latency_ms": 0,
        "avg_latency_ms": 0.0,
        "comment": 0,
        "request_changes": 0,
        "error": 0,
        "blocking": 0,
        **{key: 0 for key in (*SEVERITIES, *FINDING_TYPES)},
    }


def _hour_floor(stamp: datetime) -> datetime:
    return stamp.replace(minute=0, second=0, microsecond=0)


def _day_floor(stamp: datetime) -> datetime:
    return stamp.replace(hour=0, minute=0, second=0, microsecond=0)


def _week_floor(stamp: datetime) -> datetime:
    day = _day_floor(stamp)
    return day - timedelta(days=day.weekday())


def _month_floor(stamp: datetime) -> datetime:
    return _day_floor(stamp).replace(day=1)


def _year_floor(stamp: datetime) -> datetime:
    return _month_floor(stamp).replace(month=1)


def _prev_month(stamp: datetime) -> datetime:
    if stamp.month == 1:
        return stamp.replace(year=stamp.year - 1, month=12)
    return stamp.replace(month=stamp.month - 1)


def _series_starts(stamp: datetime, kind: str) -> list[datetime]:
    if kind == "hour":
        end = _hour_floor(stamp)
        return [end - timedelta(hours=offset) for offset in range(23, -1, -1)]
    if kind == "day":
        end = _day_floor(stamp)
        return [end - timedelta(days=offset) for offset in range(29, -1, -1)]
    if kind == "week":
        end = _week_floor(stamp)
        return [end - timedelta(weeks=offset) for offset in range(11, -1, -1)]
    if kind == "month":
        cur = _month_floor(stamp)
        windows = []
        for _ in range(12):
            windows.append(cur)
            cur = _prev_month(cur)
        windows.reverse()
        return windows
    end = _year_floor(stamp)
    return [end.replace(year=end.year - offset) for offset in range(4, -1, -1)]


def _series_floor(stamp: datetime, kind: str) -> datetime:
    if kind == "hour":
        return _hour_floor(stamp)
    if kind == "day":
        return _day_floor(stamp)
    if kind == "week":
        return _week_floor(stamp)
    if kind == "month":
        return _month_floor(stamp)
    return _year_floor(stamp)


def _add_series_item(bucket: dict[str, Any], item: dict[str, Any]) -> None:
    bucket["reviews"] += 1
    bucket["cost_usd"] = round(bucket["cost_usd"] + float(item["cost_usd"]), 6)
    bucket["tokens"] += int(item["tokens"])
    bucket["latency_ms"] += int(item["latency_ms"])
    bucket["blocking"] += int(item["blocking"])
    for key in (*SEVERITIES, *FINDING_TYPES):
        bucket[key] += int(item.get(key) or 0)
    if not item["coverage_complete"]:
        return
    if item["verdict"] == "request_changes":
        bucket["request_changes"] += 1
    elif item["verdict"] == "error":
        bucket["error"] += 1
    else:
        bucket["comment"] += 1


def _metrics_series(
    items: list[dict[str, Any]], stamp: datetime
) -> dict[str, list[dict[str, Any]]]:
    series: dict[str, list[dict[str, Any]]] = {}
    for kind in ("hour", "day", "week", "month", "year"):
        starts = _series_starts(stamp, kind)
        buckets = {start.isoformat(): _empty_bucket(start) for start in starts}
        for item in items:
            created = _parse_stamp(str(item.get("updated") or ""))
            if created is None:
                continue
            key = _series_floor(created, kind).isoformat()
            if key not in buckets:
                continue
            _add_series_item(buckets[key], item)
        rows = []
        for start in starts:
            bucket = buckets[start.isoformat()]
            reviews = int(bucket["reviews"])
            bucket["avg_latency_ms"] = (bucket["latency_ms"] / reviews) if reviews else 0.0
            rows.append(bucket)
        series[kind] = rows
    return series


def _metrics_by_model(
    records: list[tuple[dict[str, Any], list[dict[str, Any]]]],
) -> list[dict[str, Any]]:
    agg: dict[tuple[str, str], dict[str, Any]] = {}
    seen: dict[tuple[str, str], set[str]] = defaultdict(set)
    for item, calls in records:
        review_id = f"{item['channel']}|{item['repository']}|{item['key']}"
        for call in calls:
            model = str(call.get("model") or "unknown")
            role = str(call.get("role") or "")
            key = (model, role)
            row = agg.setdefault(
                key,
                {
                    "model": model,
                    "role": role,
                    "calls": 0,
                    "ok": 0,
                    "latency_ms": 0,
                    "tokens": 0,
                    "cost_usd": 0.0,
                    "reviews": 0,
                    "comment": 0,
                    "request_changes": 0,
                },
            )
            row["calls"] += 1
            if call.get("ok"):
                row["ok"] += 1
            row["latency_ms"] += int(call.get("latency_ms") or 0)
            row["tokens"] += int(call.get("prompt_tokens") or 0) + int(
                call.get("completion_tokens") or 0
            )
            row["cost_usd"] = round(row["cost_usd"] + float(call.get("cost_usd") or 0), 6)
            if review_id in seen[key]:
                continue
            seen[key].add(review_id)
            row["reviews"] += 1
            if not item["coverage_complete"]:
                continue
            if item["verdict"] == "request_changes":
                row["request_changes"] += 1
            elif item["verdict"] != "error":
                row["comment"] += 1
    rows = []
    for row in agg.values():
        finished = int(row["comment"]) + int(row["request_changes"])
        row["ok_rate"] = (row["ok"] / row["calls"]) if row["calls"] else 0.0
        row["avg_latency_ms"] = (row["latency_ms"] / row["calls"]) if row["calls"] else 0.0
        row["feedback_rate"] = (row["request_changes"] / finished) if finished else 0.0
        rows.append(row)
    rows.sort(key=lambda row: (-float(row["cost_usd"]), row["model"], row["role"]))
    return rows


def _state_files(state_root: Path) -> list[tuple[Path, str, str]]:
    found: list[tuple[Path, str, str]] = []
    for child in sorted(state_root.iterdir()):
        if child.name == "__advisory__" and child.is_dir():
            for repo_dir in sorted(child.iterdir()):
                state = repo_dir / "state.json"
                if state.is_file():
                    found.append((state, "advisory", repo_dir.name))
            continue
        if child.is_dir():
            state = child / "state.json"
            if state.is_file():
                found.append((state, "github", child.name))
    return found


def _review_row(
    key: str, record: dict[str, Any], *, repository: str, channel: str
) -> dict[str, Any]:
    branch, _, base_ref = key.partition("|")
    findings = [item for item in (record.get("findings") or []) if isinstance(item, dict)]
    blocking = sum(1 for item in findings if item.get("blocking"))
    finding_counts = _finding_counts(findings)
    calls = [item for item in (record.get("calls") or []) if isinstance(item, dict)]
    cost = sum(float(item.get("cost_usd") or 0) for item in calls)
    ok_calls = sum(1 for item in calls if item.get("ok"))
    latency = sum(int(item.get("latency_ms") or 0) for item in calls)
    tokens = sum(
        int(item.get("prompt_tokens") or 0) + int(item.get("completion_tokens") or 0)
        for item in calls
    )
    complete = record.get("coverage_complete") is True
    verdict = str(record.get("verdict") or "comment")
    if not complete:
        status = "active"
    elif verdict == "request_changes":
        status = "blocked"
    else:
        status = "complete"
    pull_request = str(record.get("pull_request") or "").strip()
    repo_name = str(record.get("repository") or repository).strip() or repository
    display_repo = repo_name if "/" in repo_name else repository
    return {
        "key": key,
        "repository": display_repo,
        "channel": channel,
        "branch": branch,
        "base_ref": base_ref,
        "head_sha": str(record.get("last_head") or ""),
        "rounds": int(record.get("rounds") or 0),
        "verdict": verdict,
        "coverage_complete": complete,
        "status": status,
        "blocking": blocking,
        "findings": len(findings),
        **finding_counts,
        "open_findings": [
            {
                "title": str(item.get("title") or ""),
                "blocking": bool(item.get("blocking")),
                "path": str(item.get("path") or ""),
            }
            for item in findings
        ],
        "summary": str(record.get("summary") or ""),
        "cost_usd": round(cost, 6),
        "calls": len(calls),
        "ok_calls": ok_calls,
        "latency_ms": latency,
        "tokens": tokens,
        "pull_request": pull_request,
        "html_url": _html_url(repo_name, pull_request),
        "updated": str(record.get("updated") or ""),
    }


def _html_url(repository: str, pull_request: str) -> str:
    if not pull_request.isdigit() or "/" not in repository:
        return ""
    return f"https://github.com/{repository.strip()}/pull/{pull_request}"


def _dir_slug(repository: str) -> str:
    return repository.replace("/", "-")


def _same_repo(left: str, right: str) -> bool:
    return _dir_slug(left).lower() == _dir_slug(right).lower()


def _enrich_review(item: dict[str, Any], ledger: list[dict[str, Any]]) -> dict[str, Any]:
    row = dict(item)
    sha = str(row.get("head_sha") or "")
    slug = str(row.get("repository") or "")
    channel = str(row.get("channel") or "")
    branch = str(row.get("branch") or "")
    pull = str(row.get("pull_request") or "")
    match: dict[str, Any] | None = None
    match_rank = 0
    for entry in ledger:
        repo = str(entry.get("repository") or "")
        if not _same_repo(repo, slug):
            continue
        if str(entry.get("channel") or "github") != channel:
            continue
        head = str(entry.get("head_sha") or "")
        pr_key = str(entry.get("pr_key") or "")
        rank = 0
        if sha and head == sha:
            rank = 3
        elif pr_key.startswith("pr:") and pull and pr_key[3:] == pull:
            rank = 2
        elif pr_key.startswith("branch:") and pr_key[7:] == branch:
            rank = 1
        if rank > match_rank:
            match = entry
            match_rank = rank
    if match is None:
        return row
    repo = str(match.get("repository") or "")
    pr_key = str(match.get("pr_key") or "")
    at = str(match.get("at") or "")
    if "/" in repo:
        row["repository"] = repo
    if pr_key.startswith("pr:") and pr_key[3:].isdigit():
        row["pull_request"] = pr_key[3:]
    if at and at > str(row.get("updated") or ""):
        row["updated"] = at
    row["html_url"] = _html_url(
        str(row.get("repository") or ""), str(row.get("pull_request") or "")
    )
    return row


def _live_reviews(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    chosen: dict[tuple[str, str, str], dict[str, Any]] = {}
    rank = {"github": 0, "advisory": 1}
    for item in items:
        key = (
            _dir_slug(str(item.get("repository") or "")).lower(),
            str(item.get("branch") or ""),
            str(item.get("base_ref") or ""),
        )
        current = chosen.get(key)
        if current is None:
            chosen[key] = item
            continue
        item_rank = rank.get(str(item.get("channel") or ""), 2)
        current_rank = rank.get(str(current.get("channel") or ""), 2)
        if item_rank < current_rank:
            chosen[key] = item
            continue
        if item_rank == current_rank and str(item.get("updated") or "") > str(
            current.get("updated") or ""
        ):
            chosen[key] = item
    by_pr: dict[tuple[str, str], dict[str, Any]] = {}
    leftover: list[dict[str, Any]] = []
    for item in chosen.values():
        pull = str(item.get("pull_request") or "")
        if not pull:
            leftover.append(item)
            continue
        key = (_dir_slug(str(item.get("repository") or "")).lower(), pull)
        current = by_pr.get(key)
        if current is None:
            by_pr[key] = item
            continue
        item_rank = rank.get(str(item.get("channel") or ""), 2)
        current_rank = rank.get(str(current.get("channel") or ""), 2)
        if item_rank < current_rank or (
            item_rank == current_rank
            and str(item.get("updated") or "") > str(current.get("updated") or "")
        ):
            leftover.append(current)
            by_pr[key] = item
        else:
            leftover.append(item)
    used_branches = {
        (
            _dir_slug(str(item.get("repository") or "")).lower(),
            str(item.get("branch") or ""),
            str(item.get("base_ref") or ""),
        )
        for item in by_pr.values()
    }
    live = list(by_pr.values())
    for item in leftover:
        key = (
            _dir_slug(str(item.get("repository") or "")).lower(),
            str(item.get("branch") or ""),
            str(item.get("base_ref") or ""),
        )
        if key not in used_branches:
            live.append(item)
    return [
        item
        for item in live
        if str(item.get("updated") or "") or item.get("status") == "active"
    ]


def _as_int(name: str, value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        try:
            if isinstance(value, float) and value.is_integer():
                value = int(value)
            elif isinstance(value, str) and value.strip().lstrip("-").isdigit():
                value = int(value.strip())
            else:
                raise TypeError
        except (TypeError, ValueError):
            raise ValueError(f"{name} must be an integer") from None
    if (
        name not in {"max_reviews_per_repo_per_day", "max_review_recoveries_per_pr_per_hour"}
        and value <= 0
    ):
        raise ValueError(f"{name} must be greater than 0")
    if value < 0:
        raise ValueError(f"{name} must be greater than or equal to 0")
    return value


def _as_float(name: str, value: Any) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{name} must be a number") from None
    if number <= 0:
        raise ValueError(f"{name} must be greater than 0")
    return number


def _parse_stamp(stamp: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(stamp)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)

import json
import threading
from datetime import UTC, datetime
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path

from sayagaki.config import Settings
from sayagaki.console import metrics
from sayagaki.server import AuthConfig, _handler
from sayagaki.spend import record_review
from sayagaki.store import save_state
from sso_jwt import JWT_HMAC


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        api_key="",
        base_url="http://example.invalid/v1",
        scout_a="scout-a",
        scout_b="scout-b",
        adjudicator="judge",
        effort="low",
        timeout_s=5,
        max_diff_chars=4000,
        max_rounds=2,
        repo=tmp_path,
        state_dir=tmp_path,
        max_reviews_per_hour=24,
        max_reviews_per_pr_per_hour=4,
        max_reviews_per_repo_per_day=0,
    )


def _auth(tmp_path: Path) -> AuthConfig:
    return AuthConfig(
        "root-token", "admin", "admin-secret", tmp_path, True, "sayagaki-admin", JWT_HMAC
    )


def _start(tmp_path: Path) -> tuple[ThreadingHTTPServer, HTTPConnection]:
    handler = _handler(_settings(tmp_path), tmp_path, _auth(tmp_path))
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address
    return server, HTTPConnection(host, port, timeout=5)


def _read(
    conn: HTTPConnection,
    method: str,
    path: str,
    *,
    headers: dict | None = None,
    body: dict | None = None,
) -> tuple[int, str, str]:
    payload = json.dumps(body).encode("utf-8") if body is not None else None
    hdrs = dict(headers or {})
    if body is not None:
        hdrs["Content-Type"] = "application/json"
    conn.request(method, path, body=payload, headers=hdrs)
    response = conn.getresponse()
    raw = response.read().decode("utf-8")
    return response.status, response.getheader("Content-Type") or "", raw


def _admin(conn: HTTPConnection, method: str, path: str, body: dict | None = None):
    return _read(conn, method, path, headers={"Authorization": "Bearer root-token"}, body=body)


def test_reviews_require_admin(tmp_path: Path) -> None:
    server, conn = _start(tmp_path)
    try:
        status, _, raw = _read(conn, "GET", "/v1/reviews")
        assert status == 401
        assert "unauthorized" in raw
        status, _, raw = _read(
            conn, "GET", "/v1/reviews", headers={"Authorization": "Bearer not-a-token"}
        )
        assert status == 401
    finally:
        conn.close()
        server.shutdown()
        server.server_close()


def test_reviews_list_active_and_complete(tmp_path: Path) -> None:
    save_state(
        tmp_path / "DataKnifeAI-sayagaki" / "state.json",
        {
            "reviews": {
                "topic|origin/main": {
                    "rounds": 1,
                    "last_head": "abc123",
                    "verdict": "request_changes",
                    "summary": "secret in app.py",
                    "coverage_complete": True,
                    "updated": "2026-12-16T01:00:00+00:00",
                    "findings": [
                        {"fingerprint": "fp1", "blocking": True, "title": "secret"},
                        {"fingerprint": "fp2", "blocking": False, "title": "style"},
                    ],
                    "calls": [
                        {
                            "role": "scout_a",
                            "ok": True,
                            "latency_ms": 10,
                            "cost_usd": 0.01,
                            "prompt_tokens": 100,
                            "completion_tokens": 20,
                        }
                    ],
                }
            }
        },
    )
    save_state(
        tmp_path / "__advisory__" / "local" / "state.json",
        {
            "reviews": {
                "work|main": {
                    "rounds": 2,
                    "last_head": "def456",
                    "verdict": "comment",
                    "summary": "in progress",
                    "coverage_complete": False,
                    "findings": [],
                    "calls": [],
                }
            }
        },
    )
    server, conn = _start(tmp_path)
    try:
        status, content_type, raw = _admin(conn, "GET", "/v1/reviews")
        assert status == 200
        assert "json" in content_type
        payload = json.loads(raw)
        assert payload["counts"]["total"] == 2
        assert payload["counts"]["active"] == 1
        assert payload["counts"]["complete"] == 0
        assert payload["counts"]["blocked"] == 1
        by_status = {item["status"]: item for item in payload["reviews"]}
        blocked = by_status["blocked"]
        assert blocked["repository"] == "DataKnifeAI-sayagaki"
        assert blocked["channel"] == "github"
        assert blocked["branch"] == "topic"
        assert blocked["blocking"] == 1
        assert blocked["cost_usd"] == 0.01
        assert blocked["pull_request"] == ""
        assert blocked["html_url"] == ""
        active = by_status["active"]
        assert active["channel"] == "advisory"
        assert active["coverage_complete"] is False
    finally:
        conn.close()
        server.shutdown()
        server.server_close()


def test_reviews_list_links_github_pull_request(tmp_path: Path) -> None:
    save_state(
        tmp_path / "DataKnifeAI-sayagaki" / "state.json",
        {
            "reviews": {
                "topic|origin/main": {
                    "rounds": 1,
                    "last_head": "abc123",
                    "verdict": "comment",
                    "summary": "ok",
                    "coverage_complete": True,
                    "pull_request": "25",
                    "repository": "DataKnifeAI/sayagaki",
                    "updated": "2026-12-16T04:00:00+00:00",
                    "findings": [
                        {
                            "fingerprint": "fp1",
                            "blocking": False,
                            "title": "note",
                            "path": "a.py",
                        }
                    ],
                    "calls": [],
                }
            }
        },
    )
    server, conn = _start(tmp_path)
    try:
        status, _, raw = _admin(conn, "GET", "/v1/reviews")
        assert status == 200
        item = json.loads(raw)["reviews"][0]
        assert item["pull_request"] == "25"
        assert item["html_url"] == "https://github.com/DataKnifeAI/sayagaki/pull/25"
        assert item["updated"] == "2026-12-16T04:00:00+00:00"
        assert item["open_findings"][0]["title"] == "note"
    finally:
        conn.close()
        server.shutdown()
        server.server_close()


def test_reviews_list_is_latest_github_row_per_branch(tmp_path: Path) -> None:
    save_state(
        tmp_path / "DataKnifeAI-freya-web" / "state.json",
        {
            "reviews": {
                "fix/topic|origin/main": {
                    "rounds": 1,
                    "last_head": "abc123",
                    "verdict": "request_changes",
                    "summary": "pin",
                    "coverage_complete": True,
                    "updated": "2026-12-16T04:00:00+00:00",
                    "findings": [{"fingerprint": "fp1", "blocking": True, "title": "pin"}],
                    "calls": [],
                }
            }
        },
    )
    save_state(
        tmp_path / "__advisory__" / "DataKnifeAI-freya-web" / "state.json",
        {
            "reviews": {
                "fix/topic|origin/main": {
                    "rounds": 2,
                    "last_head": "def456",
                    "verdict": "comment",
                    "summary": "laptop",
                    "coverage_complete": True,
                    "findings": [],
                    "calls": [],
                }
            }
        },
    )
    server, conn = _start(tmp_path)
    try:
        status, _, raw = _admin(conn, "GET", "/v1/reviews")
        assert status == 200
        payload = json.loads(raw)
        assert payload["counts"]["total"] == 1
        assert payload["counts"]["blocked"] == 1
        assert payload["counts"]["complete"] == 0
        assert len(payload["reviews"]) == 1
        item = payload["reviews"][0]
        assert item["channel"] == "github"
        assert item["status"] == "blocked"
        assert item["branch"] == "fix/topic"
        assert len(payload["history"]) == 2
    finally:
        conn.close()
        server.shutdown()
        server.server_close()


def test_reviews_list_joins_spend_identity(tmp_path: Path) -> None:
    save_state(
        tmp_path / "DataKnifeAI-sayagaki" / "state.json",
        {
            "reviews": {
                "fix/admin-review-notes|origin/main": {
                    "rounds": 1,
                    "last_head": "abc123",
                    "verdict": "comment",
                    "summary": "ok",
                    "coverage_complete": True,
                    "findings": [],
                    "calls": [],
                }
            }
        },
    )
    stamp = datetime(2026, 12, 16, 4, 7, 30, tzinfo=UTC)
    record_review(
        tmp_path / "spend.json",
        repository="DataKnifeAI/sayagaki",
        head_sha="abc123",
        channel="github",
        pr_key="pr:25",
        now=stamp,
    )
    server, conn = _start(tmp_path)
    try:
        status, _, raw = _admin(conn, "GET", "/v1/reviews")
        assert status == 200
        item = json.loads(raw)["reviews"][0]
        assert item["pull_request"] == "25"
        assert item["html_url"] == "https://github.com/DataKnifeAI/sayagaki/pull/25"
        assert item["repository"] == "DataKnifeAI/sayagaki"
        assert item["updated"].startswith("2026-12-16T04:07:30")
    finally:
        conn.close()
        server.shutdown()
        server.server_close()


def test_reviews_list_prefers_spend_sha_over_later_branch(tmp_path: Path) -> None:
    save_state(
        tmp_path / "DataKnifeAI-sayagaki" / "state.json",
        {
            "reviews": {
                "fix/admin-review-notes|origin/main": {
                    "rounds": 1,
                    "last_head": "abc123",
                    "verdict": "comment",
                    "summary": "ok",
                    "coverage_complete": True,
                    "findings": [],
                    "calls": [],
                }
            }
        },
    )
    record_review(
        tmp_path / "spend.json",
        repository="DataKnifeAI/sayagaki",
        head_sha="abc123",
        channel="github",
        pr_key="pr:25",
        now=datetime(2026, 12, 16, 4, 0, tzinfo=UTC),
    )
    record_review(
        tmp_path / "spend.json",
        repository="DataKnifeAI/sayagaki",
        head_sha="other",
        channel="github",
        pr_key="branch:fix/admin-review-notes",
        now=datetime(2026, 12, 16, 5, 0, tzinfo=UTC),
    )
    server, conn = _start(tmp_path)
    try:
        status, _, raw = _admin(conn, "GET", "/v1/reviews")
        assert status == 200
        item = json.loads(raw)["reviews"][0]
        assert item["pull_request"] == "25"
        assert item["html_url"] == "https://github.com/DataKnifeAI/sayagaki/pull/25"
    finally:
        conn.close()
        server.shutdown()
        server.server_close()


def test_reviews_list_keeps_stale_complete_in_history_only(tmp_path: Path) -> None:
    save_state(
        tmp_path / "DataKnifeAI-sayagaki" / "state.json",
        {
            "reviews": {
                "old/merged|origin/main": {
                    "rounds": 1,
                    "last_head": "aaa",
                    "verdict": "request_changes",
                    "summary": "stale",
                    "coverage_complete": True,
                    "findings": [],
                    "calls": [],
                },
                "wip|origin/main": {
                    "rounds": 1,
                    "last_head": "bbb",
                    "verdict": "comment",
                    "summary": "running",
                    "coverage_complete": False,
                    "findings": [],
                    "calls": [],
                },
            }
        },
    )
    server, conn = _start(tmp_path)
    try:
        status, _, raw = _admin(conn, "GET", "/v1/reviews")
        assert status == 200
        payload = json.loads(raw)
        assert payload["counts"]["total"] == 1
        assert payload["counts"]["active"] == 1
        assert payload["counts"]["blocked"] == 0
        assert payload["reviews"][0]["branch"] == "wip"
        assert len(payload["history"]) == 2
    finally:
        conn.close()
        server.shutdown()
        server.server_close()


def test_metrics_sum_spend_and_receipt_cost(tmp_path: Path) -> None:
    save_state(
        tmp_path / "DataKnifeAI-sayagaki" / "state.json",
        {
            "reviews": {
                "topic|origin/main": {
                    "rounds": 1,
                    "last_head": "abc123",
                    "verdict": "comment",
                    "coverage_complete": True,
                    "findings": [],
                    "calls": [
                        {
                            "ok": True,
                            "latency_ms": 20,
                            "cost_usd": 0.02,
                            "prompt_tokens": 50,
                            "completion_tokens": 10,
                        },
                        {
                            "ok": False,
                            "latency_ms": 5,
                            "cost_usd": 0.0,
                            "prompt_tokens": 0,
                            "completion_tokens": 0,
                        },
                    ],
                }
            }
        },
    )
    record_review(
        tmp_path / "spend.json",
        repository="DataKnifeAI/sayagaki",
        head_sha="abc123",
        channel="github",
        pr_key="pr:5",
    )
    server, conn = _start(tmp_path)
    try:
        status, _, raw = _admin(conn, "GET", "/v1/metrics")
        assert status == 200
        payload = json.loads(raw)
        assert payload["totals"]["reviews"] == 1
        assert payload["totals"]["cost_usd"] == 0.02
        assert payload["totals"]["calls"] == 2
        assert payload["totals"]["ok_calls"] == 1
        assert payload["efficiency"]["call_ok_rate"] == 0.5
        assert payload["efficiency"]["coverage_rate"] == 1.0
        assert payload["spend"]["hour_used"] >= 1
        assert payload["spend"]["hour_limit"] == 24
        assert payload["hourly"]
        assert payload["by_repo"][0]["repository"] == "DataKnifeAI-sayagaki"
    finally:
        conn.close()
        server.shutdown()
        server.server_close()


def test_config_patch_updates_runtime_models(tmp_path: Path) -> None:
    server, conn = _start(tmp_path)
    try:
        status, _, raw = _admin(conn, "GET", "/v1/config")
        assert status == 200
        current = json.loads(raw)
        assert current["scout_a"] == "scout-a"
        assert current["max_reviews_per_hour"] == 24
        assert "api_key" not in current
        status, _, raw = _admin(
            conn,
            "PATCH",
            "/v1/config",
            {
                "scout_a": "z-ai/glm-5.3-flash",
                "max_reviews_per_hour": 12,
                "effort": "medium",
            },
        )
        assert status == 200
        updated = json.loads(raw)
        assert updated["scout_a"] == "z-ai/glm-5.3-flash"
        assert updated["max_reviews_per_hour"] == 12
        status, _, raw = _read(conn, "GET", "/v1/status")
        assert json.loads(raw)["models"]["scout_a"] == "z-ai/glm-5.3-flash"
        status, _, raw = _admin(conn, "GET", "/v1/config")
        assert json.loads(raw)["effort"] == "medium"
        status, _, raw = _admin(conn, "GET", "/v1/config")
        assert json.loads(raw)["blocking_floor"] == "major"
        status, _, raw = _admin(conn, "PATCH", "/v1/config", {"blocking_floor": "critical"})
        assert status == 200
        assert json.loads(raw)["blocking_floor"] == "critical"
        status, _, raw = _admin(conn, "PATCH", "/v1/config", {"blocking_floor": "style"})
        assert status == 400
        status, _, raw = _admin(conn, "PATCH", "/v1/config", {"api_key": "sk-secret"})
        assert status == 400
    finally:
        conn.close()
        server.shutdown()
        server.server_close()


def test_invalid_overlay_does_not_poison_runtime(tmp_path: Path) -> None:
    (tmp_path / "config.json").write_text(
        json.dumps({"scout_a": "z-ai/glm-5.3-flash", "max_rounds": "x", "timeout_s": None}),
        encoding="utf-8",
    )
    server, conn = _start(tmp_path)
    try:
        status, _, raw = _admin(conn, "GET", "/v1/config")
        assert status == 200
        payload = json.loads(raw)
        assert payload["scout_a"] == "z-ai/glm-5.3-flash"
        assert payload["max_rounds"] == 2
        assert payload["timeout_s"] == 5
        status, _, raw = _read(conn, "GET", "/v1/status")
        assert status == 200
        assert json.loads(raw)["models"]["scout_a"] == "z-ai/glm-5.3-flash"
    finally:
        conn.close()
        server.shutdown()
        server.server_close()


def test_admin_html_has_dashboard_metrics_and_config_tabs(tmp_path: Path) -> None:
    server, conn = _start(tmp_path)
    try:
        status, _, body = _read(conn, "GET", "/admin")
        assert status == 200
        assert 'data-tab="dashboard"' in body
        assert 'data-tab="metrics"' in body
        assert 'data-tab="config"' in body
        assert "/v1/reviews" in body
        assert "/v1/metrics" in body
        assert "/v1/config" in body
        assert 'id="review-rows"' in body
        assert 'id="metrics-charts"' in body
        assert 'id="config-form"' in body
        assert 'id="kanban"' in body
        assert 'data-column="active"' in body
        assert 'data-tab="history"' in body
        assert 'id="history-rows"' in body
        assert 'id="history-page"' in body
        assert "chart-legend" in body
        assert "chart-axis" in body
        assert "setInterval" in body
        unknown_as_complete = (
            'item.status === "active" || item.status === "blocked" '
            '? item.status : "complete"'
        )
        known_or_active = (
            'item.status === "blocked" || item.status === "complete" '
            '? item.status : "active"'
        )
        assert unknown_as_complete not in body
        assert known_or_active in body
        assert body.count("clearInterval") >= 2
        assert 'raw + "Z"' in body
        assert "payload.counts" not in body
        assert 'id="kanban-limit"' in body
        assert 'value="10"' in body
        assert 'value="25"' in body
        assert 'value="50"' in body
        assert 'value="100"' in body
        assert "payload.history" in body
        assert "payload.reviews" in body
        assert "paintKanban(liveItems)" in body
        assert 'id="review-detail"' in body
        assert 'id="review-pr"' in body
        assert "html_url" in body
        assert "open_findings" in body
        assert 'name="scout_a"' in body and "<select name=\"scout_a\"" in body
        assert "<select name=\"scout_b\"" in body
        assert "<select name=\"adjudicator\"" in body
        assert "model_options" in body
        assert 'name="ttl_days"' in body
        assert 'max="365"' in body
        assert 'value="90"' in body
        assert "chart-plot" in body
        assert "rotate(-40" in body
    finally:
        conn.close()
        server.shutdown()
        server.server_close()


def test_metrics_hourly_fills_24h_time_scale(tmp_path: Path) -> None:
    record_review(
        tmp_path / "spend.json",
        repository="DataKnifeAI/sayagaki",
        head_sha="abc123",
        channel="github",
        pr_key="pr:5",
    )
    stamp = datetime.now(UTC)
    payload = metrics(tmp_path, _settings(tmp_path), now=stamp)
    hours = payload["hourly"]
    assert len(hours) == 24
    parsed = [datetime.fromisoformat(row["hour"]) for row in hours]
    hour = stamp.replace(minute=0, second=0, microsecond=0)
    assert parsed[-1] == hour
    assert [(parsed[i] - parsed[i - 1]).total_seconds() for i in range(1, 24)] == [3600] * 23
    assert parsed[-1].tzinfo is not None
    assert hours[-1]["count"] >= 1


def test_metrics_series_buckets_reviews_by_updated(tmp_path: Path) -> None:
    stamp = datetime(2026, 12, 16, 15, 30, tzinfo=UTC)
    save_state(
        tmp_path / "DataKnifeAI-sayagaki" / "state.json",
        {
            "reviews": {
                "today|origin/main": {
                    "rounds": 1,
                    "last_head": "aaa",
                    "verdict": "comment",
                    "coverage_complete": True,
                    "updated": "2026-12-16T14:10:00+00:00",
                    "findings": [{"blocking": False}],
                    "calls": [
                        {
                            "role": "scout_a",
                            "model": "z-ai/glm-5.3-flash",
                            "ok": True,
                            "latency_ms": 1000,
                            "cost_usd": 0.01,
                            "prompt_tokens": 40,
                            "completion_tokens": 10,
                        }
                    ],
                },
                "last-week|origin/main": {
                    "rounds": 1,
                    "last_head": "bbb",
                    "verdict": "request_changes",
                    "coverage_complete": True,
                    "updated": "2026-12-09T10:00:00+00:00",
                    "findings": [{"blocking": True}, {"blocking": True}],
                    "calls": [
                        {
                            "role": "adjudicator",
                            "model": "z-ai/glm-5.3",
                            "ok": True,
                            "latency_ms": 2000,
                            "cost_usd": 0.04,
                            "prompt_tokens": 80,
                            "completion_tokens": 20,
                        }
                    ],
                },
                "unstamped|origin/main": {
                    "rounds": 1,
                    "last_head": "ccc",
                    "verdict": "comment",
                    "coverage_complete": False,
                    "findings": [],
                    "calls": [],
                },
            }
        },
    )
    payload = metrics(tmp_path, _settings(tmp_path), now=stamp)
    hours = payload["series"]["hour"]
    days = payload["series"]["day"]
    weeks = payload["series"]["week"]
    months = payload["series"]["month"]
    years = payload["series"]["year"]
    assert len(hours) == 24
    assert hours[-1]["start"].startswith("2026-12-16T15:00:00")
    hour_14 = next(row for row in hours if row["start"].startswith("2026-12-16T14:00:00"))
    assert hour_14["reviews"] == 1
    assert hour_14["comment"] == 1
    assert hour_14["cost_usd"] == 0.01
    assert hour_14["tokens"] == 50
    assert hour_14["avg_latency_ms"] == 1000
    day_today = next(row for row in days if row["start"].startswith("2026-12-16"))
    day_week = next(row for row in days if row["start"].startswith("2026-12-09"))
    assert day_today["reviews"] == 1
    assert day_week["reviews"] == 1
    assert day_week["request_changes"] == 1
    assert day_week["blocking"] == 2
    assert len(days) == 30
    assert len(weeks) == 12
    assert weeks[-1]["start"].startswith("2026-12-14")
    this_week = next(row for row in weeks if row["start"].startswith("2026-12-14"))
    last_week = next(row for row in weeks if row["start"].startswith("2026-12-07"))
    assert this_week["reviews"] == 1
    assert last_week["reviews"] == 1
    assert len(months) == 12
    assert months[-1]["start"].startswith("2026-12-01")
    assert months[-1]["reviews"] == 2
    assert len(years) == 5
    assert years[-1]["start"].startswith("2026-01-01")
    assert years[-1]["reviews"] == 2
    assert payload["totals"]["reviews"] == 3
    assert sum(row["reviews"] for row in days) == 2


def test_metrics_series_counts_offset_updated_in_utc_buckets(tmp_path: Path) -> None:
    stamp = datetime(2026, 12, 16, 15, 30, tzinfo=UTC)
    save_state(
        tmp_path / "DataKnifeAI-sayagaki" / "state.json",
        {
            "reviews": {
                "offset|origin/main": {
                    "rounds": 1,
                    "last_head": "aaa",
                    "verdict": "comment",
                    "coverage_complete": True,
                    "updated": "2026-12-16T06:10:00-08:00",
                    "findings": [],
                    "calls": [],
                }
            }
        },
    )
    payload = metrics(tmp_path, _settings(tmp_path), now=stamp)
    hour_14 = next(
        row
        for row in payload["series"]["hour"]
        if row["start"].startswith("2026-12-16T14:00:00")
    )
    assert hour_14["reviews"] == 1
    day_today = next(
        row for row in payload["series"]["day"] if row["start"].startswith("2026-12-16")
    )
    assert day_today["reviews"] == 1


def test_metrics_by_model_and_verdict_rates(tmp_path: Path) -> None:
    save_state(
        tmp_path / "DataKnifeAI-sayagaki" / "state.json",
        {
            "reviews": {
                "ok|origin/main": {
                    "rounds": 1,
                    "verdict": "comment",
                    "coverage_complete": True,
                    "updated": "2026-12-16T01:00:00+00:00",
                    "findings": [],
                    "calls": [
                        {
                            "role": "scout_a",
                            "model": "z-ai/glm-5.3-flash",
                            "ok": True,
                            "latency_ms": 800,
                            "cost_usd": 0.002,
                            "prompt_tokens": 10,
                            "completion_tokens": 5,
                        },
                        {
                            "role": "adjudicator",
                            "model": "z-ai/glm-5.3",
                            "ok": True,
                            "latency_ms": 400,
                            "cost_usd": 0.001,
                            "prompt_tokens": 8,
                            "completion_tokens": 2,
                        },
                    ],
                },
                "block|origin/main": {
                    "rounds": 1,
                    "verdict": "request_changes",
                    "coverage_complete": True,
                    "updated": "2026-12-16T02:00:00+00:00",
                    "findings": [{"blocking": True}],
                    "calls": [
                        {
                            "role": "scout_a",
                            "model": "z-ai/glm-5.3-flash",
                            "ok": False,
                            "latency_ms": 50,
                            "cost_usd": 0.0,
                            "prompt_tokens": 0,
                            "completion_tokens": 0,
                        },
                        {
                            "role": "adjudicator",
                            "model": "z-ai/glm-5.3",
                            "ok": True,
                            "latency_ms": 900,
                            "cost_usd": 0.003,
                            "prompt_tokens": 20,
                            "completion_tokens": 10,
                        },
                    ],
                },
            }
        },
    )
    payload = metrics(tmp_path, _settings(tmp_path), now=datetime(2026, 12, 16, 3, tzinfo=UTC))
    assert payload["verdicts"] == {
        "comment": 1,
        "request_changes": 1,
        "error": 0,
        "incomplete": 0,
    }
    assert payload["efficiency"]["comment_rate"] == 0.5
    assert payload["efficiency"]["request_changes_rate"] == 0.5
    assert payload["efficiency"]["blocking_per_review"] == 0.5
    assert payload["efficiency"]["avg_tokens_per_review"] == 27.5
    assert payload["efficiency"]["cost_per_blocking"] == 0.006
    models = {(row["model"], row["role"]): row for row in payload["by_model"]}
    flash = models[("z-ai/glm-5.3-flash", "scout_a")]
    judge = models[("z-ai/glm-5.3", "adjudicator")]
    assert flash["calls"] == 2
    assert flash["ok"] == 1
    assert flash["ok_rate"] == 0.5
    assert flash["reviews"] == 2
    assert flash["comment"] == 1
    assert flash["request_changes"] == 1
    assert judge["avg_latency_ms"] == 650
    assert judge["cost_usd"] == 0.004
    assert judge["feedback_rate"] == 0.5


def test_admin_html_has_efficiency_charts_and_time_scale(tmp_path: Path) -> None:
    server, conn = _start(tmp_path)
    try:
        status, _, body = _read(conn, "GET", "/admin")
        assert status == 200
        assert 'id="metrics-range"' in body
        assert 'value="hour"' in body
        assert 'value="day"' in body
        assert 'value="week"' in body
        assert 'value="month"' in body
        assert 'value="year"' in body
        assert 'id="chart-time-reviews"' in body
        assert 'id="chart-time-cost"' in body
        assert 'id="chart-time-tokens"' in body
        assert 'id="chart-time-latency"' in body
        assert 'id="chart-verdict"' in body
        assert 'id="chart-model"' in body
        assert 'id="model-rows"' in body
        assert 'id="metrics-hover"' in body
        assert 'id="metrics-hover-rows"' in body
        assert "position: fixed" in body
        assert "metricsPayload.series" in body
        assert "payload.by_model" in body
        assert "comment_rate" in body
        assert "request_changes_rate" in body
        assert "feedback_rate" in body
        assert "addEventListener(\"mouseenter\"" in body
        assert "addEventListener(\"mousemove\"" in body
        assert "addEventListener(\"mouseleave\"" in body
        assert "clientX" in body
        assert "bindChartHover" in body
        assert "bindChartClicks" not in body
        assert "metrics-focus" not in body
        assert "metrics-hover-head" not in body
        assert "function chartMax" in body
        assert "function spendMax" in body
        assert "function moneyTick" in body
        assert "raw * 1.08" in body
        assert "Math.max(1, ...rows.map" not in body
        assert 'id="chart-findings"' in body
        assert 'id="find-group"' in body
        assert 'id="find-y"' in body
        assert 'value="rate"' in body
        assert "function lineChart" in body
        assert "function stackedChart" in body
        assert "bh >= 16" in body
        assert 'name="blocking_floor"' in body
        assert "m-critical" in body
        assert "m-major" in body
    finally:
        conn.close()
        server.shutdown()
        server.server_close()


def test_metrics_series_counts_findings_by_severity_and_type(tmp_path: Path) -> None:
    stamp = datetime(2026, 12, 20, 18, 0, tzinfo=UTC)
    save_state(
        tmp_path / "DataKnifeAI-sayagaki" / "state.json",
        {
            "reviews": {
                "today|origin/main": {
                    "rounds": 1,
                    "last_head": "aaa",
                    "verdict": "request_changes",
                    "coverage_complete": True,
                    "updated": "2026-12-20T17:00:00+00:00",
                    "findings": [
                        {
                            "blocking": True,
                            "severity": "major",
                            "category": "correctness",
                        },
                        {
                            "blocking": False,
                            "severity": "minor",
                            "category": "style",
                        },
                        {
                            "blocking": False,
                            "severity": "info",
                            "category": "style",
                        },
                    ],
                    "calls": [],
                }
            }
        },
    )
    payload = metrics(tmp_path, _settings(tmp_path), now=stamp)
    day = next(row for row in payload["series"]["day"] if row["start"].startswith("2026-12-20"))
    assert day["reviews"] == 1
    assert day["major"] == 1
    assert day["minor"] == 1
    assert day["info"] == 1
    assert day["critical"] == 0
    assert day["correctness"] == 1
    assert day["style"] == 2
    assert payload["totals"]["major"] == 1
    assert payload["totals"]["minor"] == 1
    assert payload["totals"]["info"] == 1
    assert payload["totals"]["critical"] == 0

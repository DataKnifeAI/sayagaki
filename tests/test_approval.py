from sayagaki.approval import (
    finding_comment_body,
    finding_key,
    publish_github_review,
    review_body,
    review_cost_line,
    review_event,
)


def test_clean_appraisal_approves() -> None:
    payload = {"verdict": "comment", "summary": "No defects found.", "findings": []}
    assert review_event(payload) == "APPROVE"
    body = review_body(payload)
    assert "## Review Report" in body
    assert "**Verdict:** comment" in body
    assert "Approved. No blocking findings." not in body


def test_notes_do_not_block_approval() -> None:
    payload = {
        "verdict": "comment",
        "summary": "1 note.",
        "findings": [
            {
                "severity": "minor",
                "path": "app.py",
                "line": 4,
                "title": "Name is vague",
                "blocking": False,
            }
        ],
    }
    assert review_event(payload) == "APPROVE"


def test_blocking_finding_requests_changes() -> None:
    payload = {
        "verdict": "request_changes",
        "summary": "1 blocking finding.",
        "findings": [
            {
                "severity": "major",
                "path": "app.py",
                "line": 8,
                "title": "Total ignores tax",
                "blocking": True,
            }
        ],
    }
    assert review_event(payload) == "REQUEST_CHANGES"
    body = review_body(payload)
    assert "**Verdict:** request_changes" in body
    assert "Changes requested for blocking findings." not in body
    assert "<!-- sayagaki-review -->" in body
    priced = dict(payload)
    priced["round"] = 2
    priced["incremental"] = False
    priced["head_sha"] = "2797b1f9c88a"
    priced["calls"] = [
        {
            "role": "scout_a",
            "model": "z-ai/glm-5.3-flash",
            "ok": True,
            "latency_ms": 1800,
            "prompt_tokens": 10,
            "completion_tokens": 4,
            "cost_usd": 0.0123,
        }
    ]
    body = review_body(priced)
    assert review_cost_line(priced) == "Review cost: $0.0123 (10+4 tokens, 1 model calls)."
    assert "### Review stats" in body
    assert "- Cost: $0.0123" in body
    assert "- Tokens: 10+4" in body
    assert "- Latency: 1800 ms" in body
    assert "- Round: 2" in body
    assert "scout_a `z-ai/glm-5.3-flash` ok" in body


def test_skipped_payload_does_not_approve() -> None:
    payload = {
        "verdict": "skipped",
        "summary": "4 model reviews for DataKnifeAI/sayagaki pr:5 in the last hour, cap 4",
        "findings": [],
    }
    assert review_event(payload) is None
    label, posted, kind = publish_github_review(payload)
    assert label == "comment"
    assert kind == "comment"
    assert "cap 4" in posted["body"]


def test_error_payload_does_not_approve() -> None:
    assert review_event({"error": "model key is not configured"}) is None
    assert review_event({"verdict": "error", "findings": []}) is None
    assert (
        review_event(
            {
                "verdict": "error",
                "findings": [{"blocking": True, "title": "lost write"}],
            }
        )
        is None
    )


def test_publish_binds_commit_id() -> None:
    payload = {
        "verdict": "comment",
        "summary": "clean",
        "head_sha": "deadbeef0000",
        "findings": [],
    }
    label, posted, kind = publish_github_review(payload)
    assert label == "APPROVE"
    assert kind == "review"
    assert posted["commit_id"] == "deadbeef0000"


def test_publish_error_verdict_is_comment_only() -> None:
    payload = {
        "verdict": "error",
        "summary": "Concurrent review changed state; this appraisal was not stored.",
        "findings": [
            {
                "severity": "major",
                "path": "store.py",
                "line": 1,
                "title": "lost write",
                "blocking": True,
            }
        ],
    }
    label, posted, kind = publish_github_review(payload)
    assert label == "comment"
    assert kind == "comment"
    assert "event" not in posted


def test_publish_includes_resolvable_comments() -> None:
    payload = {
        "verdict": "request_changes",
        "summary": "1 blocking finding.",
        "head_sha": "deadbeef0000",
        "findings": [
            {
                "severity": "major",
                "path": "app.py",
                "line": 8,
                "title": "Total ignores tax",
                "detail": "Tax is dropped.",
                "fingerprint": "abc123",
                "blocking": True,
            }
        ],
    }
    comments = [
        {
            "path": "app.py",
            "line": 8,
            "side": "RIGHT",
            "body": finding_comment_body(payload["findings"][0]),
        }
    ]
    label, posted, kind = publish_github_review(payload, comments=comments)
    assert label == "REQUEST_CHANGES"
    assert kind == "review"
    assert posted["comments"] == comments
    assert finding_key(payload["findings"][0]) == "abc123"
    assert "sayagaki-review" in comments[0]["body"]
    assert "<!-- sayagaki:abc123 -->" in comments[0]["body"]


def test_publish_skips_stale_head() -> None:
    payload = {
        "verdict": "comment",
        "summary": "clean",
        "head_sha": "aaa",
        "findings": [],
    }
    label, posted, kind = publish_github_review(payload, pr_head_sha="bbb")
    assert label == "stale_head"
    assert kind == "comment"
    assert "skipped" in posted["body"]


def _visible(body: str) -> str:
    return "\n".join(line for line in body.splitlines() if "<!--" not in line)


def test_review_body_heading_and_hidden_keyword() -> None:
    body = review_body({"verdict": "comment", "summary": "clean", "findings": []})
    assert "## Review Report" in body
    assert "Sayagaki ›" not in body
    assert "Sayagaki appraisal" not in body
    assert "<!-- sayagaki-review -->" in body
    assert "sayagaki-review" not in _visible(body)


def test_review_body_groups_by_severity_then_type() -> None:
    payload = {
        "verdict": "request_changes",
        "summary": "403 dropSession wipes a valid login.",
        "blocking_floor": "major",
        "round": 2,
        "incremental": False,
        "head_sha": "0a5145daa86a8d7e",
        "findings": [
            {
                "path": "admin.html",
                "line": 1233,
                "severity": "major",
                "category": "correctness",
                "title": "dropSession on 403",
                "blocking": True,
            },
            {
                "path": "admin.html",
                "line": 18,
                "severity": "minor",
                "category": "correctness",
                "title": "stale-token authed flash",
                "blocking": False,
            },
            {
                "path": "admin.html",
                "line": 1280,
                "severity": "minor",
                "category": "maintainability",
                "title": "boot failure leaves poll",
                "blocking": False,
            },
            {
                "path": "admin.html",
                "line": 910,
                "severity": "info",
                "category": "style",
                "title": "dead hidden toggle",
                "blocking": False,
            },
        ],
    }
    body = review_body(payload)
    major = body.index("<summary>major")
    minor = body.index("<summary>minor")
    info = body.index("<summary>info")
    assert major < minor < info
    assert "<details open>" in body
    assert "#### Correctness" in body
    assert "#### Maintainability" in body
    assert "#### Style" in body
    assert "`admin.html:1233` — dropSession on 403" in body
    assert "`major` `admin.html:1233`" not in body
    assert "- `correctness`" not in body
    assert "```mermaid" not in body
    assert "xychart-beta" not in body
    assert "<pre>" in body
    assert "major" in body and "  1" in body
    assert "<summary>What this review checks</summary>" in body
    assert "- Floor: major" in body
    assert "Blocking floor:" not in body


def test_review_body_findings_bar_is_horizontal() -> None:
    body = review_body(
        {
            "verdict": "comment",
            "summary": "notes",
            "findings": [
                {
                    "path": "a.py",
                    "line": 1,
                    "severity": "major",
                    "category": "correctness",
                    "title": "a",
                },
                {
                    "path": "b.py",
                    "line": 2,
                    "severity": "minor",
                    "category": "correctness",
                    "title": "b",
                },
                {
                    "path": "c.py",
                    "line": 3,
                    "severity": "minor",
                    "category": "style",
                    "title": "c",
                },
            ],
        }
    )
    assert "```mermaid" not in body
    assert "xychart-beta" not in body
    pre = body[body.index("<pre>") : body.index("</pre>")]
    rows = [line for line in pre.splitlines() if line.strip() and not line.strip().startswith("<")]
    labels = [line.split()[0] for line in rows]
    assert labels == ["critical", "major", "minor", "info"]
    assert rows[0].rstrip().endswith(" 0")
    assert rows[1].rstrip().endswith(" 1")
    assert rows[2].rstrip().endswith(" 2")
    assert rows[3].rstrip().endswith(" 0")
    assert rows[2].count("█") > rows[1].count("█") > 0
    assert "█" not in rows[0]

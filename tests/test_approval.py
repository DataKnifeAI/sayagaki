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
    assert "Approved." in review_body(payload)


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
    assert "Changes requested" in review_body(payload)
    assert "sayagaki-review" in review_body(payload)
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

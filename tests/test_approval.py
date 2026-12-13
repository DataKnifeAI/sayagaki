from sayagaki.approval import review_body, review_event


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


def test_error_payload_does_not_approve() -> None:
    assert review_event({"error": "model key is not configured"}) is None

from sayagaki.github_command import fingerprints_to_close, parse_review_command


def test_top_level_approve_from_org_member() -> None:
    command = parse_review_command(
        {
            "action": "created",
            "issue": {
                "number": 20,
                "pull_request": {"url": "https://api.github.com/repos/org/repo/pulls/20"},
            },
            "comment": {
                "body": "@sayagaki approve",
                "user": {"login": "lee"},
                "author_association": "MEMBER",
            },
        }
    )
    assert command is not None
    assert command.action == "approve"
    assert command.scope == "all"
    assert command.pull_request == "20"


def test_thread_resolve_from_collaborator() -> None:
    command = parse_review_command(
        {
            "action": "created",
            "pull_request": {"number": 8},
            "comment": {
                "body": "@dkai-sayagaki resolve\n",
                "in_reply_to_id": 4411,
                "user": {"login": "lee"},
                "author_association": "COLLABORATOR",
            },
        }
    )
    assert command is not None
    assert command.action == "resolve"
    assert command.scope == "thread"
    assert command.in_reply_to_id == 4411
    assert command.pull_request == "8"


def test_approve_in_a_thread_is_ignored() -> None:
    assert (
        parse_review_command(
            {
                "action": "created",
                "pull_request": {"number": 8},
                "comment": {
                    "body": "@sayagaki approve",
                    "in_reply_to_id": 9,
                    "user": {"login": "lee"},
                    "author_association": "OWNER",
                },
            }
        )
        is None
    )


def test_extra_words_are_not_a_command() -> None:
    assert (
        parse_review_command(
            {
                "action": "created",
                "issue": {"number": 1, "pull_request": {}},
                "comment": {
                    "body": "@sayagaki resolve please",
                    "user": {"login": "lee"},
                    "author_association": "MEMBER",
                },
            }
        )
        is None
    )


def test_top_level_review_from_org_member() -> None:
    command = parse_review_command(
        {
            "action": "created",
            "issue": {
                "number": 19,
                "pull_request": {"url": "https://api.github.com/repos/org/repo/pulls/19"},
            },
            "comment": {
                "body": "@sayagaki review",
                "user": {"login": "lee"},
                "author_association": "MEMBER",
            },
        }
    )
    assert command is not None
    assert command.action == "review"
    assert command.scope == "all"
    assert command.pull_request == "19"
    assert command.reason == ""


def test_review_keeps_an_optional_reason() -> None:
    command = parse_review_command(
        {
            "action": "created",
            "issue": {"number": 19, "pull_request": {}},
            "comment": {
                "body": "@sayagaki review topped up credits\n",
                "user": {"login": "lee"},
                "author_association": "OWNER",
            },
        }
    )
    assert command is not None
    assert command.action == "review"
    assert command.reason == "topped up credits"


def test_review_in_a_thread_is_ignored() -> None:
    assert (
        parse_review_command(
            {
                "action": "created",
                "pull_request": {"number": 8},
                "comment": {
                    "body": "@sayagaki review",
                    "in_reply_to_id": 9,
                    "user": {"login": "lee"},
                    "author_association": "OWNER",
                },
            }
        )
        is None
    )


def test_outside_collaborator_cannot_command() -> None:
    assert (
        parse_review_command(
            {
                "action": "created",
                "issue": {"number": 1, "pull_request": {}},
                "comment": {
                    "body": "@sayagaki resolve",
                    "user": {"login": "stranger"},
                    "author_association": "NONE",
                },
            }
        )
        is None
    )


def test_bot_cannot_command_itself() -> None:
    assert (
        parse_review_command(
            {
                "action": "created",
                "issue": {"number": 1, "pull_request": {}},
                "comment": {
                    "body": "@sayagaki resolve",
                    "user": {"login": "dkai-sayagaki[bot]"},
                    "author_association": "OWNER",
                },
            }
        )
        is None
    )


def test_thread_resolve_closes_only_that_fingerprint() -> None:
    threads = [
        {"key": "fp-pin", "resolved": False, "comment_ids": [4411, 4412]},
        {"key": "fp-other", "resolved": False, "comment_ids": [9]},
    ]
    command = parse_review_command(
        {
            "action": "created",
            "pull_request": {"number": 8},
            "comment": {
                "body": "@sayagaki resolve",
                "in_reply_to_id": 4411,
                "user": {"login": "lee"},
                "author_association": "MEMBER",
            },
        }
    )
    assert command is not None
    assert fingerprints_to_close(command, threads) == {"fp-pin"}


def test_top_level_approve_closes_open_threads() -> None:
    threads = [
        {"key": "fp-pin", "resolved": False, "comment_ids": [1]},
        {"key": "fp-old", "resolved": True, "comment_ids": [2]},
    ]
    command = parse_review_command(
        {
            "action": "created",
            "issue": {"number": 20, "pull_request": {}},
            "comment": {
                "body": "@sayagaki approve",
                "user": {"login": "lee"},
                "author_association": "MEMBER",
            },
        }
    )
    assert command is not None
    assert fingerprints_to_close(command, threads) == {"fp-pin"}

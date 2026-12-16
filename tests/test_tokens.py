import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sayagaki.tokens import (
    authenticate,
    create_token,
    has_active_review_tokens,
    list_tokens,
    revoke_token,
)


def test_create_returns_plaintext_once_and_stores_only_the_hash(tmp_path: Path) -> None:
    record, plaintext = create_token(tmp_path, name="github-org", channel="github")
    assert plaintext.startswith("sgk_")
    assert record["name"] == "github-org"
    assert record["role"] == "review"
    assert record["channel"] == "github"
    assert record["prefix"] == plaintext[:8]
    assert "hash" not in record
    assert "token" not in record
    stored = json.loads((tmp_path / "tokens.json").read_text(encoding="utf-8"))
    assert plaintext not in json.dumps(stored)
    assert stored["tokens"][0]["hash"] != plaintext
    assert stored["tokens"][0]["prefix"] == plaintext[:8]


def test_list_omits_hashes_and_revoked_tokens_stay_listed(tmp_path: Path) -> None:
    created, _ = create_token(tmp_path, name="laptop-mcp")
    listed = list_tokens(tmp_path)
    assert [item["id"] for item in listed] == [created["id"]]
    assert "hash" not in listed[0]
    assert listed[0]["revoked"] is None
    assert revoke_token(tmp_path, created["id"]) is True
    after = list_tokens(tmp_path)
    assert after[0]["revoked"] is not None


def test_authenticate_accepts_one_of_several_tokens(tmp_path: Path) -> None:
    _, first = create_token(tmp_path, name="one")
    _, second = create_token(tmp_path, name="two")
    principal = authenticate(second, path=tmp_path, bootstrap="bootstrap-secret")
    assert principal is not None
    assert principal.name == "two"
    assert principal.can_review is True
    assert principal.can_admin is False
    assert authenticate(first, path=tmp_path, bootstrap="bootstrap-secret") is not None


def test_authenticate_rejects_revoked_and_unknown_tokens(tmp_path: Path) -> None:
    record, plaintext = create_token(tmp_path, name="gone")
    revoke_token(tmp_path, record["id"])
    assert authenticate(plaintext, path=tmp_path, bootstrap="bootstrap-secret") is None
    assert authenticate("sgk_not-a-real-token", path=tmp_path, bootstrap="bootstrap-secret") is None


def test_prefix_collision_still_authenticates_the_matching_hash(tmp_path: Path) -> None:
    first, first_plain = create_token(tmp_path, name="alpha")
    second, second_plain = create_token(tmp_path, name="beta")
    stored = json.loads((tmp_path / "tokens.json").read_text(encoding="utf-8"))
    stored["tokens"][1]["prefix"] = stored["tokens"][0]["prefix"]
    (tmp_path / "tokens.json").write_text(json.dumps(stored, indent=2) + "\n", encoding="utf-8")
    matched = authenticate(second_plain, path=tmp_path, bootstrap="")
    assert matched is not None
    assert matched.token_id == second["id"]
    other = authenticate(first_plain, path=tmp_path, bootstrap="")
    assert other is not None
    assert other.token_id == first["id"]


def test_bootstrap_cannot_review_after_a_review_token_exists(tmp_path: Path) -> None:
    assert has_active_review_tokens(tmp_path) is False
    bootstrap = authenticate("root-token", path=tmp_path, bootstrap="root-token")
    assert bootstrap is not None
    assert bootstrap.kind == "bootstrap"
    assert bootstrap.can_admin is True
    assert bootstrap.can_review is True
    create_token(tmp_path, name="github-org")
    assert has_active_review_tokens(tmp_path) is True
    after = authenticate("root-token", path=tmp_path, bootstrap="root-token")
    assert after is not None
    assert after.can_admin is True
    assert after.can_review is False


def test_create_token_expires_in_90_days_by_default(tmp_path: Path) -> None:
    record, _ = create_token(tmp_path, name="github-org", channel="github")
    created = datetime.fromisoformat(str(record["created"]))
    expires = datetime.fromisoformat(str(record["expires"]))
    assert (expires - created) == timedelta(days=90)
    listed = list_tokens(tmp_path)
    assert listed[0]["expires"] == record["expires"]


def test_create_token_rejects_ttl_outside_1_to_365(tmp_path: Path) -> None:
    try:
        create_token(tmp_path, name="too-long", ttl_days=366)
    except ValueError as exc:
        assert "365" in str(exc)
    else:
        raise AssertionError("expected ttl_days 366 to fail")
    try:
        create_token(tmp_path, name="zero", ttl_days=0)
    except ValueError as exc:
        assert "ttl_days" in str(exc)
    else:
        raise AssertionError("expected ttl_days 0 to fail")


def test_authenticate_rejects_expired_tokens(tmp_path: Path) -> None:
    record, plaintext = create_token(tmp_path, name="short", ttl_days=1)
    stored = json.loads((tmp_path / "tokens.json").read_text(encoding="utf-8"))
    stored["tokens"][0]["expires"] = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
    (tmp_path / "tokens.json").write_text(json.dumps(stored, indent=2) + "\n", encoding="utf-8")
    assert authenticate(plaintext, path=tmp_path, bootstrap="root-token") is None
    assert has_active_review_tokens(tmp_path) is False
    assert record["name"] == "short"


def test_legacy_token_without_expires_still_authenticates(tmp_path: Path) -> None:
    _, plaintext = create_token(tmp_path, name="legacy")
    stored = json.loads((tmp_path / "tokens.json").read_text(encoding="utf-8"))
    stored["tokens"][0].pop("expires", None)
    (tmp_path / "tokens.json").write_text(json.dumps(stored, indent=2) + "\n", encoding="utf-8")
    principal = authenticate(plaintext, path=tmp_path, bootstrap="root-token")
    assert principal is not None
    assert principal.name == "legacy"


def test_login_session_expires_and_is_not_stored(tmp_path: Path) -> None:
    from sayagaki.tokens import AuthConfig, mint_session

    auth = AuthConfig("root-token", "admin", "admin-secret", tmp_path)
    expired = mint_session(auth, name="admin", kind="login", ttl_s=-1)
    assert authenticate(expired, path=tmp_path, bootstrap="root-token") is None
    live = mint_session(auth, name="admin", kind="login")
    principal = authenticate(live, path=tmp_path, bootstrap="root-token")
    assert principal is not None
    assert principal.kind == "session"
    assert principal.can_admin is True
    assert not (tmp_path / "tokens.json").exists()

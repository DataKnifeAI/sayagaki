"""Hashed caller tokens for the hosted reviewer.

The cluster bootstrap secret stays in SAYAGAKI_API_TOKEN. Minted tokens are
stored as SHA-256 hashes on the review volume. Plaintext is returned once.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sayagaki.store import state_lock

_FILE = "tokens.json"
_TOKEN_BYTES = 32
_PREFIX_LEN = 8


@dataclass(frozen=True)
class AuthConfig:
    bootstrap_token: str
    admin_user: str
    admin_password: str
    tokens_root: Path
    authentik: bool = False
    authentik_group: str = ""


@dataclass(frozen=True)
class Principal:
    name: str
    role: str
    kind: str
    token_id: str | None = None
    can_review: bool = False
    can_admin: bool = False


def tokens_path(root: Path) -> Path:
    return root / _FILE


def create_token(
    root: Path,
    *,
    name: str,
    role: str = "review",
    channel: str = "mcp",
) -> tuple[dict[str, Any], str]:
    cleaned = name.strip()
    if not cleaned:
        raise ValueError("token name is required")
    if role not in {"review", "admin"}:
        raise ValueError("role must be review or admin")
    plaintext = "sgk_" + secrets.token_urlsafe(_TOKEN_BYTES)
    now = _now()
    record = {
        "id": uuid.uuid4().hex,
        "name": cleaned,
        "prefix": plaintext[:_PREFIX_LEN],
        "hash": _hash_token(plaintext),
        "role": role,
        "channel": channel.strip() or "mcp",
        "created": now,
        "last_used": None,
        "revoked": None,
    }
    path = tokens_path(root)
    with state_lock(path):
        payload = _load(path)
        payload["tokens"].append(record)
        _save(path, payload)
    return _public(record), plaintext


def list_tokens(root: Path) -> list[dict[str, Any]]:
    path = tokens_path(root)
    with state_lock(path):
        payload = _load(path)
    return [_public(item) for item in payload["tokens"]]


def revoke_token(root: Path, token_id: str) -> bool:
    path = tokens_path(root)
    with state_lock(path):
        payload = _load(path)
        found = False
        now = _now()
        for item in payload["tokens"]:
            if str(item.get("id") or "") != token_id:
                continue
            found = True
            if not item.get("revoked"):
                item["revoked"] = now
        if found:
            _save(path, payload)
        return found


def has_active_review_tokens(root: Path) -> bool:
    path = tokens_path(root)
    with state_lock(path):
        payload = _load(path)
    return any(_active_review(item) for item in payload["tokens"])


def authenticate(raw: str, *, path: Path, bootstrap: str = "") -> Principal | None:
    given = raw.strip()
    if not given:
        return None
    bootstrap_token = bootstrap.strip()
    if bootstrap_token and hmac.compare_digest(given, bootstrap_token):
        review_ok = not has_active_review_tokens(path)
        return Principal(
            name="bootstrap",
            role="admin",
            kind="bootstrap",
            can_review=review_ok,
            can_admin=True,
        )
    tokens_file = tokens_path(path)
    with state_lock(tokens_file):
        payload = _load(tokens_file)
        hashed = _hash_token(given)
        matched: dict[str, Any] | None = None
        for item in payload["tokens"]:
            stored = str(item.get("hash") or "")
            if len(stored) != len(hashed):
                continue
            if hmac.compare_digest(stored, hashed) and not item.get("revoked"):
                matched = item
                item["last_used"] = _now()
        if matched is not None:
            _save(tokens_file, payload)
    if matched is None:
        return None
    role = str(matched.get("role") or "review")
    return Principal(
        name=str(matched.get("name") or ""),
        role=role,
        kind="token",
        token_id=str(matched.get("id") or ""),
        can_review=role == "review",
        can_admin=role == "admin",
    )


def authenticate_http(authorization: str, *, config: AuthConfig) -> Principal | None:
    header = authorization.strip()
    kind, _, rest = header.partition(" ")
    if kind.lower() == "bearer":
        return authenticate(rest.strip(), path=config.tokens_root, bootstrap=config.bootstrap_token)
    if kind.lower() == "basic":
        parsed = _parse_basic(rest.strip())
        if parsed is None:
            return None
        user, password = parsed
        expect = config.admin_user.strip() or "admin"
        if not config.admin_password or not _const_eq(user, expect):
            return None
        if not _const_eq(password, config.admin_password):
            return None
        review_ok = not has_active_review_tokens(config.tokens_root)
        return Principal(
            name=expect,
            role="admin",
            kind="basic",
            can_review=review_ok,
            can_admin=True,
        )
    return None


def login_password(config: AuthConfig, username: str, password: str) -> dict[str, Any] | None:
    expect = config.admin_user.strip() or "admin"
    if not config.admin_password:
        return None
    if not _const_eq(username.strip(), expect) or not _const_eq(password, config.admin_password):
        return None
    _, plaintext = create_token(config.tokens_root, name=expect, role="admin", channel="login")
    return {
        "username": expect,
        "display_name": expect,
        "role": "admin",
        "kind": "basic",
        "token": plaintext,
        "note": "Signed in.",
    }


def login_sso(
    config: AuthConfig,
    username: str,
    display_name: str = "",
    groups: str = "",
) -> dict[str, Any] | None:
    if not config.authentik:
        return None
    user = username.strip()
    if not user:
        return None
    required = config.authentik_group.strip()
    if not required or required not in _split_groups(groups):
        return None
    display = display_name.strip() or user
    _, plaintext = create_token(config.tokens_root, name=user, role="admin", channel="sso")
    return {
        "username": user,
        "display_name": display,
        "role": "admin",
        "kind": "authentik",
        "token": plaintext,
        "note": "Signed in.",
    }


def auth_status(config: AuthConfig) -> dict[str, Any]:
    methods = ["bearer"]
    if config.admin_password:
        methods.append("basic")
    if config.authentik:
        methods.append("authentik")
    required = bool(config.bootstrap_token or config.admin_password)
    return {"auth_required": required, "methods": methods}


def _parse_basic(encoded: str) -> tuple[str, str] | None:
    try:
        raw = base64.b64decode(encoded.encode("ascii"), validate=True)
        text = raw.decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return None
    if ":" not in text:
        return None
    user, password = text.split(":", 1)
    return user, password


def _const_eq(left: str, right: str) -> bool:
    return hmac.compare_digest(
        hashlib.sha256(left.encode("utf-8")).digest(),
        hashlib.sha256(right.encode("utf-8")).digest(),
    )


def _split_groups(raw: str) -> list[str]:
    groups: list[str] = []
    for chunk in raw.replace("|", ",").replace(";", ",").split(","):
        item = chunk.strip()
        if item:
            groups.append(item)
    return groups


def _active_review(item: dict[str, Any]) -> bool:
    return str(item.get("role") or "") == "review" and not item.get("revoked")


def _hash_token(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _public(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": item.get("id"),
        "name": item.get("name"),
        "prefix": item.get("prefix"),
        "role": item.get("role"),
        "channel": item.get("channel"),
        "created": item.get("created"),
        "last_used": item.get("last_used"),
        "revoked": item.get("revoked"),
    }


def _load(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {"tokens": []}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"tokens": []}
    if not isinstance(data, dict):
        return {"tokens": []}
    tokens = data.get("tokens")
    if not isinstance(tokens, list):
        return {"tokens": []}
    return {"tokens": [item for item in tokens if isinstance(item, dict)]}


def _save(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def _now() -> str:
    return datetime.now(UTC).isoformat()

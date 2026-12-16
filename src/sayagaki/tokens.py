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
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from sayagaki.store import state_lock

_FILE = "tokens.json"
_TOKEN_BYTES = 32
_PREFIX_LEN = 8
_SESSION_TTL = 8 * 3600
DEFAULT_TOKEN_TTL_DAYS = 90
MAX_TOKEN_TTL_DAYS = 365


@dataclass(frozen=True)
class AuthConfig:
    bootstrap_token: str
    admin_user: str
    admin_password: str
    tokens_root: Path
    authentik: bool = False
    authentik_group: str = ""
    authentik_jwt_secret: str = ""
    authentik_jwks: str = ""
    authentik_issuer: str = ""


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
    ttl_days: int = DEFAULT_TOKEN_TTL_DAYS,
) -> tuple[dict[str, Any], str]:
    cleaned = name.strip()
    if not cleaned:
        raise ValueError("token name is required")
    if role not in {"review", "admin"}:
        raise ValueError("role must be review or admin")
    days = _ttl_days(ttl_days)
    plaintext = "sgk_" + secrets.token_urlsafe(_TOKEN_BYTES)
    created_at = datetime.now(UTC)
    now = created_at.isoformat()
    record = {
        "id": uuid.uuid4().hex,
        "name": cleaned,
        "prefix": plaintext[:_PREFIX_LEN],
        "hash": _hash_token(plaintext),
        "role": role,
        "channel": channel.strip() or "mcp",
        "created": now,
        "expires": (created_at + timedelta(days=days)).isoformat(),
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


def has_stored_tokens(root: Path) -> bool:
    path = tokens_path(root)
    with state_lock(path):
        payload = _load(path)
    return bool(payload.get("tokens"))


def _session_material(config: AuthConfig) -> str:
    secret = (config.bootstrap_token or config.admin_password).strip()
    if secret:
        return secret
    path = config.tokens_root / "session.key"
    if path.is_file():
        stored = path.read_text(encoding="utf-8").strip()
        if stored:
            return stored
    value = secrets.token_urlsafe(32)
    path.write_text(value + "\n", encoding="utf-8")
    return value


def _b64url_decode(raw: str) -> bytes:
    pad = "=" * (-len(raw) % 4)
    return base64.urlsafe_b64decode(raw + pad)


def jwt_claim_username(claims: dict[str, Any]) -> str:
    for key in ("preferred_username", "nickname", "sub"):
        value = str(claims.get(key) or "").strip()
        if value:
            return value
    return ""


def jwt_matches_user(claims: dict[str, Any], username: str) -> bool:
    claim = jwt_claim_username(claims)
    user = username.strip()
    return bool(user and claim and _const_eq(user, claim))


def jwt_claim_groups(claims: dict[str, Any]) -> str | None:
    raw = claims.get("groups")
    if isinstance(raw, list):
        return ",".join(str(item) for item in raw)
    if isinstance(raw, str):
        return raw
    return None


def verify_authentik_jwt(token: str, config: AuthConfig) -> dict[str, Any] | None:
    raw = token.strip()
    if raw.count(".") != 2 or not all(raw.split(".")):
        return None
    secret = config.authentik_jwt_secret.strip()
    if secret:
        return _verify_hs256(raw, secret, config.authentik_issuer.strip())
    jwks = config.authentik_jwks.strip()
    if jwks:
        return _verify_jwks(raw, jwks, config.authentik_issuer.strip())
    return None


def _verify_hs256(
    token: str, secret: str, issuer: str
) -> dict[str, Any] | None:
    header_b64, payload_b64, sig_b64 = token.split(".")
    try:
        header = json.loads(_b64url_decode(header_b64))
        payload = json.loads(_b64url_decode(payload_b64))
        given = _b64url_decode(sig_b64)
    except (ValueError, json.JSONDecodeError, UnicodeDecodeError):
        return None
    if not isinstance(header, dict) or not isinstance(payload, dict):
        return None
    if str(header.get("alg") or "") != "HS256":
        return None
    try:
        signing = f"{header_b64}.{payload_b64}".encode("ascii")
    except UnicodeEncodeError:
        return None
    expected = hmac.new(secret.encode("utf-8"), signing, hashlib.sha256).digest()
    if len(given) != len(expected) or not hmac.compare_digest(given, expected):
        return None
    return _jwt_claims_ok(payload, issuer)


def _verify_jwks(token: str, url: str, issuer: str) -> dict[str, Any] | None:
    try:
        import jwt
        from jwt import PyJWKClient
    except ImportError:
        return None
    try:
        key = PyJWKClient(url).get_signing_key_from_jwt(token)
        options = {"require": ["exp"], "verify_aud": False}
        kwargs: dict[str, Any] = {
            "algorithms": ["RS256"],
            "options": options,
            "leeway": 30,
        }
        if issuer:
            kwargs["issuer"] = issuer
            kwargs["options"] = {**options, "require": ["exp", "iss"]}
        payload = jwt.decode(token, key.key, **kwargs)
    except Exception:  # noqa: BLE001 - invalid SSO jwt is a 401, not a 500
        return None
    if not isinstance(payload, dict):
        return None
    return payload


def _jwt_claims_ok(payload: dict[str, Any], issuer: str) -> dict[str, Any] | None:
    exp = payload.get("exp")
    if exp is None:
        return None
    try:
        if int(exp) < int(time.time()):
            return None
    except (TypeError, ValueError):
        return None
    if issuer and str(payload.get("iss") or "") != issuer:
        return None
    return payload


def mint_session(
    config: AuthConfig, *, name: str, kind: str, ttl_s: int = _SESSION_TTL
) -> str:
    secret = _session_material(config)
    if not secret:
        raise ValueError("session signing key is not configured")
    exp = int(time.time()) + int(ttl_s)
    payload = json.dumps({"n": name, "k": kind, "e": exp}, separators=(",", ":"))
    raw = base64.urlsafe_b64encode(payload.encode("utf-8")).decode("ascii").rstrip("=")
    mac = hmac.new(_mac_key(secret), raw.encode("ascii"), hashlib.sha256).hexdigest()
    return f"sgs.{raw}.{mac}"


def authenticate(raw: str, *, path: Path, bootstrap: str = "") -> Principal | None:
    given = raw.strip()
    if not given:
        return None
    session = _read_session(given, bootstrap)
    if session is not None:
        return session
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
        dirty = False
        now = _now()
        for item in payload["tokens"]:
            stored = str(item.get("hash") or "")
            if len(stored) != len(hashed):
                continue
            if (
                hmac.compare_digest(stored, hashed)
                and not item.get("revoked")
                and not _token_expired(item, now)
            ):
                matched = item
                previous = str(item.get("last_used") or "")
                if previous[:13] != now[:13]:
                    item["last_used"] = now
                    dirty = True
        if matched is not None and dirty:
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
    try:
        header = authorization.strip()
        kind, _, rest = header.partition(" ")
        if kind.lower() == "bearer":
            token = rest.strip()
            session = _read_session(token, _session_material(config))
            if session is not None:
                return session
            return authenticate(
                token, path=config.tokens_root, bootstrap=config.bootstrap_token
            )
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
    except (UnicodeError, ValueError, TypeError):
        return None


def login_password(config: AuthConfig, username: str, password: str) -> dict[str, Any] | None:
    expect = config.admin_user.strip() or "admin"
    if not config.admin_password:
        return None
    if not _const_eq(username.strip(), expect) or not _const_eq(password, config.admin_password):
        return None
    try:
        plaintext = mint_session(config, name=expect, kind="login")
    except ValueError:
        return None
    return {
        "username": expect,
        "display_name": expect,
        "role": "admin",
        "kind": "basic",
        "token": plaintext,
        "expires_in": _SESSION_TTL,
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
    try:
        plaintext = mint_session(config, name=user, kind="sso")
    except ValueError:
        return None
    return {
        "username": user,
        "display_name": display,
        "role": "admin",
        "kind": "authentik",
        "token": plaintext,
        "expires_in": _SESSION_TTL,
        "note": "Signed in.",
    }


def auth_status(config: AuthConfig) -> dict[str, Any]:
    methods = ["bearer"]
    if config.admin_password:
        methods.append("basic")
    if config.authentik:
        methods.append("authentik")
    required = bool(
        config.bootstrap_token
        or config.admin_password
        or has_stored_tokens(config.tokens_root)
    )
    return {"auth_required": required, "methods": methods}


def _mac_key(secret: str) -> bytes:
    return hashlib.sha256(secret.encode("utf-8")).digest()


def _read_session(raw: str, secret: str) -> Principal | None:
    if not secret.strip() or not raw.startswith("sgs."):
        return None
    parts = raw.split(".")
    if len(parts) != 3 or parts[0] != "sgs" or not parts[1] or not parts[2]:
        return None
    payload_b64, given_mac = parts[1], parts[2]
    try:
        expect = hmac.new(
            _mac_key(secret.strip()), payload_b64.encode("ascii"), hashlib.sha256
        ).hexdigest()
    except UnicodeEncodeError:
        return None
    if not hmac.compare_digest(expect, given_mac):
        return None
    pad = "=" * (-len(payload_b64) % 4)
    try:
        data = json.loads(base64.urlsafe_b64decode(payload_b64 + pad))
    except (ValueError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    try:
        exp = int(data.get("e") or 0)
    except (TypeError, ValueError):
        return None
    if exp < int(time.time()):
        return None
    name = str(data.get("n") or "").strip()
    if not name:
        return None
    return Principal(
        name=name,
        role="admin",
        kind="session",
        can_review=False,
        can_admin=True,
    )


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


def _ttl_days(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        try:
            if isinstance(value, float) and value.is_integer():
                value = int(value)
            elif isinstance(value, str) and value.strip().lstrip("-").isdigit():
                value = int(value.strip())
            else:
                raise TypeError
        except (TypeError, ValueError):
            raise ValueError("ttl_days must be between 1 and 365") from None
    if value < 1 or value > MAX_TOKEN_TTL_DAYS:
        raise ValueError("ttl_days must be between 1 and 365")
    return value


def _token_expired(item: dict[str, Any], now: str | None = None) -> bool:
    raw = str(item.get("expires") or "").strip()
    if not raw:
        return False
    try:
        expires = datetime.fromisoformat(raw)
    except ValueError:
        return True
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=UTC)
    stamp = datetime.fromisoformat(now or _now())
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=UTC)
    return stamp >= expires


def _active_review(item: dict[str, Any]) -> bool:
    return (
        str(item.get("role") or "") == "review"
        and not item.get("revoked")
        and not _token_expired(item)
    )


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
        "expires": item.get("expires"),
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

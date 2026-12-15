import base64
import hashlib
import hmac
import json
import time

JWT_HMAC = "sayagaki-test-hmac"


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def hs256_jwt(
    username: str,
    groups: str | list[str] = "sayagaki-admin",
    *,
    secret: str = JWT_HMAC,
    expired: bool = False,
) -> str:
    if isinstance(groups, str):
        group_claim = [groups] if groups else []
    else:
        group_claim = list(groups)
    header = _b64url(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode())
    payload = _b64url(
        json.dumps(
            {
                "preferred_username": username,
                "groups": group_claim,
                "exp": int(time.time()) - 60 if expired else int(time.time()) + 3600,
            },
            separators=(",", ":"),
        ).encode()
    )
    sig = hmac.new(
        secret.encode("utf-8"),
        f"{header}.{payload}".encode("ascii"),
        hashlib.sha256,
    ).digest()
    return f"{header}.{payload}.{_b64url(sig)}"

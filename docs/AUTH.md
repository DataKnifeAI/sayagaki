# Authentication

Sayagaki follows the same split as Freya and the game-operator admin surfaces: **machine bearer** for MCP and GitHub Actions, **HTTP Basic** for an operator login, **Authentik ForwardAuth** for the SSO callback only.

`POST /v1/review` never accepts Authentik headers. Review stays on a minted `review` token (or the bootstrap secret until the first review token exists).

## Tokens

Hashed caller records live at `$SAYAGAKI_STATE_DIR/tokens.json` on the review volume. Plaintext is returned **once**.

| Kind | Source | Review | Admin (mint/revoke) |
|------|--------|--------|---------------------|
| Bootstrap | Secret `sayagaki-api-token` → `SAYAGAKI_API_TOKEN` | Yes, until a `review` token exists | Yes |
| Review token | `sayagaki token create` or `POST /v1/tokens` | Yes | No |
| Admin session | `POST /v1/auth/login` or `GET /v1/auth/sso` | No | Yes (HMAC session, 8h) |
| HTTP Basic | `SAYAGAKI_ADMIN_USER` / `SAYAGAKI_ADMIN_PASSWORD` | Same as bootstrap | Yes |

Mint on the volume:

```bash
SAYAGAKI_STATE_DIR=/data sayagaki token create --name github-org --channel github
SAYAGAKI_STATE_DIR=/data sayagaki token create --name laptop-mcp --channel mcp
SAYAGAKI_STATE_DIR=/data sayagaki token list
SAYAGAKI_STATE_DIR=/data sayagaki token revoke <id>
```

After the first active review token, bootstrap and Basic cannot call `POST /v1/review`. Put a dedicated review token in GitHub org `SAYAGAKI_API_TOKEN` and a different one in laptop MCP. Do not copy the cluster bootstrap secret into GitHub.

## Login (Freya-shaped)

Public:

| Route | Use |
|-------|-----|
| `GET /v1/auth/status` | `{auth_required, methods: [bearer, basic, authentik]}` |
| `POST /v1/auth/login` | JSON `{username, password}` matching admin Basic; returns a session bearer |
| `GET /v1/auth/sso` | Traefik ForwardAuth injects `X-authentik-username` (and optional `X-authentik-name`) |

Protected:

| Route | Who |
|-------|-----|
| `POST /v1/review` | Review token, or bootstrap/Basic before any review token exists |
| `GET/POST /v1/tokens`, `DELETE /v1/tokens/{id}` | Bootstrap, Basic, or an admin session |

Public HTML: `GET /` and `GET /admin` (login chooser + token table). The page talks to the JSON API with a session stored in `localStorage`. Authentik returns HTML on `GET /v1/auth/sso` when `Accept` includes `text/html`, then redirects to `/admin`.

`/healthz` and `/readyz` stay public. `GET /v1/status` is public model/auth-method metadata.

Set `SAYAGAKI_ADMIN_USER` (default `admin`) and `SAYAGAKI_ADMIN_PASSWORD` on the review pods for Basic. Authentik is **off** until `SAYAGAKI_AUTHENTIK=1`. `SAYAGAKI_AUTHENTIK_GROUP` is required and must appear in the verified JWT `groups` claim (or `X-authentik-groups` when the JWT omits it). `GET /v1/auth/sso` verifies `X-authentik-jwt`: HMAC-SHA256 with `SAYAGAKI_AUTHENTIK_JWT_SECRET`, or RS256 against `SAYAGAKI_AUTHENTIK_JWKS` (optional `SAYAGAKI_AUTHENTIK_ISSUER`). The username header must match `preferred_username` / `nickname` / `sub`. Unsigned or shape-only tokens are 401.

The operator injects those env vars from CR `spec.authentik` and `spec.adminCredentialsSecretRef`. Sample ForwardAuth: [authentik-forward-auth.yaml](authentik-forward-auth.yaml). nprd has no `authentik-server` — run a proxy outpost in the sayagaki namespace ([authentik-outpost.yaml](authentik-outpost.yaml)) and ForwardAuth to `http://authentik-outpost.sayagaki.svc.cluster.local:9000/outpost.goauthentik.io/auth/traefik`. Public `https://auth.dataknife.net/outpost.goauthentik.io/auth/traefik` 404s (outpost lookup is by app Host). IngressRoute needs `ingressClassName: traefik`. Do not apply until an Authentik Proxy provider exists for `sayagaki.dataknife.net`, Secret `sayagaki-authentik` holds the JWT key, and Secret `sayagaki-authentik-outpost` holds the outpost token.

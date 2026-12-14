---
name: sayagaki
description: >-
  Requests a Sayagaki written appraisal of a local diff before a pull request
  exists. Use when work should be reviewed before GitHub, when the user asks
  for Sayagaki or a pre-PR review, or when blocking findings must be checked
  without opening or commenting on a pull request.
---

# Sayagaki

Appraise the current diff before it hits GitHub. A pull request is not required.

## When to use

- Before opening or updating a pull request.
- After local changes that should be reviewed.
- When the user asks for Sayagaki, a written appraisal, or a review before GitHub.

## Do not

- Open, comment on, approve, or request changes on a pull request just to get this appraisal.
- Print API keys, tokens, `.env` contents, or key fingerprints.
- Copy a model key or runner token from another checkout, cluster secret, MCP config, or sibling `.env`.
- Search other repositories or local config to fill a missing key.

## Path

1. MCP `review_local` / `review_diff`. Hosted API when `SAYAGAKI_URL` and `SAYAGAKI_API_TOKEN` are set for this project (`source: hosted`).
2. Fallback: local CLI `sayagaki review --json` in the repository under review (`source: local`).
3. On `request_changes`, fix the blocking findings, re-run the appraisal, then push. Do not open a pull request just to get a review.
4. Do not merge unattended. Merge stays a human step until this loop is proven on real PRs.

Hosted review is used only when both URL and token are set for this project. When they are not set, use the local engine. If a live model call needs a key and none has been provided for this project, stop the live call and say so. `gates_only` still runs the local gates without a model key.

## MCP

Start the server with `sayagaki mcp`. Tools:

| Tool | Use |
|------|-----|
| `review_local` | Appraise the current repo diff, including the working tree |
| `review_diff` | Appraise a provided unified diff |

Useful `review_local` arguments: `repo`, `base`, `verify`, `gates_only`, `again`, `full`.

Useful `review_diff` arguments: `diff`, `repository`, `branch`, `base_ref`, `head_sha`, `gates_only`, `again`.

The tool result is JSON. `source` is `hosted` or `local`. `code` follows the CLI: `0` clean or notes only, `2` blocking findings, `3` round limit or bad config, `4` model failure. A blocking appraisal is still a successful tool call. Read `verdict`.

## CLI

```bash
sayagaki review --json
sayagaki review --json --gates-only
sayagaki review --json --verify
```

Without a project model key, run `--gates-only`. That still scans secrets and can run `make verify`.

## Verdict

- `comment` with notes: notes stay notes. Continue.
- `request_changes`: blocking findings are defects. Fix them before GitHub.

Hosted review does not run `make verify`. On the local path, a normal review uses the repo verify gate when one exists. Pass `verify` or `--verify` when the agent should force that gate.

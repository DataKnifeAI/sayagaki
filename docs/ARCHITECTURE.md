# Architecture

Sayagaki is a local review engine. It appraises a diff and writes a short verdict.

```text
diff
  -> incremental hunk selection
  -> secret scan and optional make verify
  -> scout A and scout B in parallel
  -> merge by fingerprint
  -> adjudicator only on splits or major findings
  -> store round state
  -> markdown or JSON appraisal
```

## Roles

| Role | Default | Job |
|------|---------|-----|
| Scout A | `z-ai/glm-5.3-flash` | First pass over the hunks |
| Scout B | `qwen/qwen3.8-27b` | Second family, same hunks |
| Adjudicator | `z-ai/glm-5.3` | Keep or drop disputed and major findings |

All three calls use one OpenAI-compatible client. `OPENAI_BASE_URL` starts at OpenRouter and can later point at Billet.

## Loop rules

- A fingerprint stays closed after it drops out of a later review, unless its file changes again.
- Only confirmed `critical` and `major` findings request changes.
- A branch stops after two model rounds unless the caller passes `--again`.
- Missing keys still allow `--gates-only`.

## State

Review memory lives in `.sayagaki/state.json` inside the reviewed repository. That directory is local and stays out of git.

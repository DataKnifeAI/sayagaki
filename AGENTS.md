# Agent instructions

Sayagaki reviews diffs. Keep changes verify-first.

Follow org defaults: https://github.com/DataKnifeAI/.github/blob/main/AGENTS.md
Shared skills: https://github.com/DataKnifeAI/agent-skills

Do not add vendor-only instruction files (`CLAUDE.md`, `.cursorrules`, Copilot
copies, Cursor `.mdc`).

## This repository

- Run `make verify` before calling a change done.
- Model calls go through the OpenAI-compatible client. Do not hard-code a closed model as the default.
- Default roles stay open weight: `z-ai/glm-5.3-flash`, `qwen/qwen4-35b-a3b`, `z-ai/glm-5.3`.
- Blocking findings are defects. Style notes stay notes.
- Do not commit `.env`, API keys, or `.sayagaki/` review state.
- The operator waits for Secrets the user provides for this project. Do not copy a model key or runner token from another checkout.
- Before a pull request exists, appraise the local diff with the Sayagaki skill, `sayagaki mcp`, or `sayagaki review --json`. Do not open a pull request just to get that review.

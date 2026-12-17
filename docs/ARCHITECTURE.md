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
| Scout B | `qwen/qwen4-35b-a3b` | Second family, same hunks |
| Adjudicator | `z-ai/glm-5.3` | Keep or drop disputed and major findings |

All three calls use one OpenAI-compatible client. `OPENAI_BASE_URL` starts at OpenRouter and can later point at Billet.

## Loop rules

- A fingerprint stays closed after it drops out of a later review, unless its file changes again.
- Only confirmed `critical` and `major` findings request changes.
- A pull request review approves when the verdict is `comment` and no finding is blocking. Notes do not withhold the approval.
- Incomplete scout coverage is not a clean appraisal. A missing, failed, or unparseable scout reply requests changes. A provider credit or budget error, including a partial scout round, skips the review and does not request changes.
- A branch head stops after two model rounds unless the caller passes `--again` or an operator posts `@sayagaki review`. A new commit resets the head and can start another review.
- The same head is not sent to the models again.
- Model reviews stop at 6 in a rolling hour, and at 8 per repository in a rolling day. The ledger survives a restart.
- Missing keys still allow `--gates-only`.

## State

Review memory lives in `.sayagaki/state.json` inside the reviewed repository. That directory is local and stays out of git.

Writes use optimistic locking on `last_head` and `rounds`. If two appraisals finish at the same time, the second write is dropped and the returned appraisal keeps its verdict without mutating stored state.

## Agents

A skill and `sayagaki mcp` let an agent request an appraisal before a pull request exists. MCP tools collect the local diff or accept a unified diff. When `SAYAGAKI_URL` and `SAYAGAKI_API_TOKEN` are set for this project, the MCP posts that diff to the hosted review API. Otherwise it runs the local engine. This path does not open or comment on a pull request.

Hosted credentials and local model credentials each must come from one place: either the project `.env` or the launch environment, not a mix. MCP sends `client_truncated` on hosted requests when the client-side diff budget was applied so server cache keys stay correct.

## Cluster

The operator reconciles a `Sayagaki` custom resource into the review Deployment, Service, volume, and Ingress. The review Deployment runs three replicas on a ReadWriteMany volume. A rollout keeps the current reviewers Ready until the replacements pass readiness. Runners call `POST /v1/review` with the pull request diff. The model key and bootstrap admin token come from Secrets in that namespace. Minted review tokens are hashed on the review volume (`tokens.json`). Review records and the spend ledger use file locks on that volume. Auth is documented in [AUTH.md](AUTH.md).

GitHub-hosted runners use the Ingress URL. In-cluster runners use the Service URL after the ARC scale set is attached. The operator records both URLs and the runner label. It does not install the runners.

# Sayagaki

![Sayagaki — the written appraisal](docs/assets/sayagaki-hero.jpg)

**Sayagaki — the written appraisal.**

A review engine for the [DataKnifeAI](https://github.com/DataKnifeAI) fleet. It reads a diff, runs the Tang gate, and returns structured findings. The first inference path is OpenRouter with open-weight models. The same roles later point at Billet or any OpenAI-compatible vLLM host.

| Sibling | Role vs Sayagaki |
|---------|------------------|
| [tang](https://github.com/DataKnifeAI/tang) | Verify gate before model calls |
| [inferge](https://github.com/DataKnifeAI/inferge) | RSI board; Review cards can call this engine |
| [billet](https://github.com/DataKnifeAI/billet) | Local vLLM later (`OPENAI_BASE_URL`) |
| [hamon](https://github.com/DataKnifeAI/hamon) | Observe review latency |
| [pulseblade](https://github.com/DataKnifeAI/pulseblade) | GPU and worker health once local hosting starts |

## What it does

1. Collect the diff against the base branch, including the working tree.
2. On a later pass, review only new hunks plus files that still have open findings.
3. Run secret scan, and `make verify` when asked or when the repo already has that gate.
4. Send the same hunks to two open-weight scouts in parallel.
5. Call the adjudicator only when the scouts split or a finding is major.
6. Keep settled fingerprints closed unless that file changed again.
7. Request changes only for confirmed defects. Style notes stay notes.
8. Stop after two model rounds on the same head unless `--again` is passed. A new commit on the branch starts a new head and can review again.

## Quick start

```bash
python3 -m venv .venv
source .venv/bin/activate
make install
cp .env.example .env
# set OPENROUTER_API_KEY
sayagaki review
sayagaki review --json
sayagaki review --verify
```

Without a key, `sayagaki review --gates-only` still runs the local gates.

## Pre-GitHub review

An agent can ask for a Sayagaki appraisal before a pull request exists. The skill is `skills/sayagaki/SKILL.md`. Cursor also loads it from `.cursor/skills/sayagaki/`.

```bash
sayagaki review --json
sayagaki mcp
```

MCP tools are `review_local` and `review_diff`. When `SAYAGAKI_URL` and `SAYAGAKI_API_TOKEN` are set for this project, those tools call the hosted `POST /v1/review`. When they are not set, the tools use the local review engine. Opening or commenting on a pull request is not required. Hosted review does not run `make verify`.

## Models

| Role | Default | When it runs |
|------|---------|--------------|
| Scout A | `z-ai/glm-5.3-flash` | Every model review |
| Scout B | `qwen/qwen4-35b-a3b` | Every model review, in parallel |
| Adjudicator | `z-ai/glm-5.3` | Scout disagreement or a major finding |

Override the ids in `sayagaki.toml` or the environment. Point `OPENAI_BASE_URL` at Billet when the GPU host is ready. Local model names replace the OpenRouter ids in the same three roles.

Effort stays `low` unless a role overrides it. GLM defaults to maximum effort, so the client always sends an explicit value.

## Commands

| Command | Result |
|---------|--------|
| `sayagaki review` | Review the current diff and print the appraisal |
| `sayagaki review --json` | Same review as JSON |
| `sayagaki review --gates-only` | Secrets and verify, no model calls |
| `sayagaki review --verify` | Run `make verify` before the models |
| `sayagaki review --again` | Allow a round after the two-round stop |
| `sayagaki status` | Show stored rounds and open fingerprints |
| `sayagaki serve` | Host `POST /v1/review`, `POST /v1/command`, and the `/admin` token UI |
| `sayagaki mcp` | Serve `review_local` and `review_diff` over MCP stdio |

## Cluster and runners

The operator project is in this repository. It hosts the review service on nprd-apps, then GitHub Actions runners call that service. Install, Secrets, and runner variables are in [docs/RUNNERS.md](docs/RUNNERS.md).

GitHub `main` mirrors to [dk-raas/dkai/agents/sayagaki](https://gitlab.com/dk-raas/dkai/agents/sayagaki). That pipeline publishes both Harbor images and rolls the operator on nprd-apps. Deploy routing is the project variable `SAYAGAKI_CONFIG`. The kubeconfig is `NPRD_APPS_KUBECONFIG`.

```bash
docker build -t sayagaki:local .
docker build -f Dockerfile.operator -t sayagaki-operator:local .
kubectl apply -f config/crd/sayagaki.dataknife.ai_sayagakis.yaml
kubectl apply -k config/default
```

The first install publishes `library/sayagaki` and `library/sayagaki-operator` before the cluster pull. Later updates are the GitLab pipeline. Provide `sayagaki-openrouter` and `sayagaki-api-token` for this project. The operator does not take those values from another checkout.

Exit codes: `0` clean or notes only, `2` blocking findings, `3` round limit or bad config, `4` model failure. Incomplete scout coverage is a blocking finding, not a clean comment. A provider credit or budget error is a skip, not a blocking finding.

## Configure

| Variable | Purpose |
|----------|---------|
| `OPENROUTER_API_KEY` / `OPENAI_API_KEY` | API key. OpenRouter is preferred |
| `OPENAI_BASE_URL` | Default `https://openrouter.ai/api/v1` |
| `SAYAGAKI_SCOUT_A` | First scout model id |
| `SAYAGAKI_SCOUT_B` | Second scout model id |
| `SAYAGAKI_ADJUDICATOR` | Adjudicator model id |
| `SAYAGAKI_EFFORT` | Reasoning effort, default `low` |
| `SAYAGAKI_MAX_ROUNDS` | Model rounds on one branch, default `2` |
| `SAYAGAKI_MAX_REVIEWS_PER_HOUR` | Model reviews in a rolling hour, default `24` |
| `SAYAGAKI_MAX_REVIEWS_PER_PR_PER_HOUR` | Model reviews for one pull request in a rolling hour, default `4` |
| `SAYAGAKI_MAX_REVIEW_RECOVERIES_PER_PR_PER_HOUR` | Extra `@sayagaki review` rounds after that cap, default `2` |
| `SAYAGAKI_MAX_REVIEWS_PER_REPO_PER_DAY` | Model reviews for one repository in a rolling day, default `0` (off) |
| `SAYAGAKI_URL` | Hosted review base URL for MCP pre-GitHub appraisals |
| `SAYAGAKI_API_TOKEN` | Bootstrap admin bearer on the server; a minted review token for MCP/CI |
| `SAYAGAKI_ADMIN_USER` | HTTP Basic username, default `admin` |
| `SAYAGAKI_ADMIN_PASSWORD` | HTTP Basic password for operator login |
| `SAYAGAKI_AUTHENTIK` | Set `1` to enable `GET /v1/auth/sso` |
| `SAYAGAKI_AUTHENTIK_GROUP` | Required Authentik group when SSO is on |

Other repositories attach with the reusable workflow in [docs/RUNNERS.md](docs/RUNNERS.md). Draft review is off unless `SAYAGAKI_REVIEW_DRAFTS` is `true`. A clean appraisal approves the pull request. Blocking findings request changes. Merge stays gated by that review. The review job fails only when the appraisal could not be produced or published. Notes stay in the approval body and do not block it. A published comment includes the review token counts and the provider cost when the model response reports one.

`sayagaki.toml` in the reviewed repo can set the same model roles.

## Develop

```bash
make verify
```

## License

Apache License 2.0 · DataKnifeAI

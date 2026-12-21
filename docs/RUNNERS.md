# Host Sayagaki and attach GitHub runners

Sayagaki runs in the cluster. GitHub Actions runners send the pull request diff to that service. The runner does not hold the model key.

## Surfaces

Review runs through three entry points; they share one engine and appraisal contract:

| Surface | Use | CI? |
|---------|-----|-----|
| **CLI** | `sayagaki review` on a local git checkout (models on the host or gates-only) | GitHub Actions use sibling `sayagaki github-*` commands that call the **hosted API** and GitHub publish helpers — not a second review implementation |
| **API** | `POST /v1/review` on the cluster Deployment (`sayagaki serve`) | Primary path for pull request automation |
| **MCP** | `sayagaki mcp` for IDE and agents | Not used in CI |

For development, run `sayagaki review` in the repo you are changing. In CI, workflows in [DataKnifeAI/github-workflows](https://github.com/DataKnifeAI/github-workflows) only check out git, put a **pinned** Sayagaki ref on `PYTHONPATH` (no pip, no `setup-python`) for trusted `github-publish` helpers, set `SAYAGAKI_URL` / `SAYAGAKI_API_TOKEN`, and invoke CLI subcommands (`github-review` → hosted API, `github-publish` → GitHub REST, `github-command` → `@sayagaki resolve` / `@sayagaki approve` / `@sayagaki review`). They do not embed review, diff, or model logic in YAML. The GitHub helpers are stdlib-only; the runner must already have Python 3.12+.

**Migration:** Consumer repositories should call `DataKnifeAI/github-workflows` reusable workflows and composite actions—not copies under `sayagaki/.github/workflows` or `sayagaki/.github/actions`. This repository keeps `sayagaki/.github/workflows/review.yml` as a dogfood caller that pins immutable workflow and `sayagaki_ref` SHAs. Callers that still point at removed Sayagaki workflow paths on `main` must repoint or pin an older revision.

## Cluster

Target **nprd-apps**. Review jobs and runners stay off prd, the same split as the ARC reinstall plan.

GitHub is the source of truth. A push to `main` mirrors to [dk-raas/dkai/agents/sayagaki](https://gitlab.com/dk-raas/dkai/agents/sayagaki). GitLab CI then builds `library/sayagaki` and `library/sayagaki-operator`, tags both with the short commit SHA, and rolls the operator and review Deployment on nprd-apps. GitLab `main` must accept updates only from the mirror identity. A direct GitLab push must not be able to start a release that skipped GitHub `make verify`.

The deploy job reads the project file variable `SAYAGAKI_CONFIG` and the kubeconfig variable `NPRD_APPS_KUBECONFIG`. The example routing file is `deploy/nprd-config.example.yaml`. The job does not use `PRD_APPS_KUBECONFIG` or `FACELESS_CONFIG`, because that group file routes other projects to prd-apps. The deploy identity lives in `sayagaki-ci` and is applied with `kubectl apply -k config/ci`. Operator ClusterRole and ClusterRoleBinding stay with the privileged install. The deploy job applies the CRD, operator namespace, operator Deployment, and review resource. It does not apply operator RBAC. Volume cutover patches `spec.replicas` on the operator and review Deployments (`config/ci/*_role.yaml` also grants `deployments/scale`).

The manual install below is the first-time path. Later operator updates come from that pipeline.

**Rollout:** The review Deployment runs three replicas on a ReadWriteMany volume and rolls with `maxUnavailable: 0` and `maxSurge: 1`. The current reviewers stay Ready until the replacement pods pass readiness, so a deploy keeps a reviewer up. Review records and the spend ledger take file locks on that volume. An older ReadWriteOnce claim stays in service at one replica until the deploy job stops the writers, copies that claim onto `sayagaki-data-rwx` (file contents only — TrueNAS NFS rejects chmod/utime on the mount root), and marks the shared claim migrated. Later deploys keep the current reviewers Ready through the rollout.

1. Build and publish `harbor.dataknife.net/library/sayagaki:0.1.0` and `harbor.dataknife.net/library/sayagaki-operator:0.1.0`.
2. Put `harbor-registry-secret` in `sayagaki-system` and `sayagaki`.
3. Install the operator:

```bash
kubectl --context nprd-apps apply -f config/crd/sayagaki.dataknife.ai_sayagakis.yaml
kubectl --context nprd-apps apply -k config/default
```

4. Create the two Secrets from values you provide for this project. The operator waits until both exist. See `config/samples/secrets.yaml.example`.
5. Apply the sample:

```bash
kubectl --context nprd-apps apply -f config/samples/sayagaki_v1alpha1_sayagaki.yaml
kubectl --context nprd-apps -n sayagaki get sayagaki
```

`status.phase` becomes `Ready` when the review Deployment is up. `status.clusterUrl` is the in-cluster address. `status.ingressUrl` is the address GitHub-hosted runners use. `status.runnerLabel` is `dkai-nprd`.

DNS for `sayagaki.dataknife.net` must reach the nprd Traefik ingress before GitHub-hosted runners can call it.

## GitHub attachment

On the repository:

| Name | Kind | Value |
|------|------|-------|
| `SAYAGAKI_URL` | variable | `https://sayagaki.dataknife.net` for GitHub-hosted runners, or `http://sayagaki.sayagaki.svc.cluster.local` for runners in the same cluster |
| `SAYAGAKI_API_TOKEN` | secret | a minted **review** token (`sayagaki token create --channel github`). Do not copy the cluster bootstrap secret `sayagaki-api-token` |
| `SAYAGAKI_RUNNER` | variable | leave unset to use `dkai-nprd` |
| `SAYAGAKI_REVIEW_DRAFTS` | variable | leave unset or any value other than `true` to skip draft pull requests |

The nprd scale set `dkai-nprd` is the default runner. GitHub-hosted runners can still be selected with `SAYAGAKI_RUNNER=ubuntu-latest`.

Other repositories call the reusable workflow. Include `ready_for_review` so a draft is reviewed after it is marked ready:

```yaml
on:
  pull_request:
    types: [opened, synchronize, reopened, ready_for_review]
  issue_comment:
    types: [created]
  pull_request_review_comment:
    types: [created]

jobs:
  review:
    uses: DataKnifeAI/github-workflows/.github/workflows/sayagaki-review.yml@v1
    secrets:
      SAYAGAKI_API_TOKEN: ${{ secrets.SAYAGAKI_API_TOKEN }}
    with:
      sayagaki_ref: v0.1.0
      review_drafts: ${{ vars.SAYAGAKI_REVIEW_DRAFTS == 'true' }}
```

Draft review is off by default. Set `SAYAGAKI_REVIEW_DRAFTS=true` to review drafts. Fork pull requests stay skipped. When draft review is off, a draft is reviewed after it is marked ready, if the caller listens for `ready_for_review`.

The composite action is `DataKnifeAI/github-workflows/.github/actions/sayagaki-review@v1` when a caller wants the review step inside its own job. Pin the action to a workflows ref you trust, and set `sayagaki_ref` to a Sayagaki release tag or branch that defines `publish_github_review`. The action checks out that Sayagaki ref into `sayagaki-publisher`, puts `sayagaki-publisher/src` on `PYTHONPATH`, and checks out the pull request head separately with `fetch-depth: 0` only to collect the diff. It does not run `setup-python` or `pip`. Appraisal JSON goes to the hosted reviewer. `python3 -P -m sayagaki github-*` uses the pinned publisher. `github-review` git checks, fetch, and diff run in the pull request checkout (`GITHUB_WORKSPACE`), not in `sayagaki-publisher`. Do not check out GitHub's merge ref before calling the action; a mismatched tree would label the appraisal with `head_sha` while diffing another commit.

The reusable workflow in `DataKnifeAI/github-workflows` uses the same composite action: trusted `sayagaki_ref` for the publisher checkout, pull request head for the diff. Pin the reusable workflow ref (for example `@v1`) on callers; set `sayagaki_ref` to the Sayagaki revision you trust.

If the review image is rolled back after a two-scout failure, the older binary can reuse a stored incomplete same-head block and can treat that failed head as an incremental CLI baseline. Clear or reappraise those `.sayagaki` / hosted state records before trusting a downgraded reader.

Per-head round limits apply on every event, including `synchronize`. Pass `AGAIN=true` only on `workflow_dispatch` (or an explicit manual rerun) when another paid model round is intended. If a job stops after a round-limit response but hosted state already holds the committed appraisal for the same head—for example the HTTP response was lost after the service charged a round—run `sayagaki github-review --replay` (or `GET /v1/review?repository=...&branch=...&base_ref=...&head_sha=...`) to fetch that JSON without requesting a new round. Replay does not repair a missing GitHub review post; it only returns stored state.

The publisher checks that the appraisal `head_sha` matches the event head before submission. It does not retract an older change request if a later run approves the same revision, and delayed jobs can still post out of order. Gate merge on the published review and conversation resolution. A successful review job means the appraisal was produced or deliberately skipped. It does not mean the pull request is approved.

The workflow checks out the pull request head commit (not GitHub's merge ref), posts that diff with `head_sha` set to the same commit, and submits a GitHub review when the `github-review` step succeeds. A `comment` verdict with no blocking findings approves the pull request. That approval is a pull request review, and the verdict name `comment` means there is nothing blocking. `request_changes` submits a request-changes review. The job stays successful so merge is gated by that review, not by the check. A spend-cap skip posts a comment with the cap reason and does not fail the job. A provider credit or budget error is the same class of skip: a comment that asks for more credits, not a change request. Infra failures, a bad hosted response, and a missing appraisal still fail the job. The review body and each finding thread include an HTML comment `<!-- sayagaki-review -->` so an automation can match them. The review body also lists a horizontal findings-by-severity bar, cost, models, tokens, latency, round, floor, and head. Each blocking finding is also posted as a review thread so it can be resolved. Findings that cannot sit on a diff line become file comments on the pull request. A later review resolves Sayagaki threads whose findings are gone. If GitHub rejects that resolve mutation, the job still succeeds and the review event stands. An approval from the same reviewer replaces the earlier request-changes review and resolves the remaining Sayagaki threads. Notes stay on the approval and do not block it. Pass `approve: false` to post a plain pull request comment instead of approving. Hosted `verdict: error` appraisals (including store write conflicts) do not run `github-publish`; the job fails without posting a pull request review event. If GitHub HTTP-rejects `APPROVE` (org policy or token), the publisher posts a `COMMENT` review that says so. That stamp is not an approval. A network or timeout failure still exits 1. `REQUEST_CHANGES` is not downgraded: a rejected change request still fails the job so merge does not fail open. `workflow_dispatch` reviews the selected branch and then publishes the stored appraisal for the open pull request on that head.

An org member, owner, or collaborator can reply with a whole comment `@sayagaki resolve` or `@sayagaki approve` (or `@dkai-sayagaki`). Extra words do not match (`@sayagaki resolve please` is not a command). A thread reply `@sayagaki resolve` dismisses that finding. A top-level `@sayagaki resolve` or `@sayagaki approve` dismisses the open Sayagaki findings on that head. Gate findings stay open. `POST /v1/command` records the dismissals and replays the stored appraisal; `github-command` then publishes the new review event so `CHANGES_REQUESTED` can become `APPROVE` without another model round. A top-level `@sayagaki review` (optional reason after the verb) starts another model round with `again=true`. After the per-PR hour cap, that command may use a small recovery buffer (default 2) before the rolling hour resets. Recovery still obeys the org hour cap, the repo day cap, and the provider wallet. A thread reply `@sayagaki review` is ignored. Callers must list `issue_comment` and `pull_request_review_comment` on the workflow; pin `sayagaki_ref` to a publisher that defines `github-command`, and pin the reusable workflow to a github-workflows revision whose composite action runs that CLI.

Do not create a hosted state directory whose slug is `_sayagaki-ledger` or `__advisory__`; those names are reserved beside per-repository state. The shared spend ledger uses `_sayagaki-ledger.lock` at the review volume root (not a repository slug).

## Spend limits

A model review stops before the call when any of these is already used:

| Limit | Default |
|-------|---------|
| Rounds on one branch head | 2, unless `--again` |
| Same head reviewed again | skipped, no model call |
| Model reviews in a rolling hour | 24 |
| Model reviews for one pull request in a rolling hour | 4 |
| Recovery reviews after that per-PR cap | 2, `@sayagaki review` only |
| Model reviews for one repository in a rolling day | off |
| Diff size sent to the models | 48000 characters |

Gates-only and an empty diff do not spend a model review. A capped hosted review returns HTTP 429, and the GitHub job posts that reason on the pull request. The ledger is stored at the review volume root; hourly buckets are tracked separately for `github` and `advisory` channels so pre-PR MCP traffic does not consume GitHub pull request allowance. The per-pull-request hour cap uses the pull request number when the workflow sends one, otherwise the branch name. `@sayagaki review` can spend the recovery buffer after that cap; it does not raise the org hour cap or add provider credits. A published review comment includes the model-call token counts and the provider cost when the response reports one. `workflow_dispatch` on the Sayagaki review workflow starts a review outside the pull request events. It still obeys the spend caps. The `again` input only allows another round past the two-round stop.

Fork pull requests do not receive `SAYAGAKI_API_TOKEN`, so the review job runs only for branches in this repository.

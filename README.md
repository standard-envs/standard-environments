# general-environments

An open market for verifiable agent tasks. People author tasks or import benchmark
corpora, run agent harnesses against them on local Docker or isolated cloud VMs,
grade the results with deterministic criteria, and compare runs across harnesses,
models and credentials.

**Harbor is the first-class citizen.** Harbor owns execution, grading (rewardkit),
adapters, metrics, pass@k and container providers. This repository owns the
marketplace, the calibration loop, the dataset and app catalog, credentials and
routing, and the authoring UX. The test for that boundary is to delete our domain
tables: a plain Harbor installation should remain. Harbor is pinned to a commit of
the private [`harbor-patches`](https://github.com/davidbzyk/harbor-patches) fork,
so installing needs access to it.

Status: a development platform with invite-only WorkOS sign-in at
[`dev.standardenvs.com`](https://dev.standardenvs.com/auth/sign-in).
The public `standardenvs.com` site is separate. New developers use their
own accounts and model credentials; see [Contributing](CONTRIBUTING.md).

## What it does

- **Tasks and datasets.** Author Harbor tasks in the web workbench (live `task.toml`
  projection, validation, app composition), or convert and import whole benchmark
  corpora (APEX-Agents is the first) through a content-addressed pipeline.
- **Runs.** Submit a task or a benchmark selection against one or more harnesses,
  models and judges, with repetitions. Run groups freeze their selection, survive
  worker restarts and keep retry lineage. Results stream live and are classified at
  ingest (scored, no answer, failed attempt, void).
- **Grading.** Rewardkit-compatible criteria in `ge-criteria` score spreadsheets,
  documents, databases and structured output in a network-isolated verifier.
- **Credentials and routing.** Users keep their own keys and OAuth subscriptions in
  a vault and can edit them in place. Model traffic goes either direct or through a
  budgeted LiteLLM platform gateway, one virtual key per job. Self-hosted model
  servers (LM Studio, Ollama, vLLM, llama.cpp, a LiteLLM proxy) join through a
  platform-owned relay.
- **Diagnostics.** Calibration views, failure modes, fork comparison, a hint
  ladder, and leaderboards over comparable evaluation configurations.
- **Analysis and review.** Analyze boards compare run groups over the tasks they
  share (reward, pass@k, cost and tokens). Human reviews, including N-way reviews a
  repository declares, can be read across a task's versions, and campaigns let
  several people finish one public benchmark together.
- **In-app plugins.** A folder with a `plugin.toml` under
  [`packages/plugins/`](packages/plugins/README.md) is a plugin the app ships. Run
  analysis and skill-refinement run once per request in the `ge-plugin-run` Cloud Run
  job, where the agent's CLI works in a sandbox that holds only the run's home
  folder (`ge_core.plugin_exec`). Task QA and the benchmark builder hold chats on
  Cloud Run leases.
  `packages/plugins/code-review/` is the pull-request review action this repository
  runs on itself.

## Architecture

```
            browser ─────────────── /sync/* ─────────┐          se CLI
               │ HTTPS (Cloudflare tunnel)           │            │
      ┌────────▼────────┐                  ┌─────────▼────────┐   ▼
      │ web  (Next.js)  │                  │ Zero (display    │  harbor on this
      └────────┬────────┘                  │ replica, own VM) │  machine (se run,
               │ HTTP + SSE                └─────────┬────────┘  se grade, se task)
      ┌────────▼──────────────────────┐              │ logical replication
      │ api  (FastAPI)                │───── Cloud SQL (ge-dev-pg):
      └───────┬───────────────┬───────┘      control-plane state
              │ job rows +    │ Temporal
              │ Temporal      │
      ┌───────▼───────┐  ┌────▼─────────────┐
      │ workers (job, │  │ orchestrator     │  dataset publish and
      │ score, finish │  │ (Temporal        │  runner image workflows
      │ queues):      │  │  workflows)      │  (builds on Cloud Build)
      │ launch, wait, │  │                  │
      │ ingest        │  │                  │
      └──┬─────────┬──┘  └──────────────────┘
         │         │ plugin runs
         │         └────────▶ Cloud Run job ge-plugin-run
         │ one lane per run
      ┌──┴────────────┐
      ▼               ▼
    Docker (local)  GCP Batch (two VMs:
    gke (local      agent VM, grader VM)
    driver, GKE
    workloads)

 Batch and Cloud Run job state changes arrive on Pub/Sub; a worker wakes the one
 workflow each message names, and one batched reconcile catches anything missed.
 A run's model calls go to the provider directly or through the platform gateway
 (LiteLLM on Cloud Run). For a gateway run, the worker mints one budgeted virtual
 key per job, on whichever lane the run uses.
 Task bundles, run outputs and other large artifacts live in content-addressed
 storage (local sha256 store or GCS), never in the database.
```

| Component | Path | Role |
| --- | --- | --- |
| Web | `web/` | Next.js 16 and React 19 app: task workbench, benchmarks, runs and live trials, review, catalog, agent registry, and settings (credential vault, self-hosted servers). Panels are modules under `web/src/modules/`. |
| API | `services/api/` | FastAPI backend: bundle ingest, task index, run submission, trials, review pipeline, catalog, settings. Owns the Alembic migrations. |
| Worker | `services/worker/` | Durable job service. A Temporal `JobWorkflow` per job row admits it under the concurrent-VM ceiling, launches the run on the chosen lane, waits for the lane's events (Pub/Sub for GCP Batch and Cloud Run jobs; on `docker` and `gke`, the local supervisor's exit through `watch_supervisors`), and ingests evidence idempotently. Production runs three roles from one image: the main worker (shared, control and import queues), a score worker and a finish worker (`infra/main-vm/compose.yaml`). It also starts plugin runs in the `ge-plugin-run` Cloud Run job. |
| Orchestrator | `services/orchestrator/` | Temporal workers for dataset publication and for runner images, which the signer builds on Cloud Build and signs (`infra/runner-builder/`). |
| Gateway runtime | `services/gateway-runtime/` | Inference-only facade in front of the platform LiteLLM gateway. |
| Zero | `services/zero/` | Self-hosted Rocicorp Zero on its own VM: a read replica of task, trial, run and leaderboard display rows that keeps open pages current. Cloud SQL stays authoritative and every write goes through the API. |
| CLI | `cli/` | `se` (also installed as `ge`): a thin wrapper over `harbor` that runs locally, with the ge profile and the validity gate (`se task init/validate`, `se run`, `se grade`, `se doctor`, `se registry …`). It does not call the API. |
| Core | `packages/ge-core/` | Shared contracts: ports, domain models, settings, and the local and cloud adapters. Application code imports protocols from `ge_core.ports`; `ge_core.adapters.factory` is the one wiring point. |
| Criteria | `packages/ge-criteria/` | Rewardkit-compatible `@criterion` functions. |
| APEX adapter | `packages/ge-adapter-apex/` | Harbor adapter for the Mercor APEX-Agents benchmark. |
| OKF tooling | `packages/ge-okf/` | Validation, graph extraction and freshness checks for the knowledge base in `okf/`. |
| Cloud Run identity | `packages/ge-cloud-run-identity/` | Audience-bound Cloud Run identity tokens. |
| Plugins | `packages/plugins/` | In-app plugins, one folder each with its `plugin.toml`: benchmark builder, run analysis, Task QA and skill-refinement. `code-review/` beside them is the pull-request review action and its evals. |

### Execution lanes

Each lane is one `LaneSpec` row in `packages/ge-core/src/ge_core/lanes.py`
([lane contract](okf/architectures/lane-contract.md)). Production allows only `gcpbatch`.

| Lane | Where it runs | Notes |
| --- | --- | --- |
| `docker` | This machine | Harbor's Docker provider. The default for local work. |
| `gke` | A GKE cluster, driven from this machine | Harbor's GKE provider: the agent and verifier workloads run in the cluster, while Harbor, the run's handle file and its output stay on the worker's own host like `docker` (`QueueScope.HOST`), so the lane is for a laptop or a build box only. |
| `gcpbatch` | GCP Batch | Two VMs per trial: the agent works on one, and a separate grader VM scores the declared artifacts ([architecture](okf/architectures/two-vm-gcp-batch.md), [ADR-0004](okf/adrs/adr-0004-two-vm-isolated-execution.md)). |

Inside a trial, apps and their MCP servers live in the agent container, never as
sidecars. The verifier runs separately, with no network, and sees only declared
artifacts.

## Repository layout

```
web/                 Next.js app
services/
  api/               FastAPI backend and Alembic migrations
  worker/            job worker around `harbor run`
  orchestrator/      Temporal workflows
  gateway-runtime/   LiteLLM inference facade
  zero/              Zero display sync service
packages/
  ge-core/           ports, models, settings, adapters
  ge-criteria/       grading criteria
  ge-adapter-apex/   APEX-Agents adapter
  ge-okf/            knowledge-base tooling
  ge-cloud-run-identity/
  plugins/           in-app plugins
cli/                 the `se` CLI
images/              container images: verifier, batch-runner, egress-sidecar,
                     gateway-runtime, control-plane, web, plugin-run, minimal
catalog/mcp/         reviewed MCP server catalog
infra/               Terraform and ops: control-plane (Cloud SQL), main-vm,
                     gcpbatch, temporal, litellm, relay, zero, runner-builder,
                     db-dumps, beast, systemd units
okf/                 the documentation: architectures, ADRs, runbooks, schemas,
                     datasets, research, diagrams, and the generated graph
scripts/             repo tooling, including the pre-push classifier and
                     the review-receipt checker
```

## Getting started

### Prerequisites

- [uv](https://docs.astral.sh/uv/) (Python 3.13.12 is pinned in `.python-version`)
- Node 24.22.1 (`.nvmrc`); pnpm for the `web/`, `landing/`, `motion/` and `ramp-up/` roots;
  and Bun at the `.bun-version` release for the polling parser
- [mise](https://mise.jdx.dev/) for the dev tasks and the pinned Temporal CLI,
  Terraform and Cloud SQL Auth Proxy (`mise install`); the API, worker and
  orchestrator open Cloud SQL themselves, while operator migrations and the hosted
  Temporal server (`infra/temporal/temporal-server.service`) still use the proxy
- Docker, for the local lane
- Terraform 1.16.4 from `mise.toml` (not Homebrew), which `make contracts` uses to test the LiteLLM module
- A local PostgreSQL on `localhost:5432` for test databases and the isolated
  development database
- `gcloud` with access to the GE GCP project, for the development database
- Read access to `harbor-patches`

### Install

```bash
uv sync --all-packages
(cd web && pnpm install --frozen-lockfile)
make install-hooks            # points core.hooksPath at this checkout's .githooks and sets an SSH keepalive if a remote has none
sh scripts/polling_guard/parser/setup.sh   # the polling parser, with .nvmrc's Node and .bun-version's Bun
```

`make install-hooks` configures git only; it does not install the polling parser. Run the
parser's setup in this root checkout before your first push that changes JavaScript,
TypeScript or Astro, which the hook otherwise refuses (`scripts/polling_guard/parser/README.md`).

### Configure

Settings come from `.env` at the repository root (pydantic-settings, prefix `GE_`,
`__` for nesting), and an exported variable takes precedence. There is no default
database: `GE_API_DATABASE_URL` must be set. Copy one of the three blocks in
[`.env.local.example`](.env.local.example) into the root `.env`:

- **Developer mode** (new contributors): your own WorkOS sign-in against the
  shared Cloud SQL database, GCS bucket and KMS vault, through a developer identity
  the owner provisions. [Contributing](CONTRIBUTING.md#3-configure-the-backend)
  covers the access to request, GCP authentication, `mise run dev:workos` and the
  startup checks.
- **Isolated mode** (experiments, and branches that add a migration): `mise run dev:db`
  creates and migrates your own `ge_test_dev_<user>` database on the local
  PostgreSQL, seeds the dev identities, one benchmark task and a fake gateway model
  list (when the two `GE_METER__LITELLM_*` settings are set), and prints its
  `GE_API_DATABASE_URL`. Use it with local storage, file
  secrets and the loopback Temporal server. This is the "own database" local
  development that [ADR-0011](okf/adrs/adr-0011-main-vm-hosting.md) allows; it never
  holds the shared application data, which stays on Cloud SQL, and its name is one
  of the `ge_test*` databases the local PostgreSQL is reserved for.
- **Shared mode** (the owner): the Cloud SQL instance `ge-dev-pg`, the GCS bucket
  and the KMS vault, under a deployment name of your own. The API, worker and
  orchestrator open Cloud SQL themselves (`services/api/src/ge_api/db/cloud_sql.py`)
  when `GE_API_CLOUD_SQL_INSTANCE` and `GE_API_CLOUD_SQL_IMPERSONATE` are set, using
  your `gcloud auth application-default login`. There is no proxy, socket file or
  `/tmp` path.

```bash
mise run dev:db                   # isolated mode: prints GE_API_DATABASE_URL
mise run migrate:status           # which migrations the database has applied
```

The local PostgreSQL on port 5432 holds only `ge_test*` databases: test databases
and each developer's `ge_test_dev_<user>`, never the shared application data.

### Run the stack

Each task logs to `logs/<service>-<date>.log` as well as the terminal.

| Command | Starts |
| --- | --- |
| `mise run dev` | API on `127.0.0.1:8001` with reload |
| `mise run web` | Web on `localhost:3000`, pointed at the API; it installs the locked packages before each start, and restarts itself when the checkout's `HEAD` moves |
| `mise run worker` | Job worker, needed to execute runs; it needs `mise run temporal` |
| `mise run temporal` | Temporal dev server on `:7233`, UI on `:8233` |
| `mise run orchestrator` | Temporal workers for dataset workflows |
| `mise run litellm` | Local LiteLLM gateway on `:4000` |

In the shared and isolated modes the API trusts an `X-Dev-User` header, so any caller who can reach it can
act as any user, including the built-in `dev-admin`. This mode requires an explicit
`GE_ENVIRONMENT_NAME=local`. Keep that line in the block you copy to `.env`. The
local mise launchers supply it when unset. Keep the API bound to loopback as
`mise run dev` does. To run a second stack from a git worktree beside the main one, use the
[isolated worktree runbook](okf/runbooks/isolated-worktree-dev-stack.md).

## Testing

Tests need no database: STA-107 removed the test-database fixtures.

| Command | Runs |
| --- | --- |
| `make check` | Lint, types, all Python suites, Vitest and the production web build |
| `make test-api`, `test-worker`, `test-orchestrator`, `test-cli`, `test-criteria`, `test-adapter-apex`, `test-okf` | One Python surface |
| `make test-web` | Vitest |
| `make lint` | ruff, mypy, `tsc` and eslint |
| `make contracts` | Dependency policy, OKF validate, impact and freshness, lockfiles, OpenAPI drift, the single Alembic head, and the LiteLLM Terraform tests |
| `make test-docker`, `test-apex`, `test-okf-live` | Opt-in suites that need Docker, datasets or live services |

### The pre-push gate

GitHub Actions runs no tests right now. The local pre-push hook in `.githooks/` is
the test record, and every push goes through it. The hook runs as the `pre-push`
mise task on uv's Python, so a push needs mise and uv installed:

- It diffs the push against its merge base with `origin/main` and runs the static
  checks and test suites that the touched paths own. Tooling, workflow, script and
  image files also run every suite whose tests read them. The hook refuses code that
  no test surface owns until one is registered (`scripts/run_touched_tests.py`).
- A branch's first push also needs a code-review receipt unless it changes only
  Markdown. A Claude Code session runs one headless `/review high` on Sonnet 5.5
  with the Agent tool removed, and a Codex session runs
  `uv run python scripts/review_receipt.py codex --model gpt-6-luna --effort xhigh
  --instructions "..."` (the full command, instructions included, is in `CLAUDE.md`
  Git rule 6; the script refuses empty instructions). Its findings are fixed before the push (see
  `CLAUDE.md`, Git rules 6 to 8).
- Repository-wide suites are off: the hook refuses `GE_PRE_PUSH_FULL` set to
  anything but `0`.

CI (`.github/workflows/ci.yml`) keeps the full planner and test matrix, which runs
only when dispatched by hand. A push to `main` runs one marker job. When the owner
account made that push, Build images follows it on beast and stops. Production ships
every four hours from the scheduled `Migrate database` run, and at once when the owner
publishes a GitHub release of a built `main` commit (ADR-0028): Release, then Migrate
database, then Deploy. Build images' and Migrate's `pending` jobs check `github.actor_id`,
so another actor's push or release starts nothing, and a tick, whose actor is the account
that last changed its cron line, runs only when that account is the owner.

## Database migrations

Keep exactly one Alembic head. The code expects the single head of
`services/api/migrations` (`alembic_head()` in `ge_api/db/schema_revision.py` reads
it from the scripts), and the worker refuses to start when the database is on a
different revision. A new migration also writes its revision to
`services/api/migrations/HEAD`; the failing test names the value, and two migration PRs
off one head conflict there.

When the owner account publishes a release whose commit carries a migration, or the
four-hourly tick names a `main` tip whose commit carries one, `migrate-database.yml`
upgrades the development database on its own, unless the `DEPLOY_PAUSED` variable is
`true`; a merge alone migrates nothing. Its `pending` job checks `github.actor_id` for
every event, a tick's being the account that last changed its cron line, so a release
published by anyone else waits for the
owner to dispatch the workflow or run it by hand. Its `database-migration-dev`
environment has a branch policy and no required reviewers, so no approval step
holds the run. To migrate by hand, run
`mise run migrate` through the migrator proxy, then `mise run migrate:status`
([runbook](okf/runbooks/approved-database-migrations.md)).

## Knowledge base (OKF)

`okf/` is the documentation, and the only place for it: architectures, ADRs, runbooks,
schemas, dataset specs, research and diagrams in the OKF v0.2 format. Plans and working
notes are not committed here. `okf/coverage-policy.json` maps source files
to the notes that cover them. A change that touches covered code updates those notes
in the same PR, and `make contracts` enforces this with `ge-okf impact` and
`ge-okf freshness`. The graph exports (`okf/graph.json`, `graph.jsonl`, `graph.graphml`,
`GRAPH_REPORT.md`) are git-ignored and never committed; the shared git hooks rebuild
them after every pull, merge, checkout, commit and rebase, and
`uv run ge-okf graph okf/ -o okf/ --format all` rebuilds them by hand. `--format html`
writes an interactive page that opens from disk. That file, `graph.html`, is ignored in
`okf/` and is not part of `all`. A dated copy is committed at
[`okf/diagrams/graph.html`](okf/diagrams/graph.html) and refreshed by hand with
`uv run ge-okf graph okf/ -o okf/diagrams --format html`.

Good starting points:

| Topic | Note |
| --- | --- |
| Submitting runs, run groups, retries | [run-submission](okf/architectures/run-submission.md) |
| How a trial's outcome is decided | [run-outcome-classification](okf/architectures/run-outcome-classification.md) |
| Harnesses, providers and credential channels | [harbor-harness-matrix](okf/architectures/harbor-harness-matrix.md) |
| Credential vault and identity | [oidc-byok-vaulting](okf/architectures/oidc-byok-vaulting.md) |
| Platform LiteLLM gateway | [platform-gateway](okf/architectures/platform-gateway.md), [Cloud Run runbook](okf/runbooks/platform-gateway-cloud-run.md) |
| Self-hosted model servers | [self-hosted-model-relay](okf/architectures/self-hosted-model-relay.md), [connect a server](okf/runbooks/connect-self-hosted-server.md) |
| GCP control plane and Cloud SQL | [gcp-control-plane](okf/architectures/gcp-control-plane.md) |
| Temporal and the job workflows | [temporal-orchestration](okf/architectures/temporal-orchestration.md), [worker-loop](okf/runbooks/worker-loop.md) |
| Dataset conversion and import | [dataset-loading-pipeline](okf/architectures/dataset-loading-pipeline.md), [benchmark onboarding](okf/runbooks/benchmark-onboarding.md) |
| Storage | [content-addressed-storage](okf/architectures/content-addressed-storage.md) |
| Web consoles | [ui-lab-consoles](okf/architectures/ui-lab-consoles.md) |
| Threat model | [security-threat-model](okf/architectures/security-threat-model.md) |

## Contributing

[CONTRIBUTING.md](CONTRIBUTING.md) covers access requests, environment variables,
WorkOS login, personal model credentials, optional Beast access and setup checks.
The coding and review rules are in [CLAUDE.md](CLAUDE.md).

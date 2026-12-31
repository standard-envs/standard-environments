# Standard Environments

[![standardenvs on PyPI](https://img.shields.io/pypi/v/standardenvs.svg)](https://pypi.org/project/standardenvs/)

**Evaluate and refine agentic workflows for any business outcome.**

Take a workflow, create or refine a skill from it, set it up to refine itself, build
evaluations from it, and benchmark it against other models and harnesses, or against
any open-source benchmark.

Every change is tied to the run evidence behind it and proven on evaluations built
from your own work before it ships, on cost and reliability as well as score.

Standard Environments is also a benchmark platform: a forkable catalog of open-source
benchmarks, evaluations built from your own apps and data, runs on your own keys
and subscriptions, and analysis that puts the cost next to the score and keeps
every transcript. Anyone can read the public results at
[standardenvs.com](https://standardenvs.com). Hosted runs live at
[dev.standardenvs.com](https://dev.standardenvs.com): when open sign-up is enabled,
sign in or create an account with Google or GitHub; while access is invite-only,
request access at [standardenvs.com/#access](https://standardenvs.com/#access).

## Install the `se` CLI

Use Python 3.12 or newer with [uv](https://docs.astral.sh/uv/).

```bash
uv tool install --upgrade standardenvs
se --help
```

See the [CLI reference](https://standardenvs.com/docs/cli/) for installation with
`pip`, authentication and task creation with Harbor.

## From workflow to benchmark

Today the loop runs as the Trace to Skill plugin for your coding agent, and it is
moving into the app.

1. **Take a workflow.** Your workflow (agent lanes, an agent team, a pipeline) saves
   each run's agent logs to a run folder. Any harness works. More than 70 are
   supported out of the box, including Claude Code, Codex, Antigravity, Grok and pi.
   On the Harnesses page you can browse a harness's original source when its project
   is cataloged on GitHub, and its Harbor adapter otherwise, and fork a GitHub
   original to push your version back to the platform. The two harnesses hosted on
   Hugging Face link to their upstream instead.
2. **Create or refine a skill.** Sessions become evidence packets, and your agent
   proposes a new skill in which every step cites real events. For skills, plugins
   and code the workflow already has, a planner reads the run's whole session tree
   (the lead and every seat under it) along with the run's tickets, review rounds and
   grades, and writes a plan for the workflow's own repository where every item cites
   the run evidence it rests on. It stops at the plan or builds it and opens a pull
   request. A new skill is tested against a baseline in paired trials, a person
   approves it, and it exports as a Claude Code or Codex plugin.
3. **Let it refine itself.** Saving a run sends an event, and the loop wakes on it;
   nothing polls. Lanes can be refined one by one, or grouped so that one master plan
   merges repeated findings and settles conflicting ones on the evidence. The loop
   refines its own runs too.
4. **Build evals.** A skill or plugin becomes a Harbor task. A builder agent creates
   it in a container, and it is kept only if it passes every check: `harbor lint`,
   `harbor check` against Harbor's quality rubric, doing nothing scores zero, the
   reference solution scores full marks, and `harbor analyze` finds no reward hacking.
   You choose the shape: a single-agent task, ordered steps, or a multi-agent
   coordination task. If the eval builder is too much at first, start from the
   `se` CLI: `se task ls` finds tasks that fit what you need, `se task fork` checks
   out a private copy, you change the data that goes in and comes out, `se run` runs
   it locally, and `se push` uploads it to your private tasks on the platform, ready
   to run there.
5. **Benchmark across models and harnesses.** Run those evaluations here across the
   models, harnesses and reasoning levels you are choosing between, your own
   harnesses included, and compare precision, recall, F1, cost and tokens on the same
   cases as the baseline. The evaluations are ordinary Harbor tasks you own, so they
   change as the business does: new data, harder cases, different judges.
6. **Benchmark on open-source benchmarks.** Do the same on any open-source benchmark
   in the catalog, or fork the tasks you need into a benchmark of your own.

## The platform

- **Fork open benchmarks.** Read how each task and grader is built, fork the tasks
  you need into a benchmark of your own, or let the benchmark builder propose them
  for what you want to measure.
- **Build your own evaluations.** Recreate a workflow with your apps, data, MCP tools
  and API replicas recorded from real traffic (HAR files).
- **Run on your own credentials.** Bring API keys, subscription logins or a local
  model server. On the cloud lane each trial gets two VMs: one for the agent, and a
  separate, network-isolated one that grades only the files the task declares.
- **Read results and traces.** Analyze boards compare run groups on the tasks they
  share, with reward, pass@k, cost, tokens and consistency, and an analysis agent
  reads the trajectories to find whether a miss came from the model, the
  instructions, the tools, the environment or the grader.
- **Split the cost with campaigns.** A campaign spreads one public benchmark across
  contributors, each running their share on their own keys.

A headline score rarely says which task was run, with which harness and tools, what
the agent did, or whether it holds on a second run. Two runs of one setup often
differ by more than two setups do. So every result here keeps its configuration
and trajectory, runs are repeated, and a task is checked before its results count.

## Where it is going

These are plans, not features yet:

- **The loop in the app.** Point the plugin at Standard Environments and the hosted
  service receives the traces and runs refinement and evaluations, with no local
  server to keep up.
- **An agent control plane.** Launch agent teams in sandboxes, refine them, build
  their evaluations, and stress-test them concurrently across harnesses and models,
  all from one place.
- **Your own models.** Reviewed outputs and corrected examples from repeated runs
  become training data for a team's own models, kept apart from the evaluation
  holdout, with the same benchmark rerun to show whether the trained model helps.
- **Knowledge bases.** Domain maps and documentation built from a team's documents
  and codebases.

## How it is built

**Built on Harbor.** [Harbor](https://harborframework.com/docs) runs and grades
every task. Standard Environments adds the catalog, the refinement loop, evaluation
building, analysis and the web app on top, and every task here is a standard Harbor
task.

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
| CLI | `cli/` | `se` (also installed as `ge`): a thin wrapper over `harbor` that runs locally, with the ge profile and the validity gate (`se task init/validate`, `se run`, `se grade`, `se doctor`, `se registry …`). Running and checking tasks (`se run`, `se grade`, `se task init/validate`, `se doctor`) does not touch the platform, though `se task validate` sends the task to a hosted model for a quality check unless you pass `--skip-quality`; `se auth`, `se task ls/pull/fork`, `se push`, `se harness pull/push`, `se skills push`, `se traces push`, `se mcp push/pull` and `se models refresh` reach the platform with your login. |
| CLI contracts | `packages/ge-cli-core/` | The task layout, validity gate and Harbor scoring contracts the CLI shares with the platform, so a task checked on a laptop and on the server is checked by one definition. |
| Core | `packages/ge-core/` | Shared contracts: ports, domain models, settings, and the local and cloud adapters. Application code imports protocols from `ge_core.ports`; `ge_core.adapters.factory` is the one wiring point. |
| Criteria | `packages/ge-criteria/` | Rewardkit-compatible `@criterion` functions that score spreadsheets, documents, databases and structured output. |
| OKF tooling | `packages/ge-okf/` | Validation, graph extraction and freshness checks for the knowledge base in `okf/`. |
| Cloud Run identity | `packages/ge-cloud-run-identity/` | Audience-bound Cloud Run identity tokens. |
| Plugins | `packages/plugins/` | In-app plugins, one folder each with its `plugin.toml`: benchmark builder, run analysis, Task QA, skill refinement and alert triage. `code-review/` and `open-code-review/` are the pull-request reviews this repository runs on itself. `workflow-refinement/` and `eval-creator/` are cards only: the refinement service runs them. |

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
  ge-cli-core/       contracts the CLI shares with the platform
  ge-criteria/       grading criteria
  ge-okf/            knowledge-base tooling
  ge-cloud-run-identity/
  plugins/           in-app plugins
cli/                 the `se` CLI
images/              container images: verifier, batch-runner, egress-sidecar,
                     gateway-runtime, litellm-proxy, control-plane, web,
                     plugin-run, review-runner, minimal
infra/               Terraform and ops: control-plane (Cloud SQL), main-vm,
                     gcpbatch, temporal, litellm, relay, zero, runner-builder,
                     db-dumps, cloud-sql-backups, beast, systemd units
okf/                 the documentation: architectures, ADRs, runbooks, schemas,
                     datasets, research, diagrams, and the generated graph
scripts/             repo tooling, including the pre-push classifier and
                     the review-receipt checker
```

## Documentation

`okf/` holds all of the documentation, in the OKF v0.2 format: architectures,
ADRs, runbooks, schemas, dataset specs, research and diagrams. An interactive map
of it is committed at [`okf/diagrams/graph.html`](okf/diagrams/graph.html) and
opens from disk. Good starting points:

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
| Releases and deploys | [main-vm runbook](okf/runbooks/main-vm.md), [ADR-0028](okf/adrs/adr-0028-deploys-ship-on-a-release.md) |

## Developing

[CONTRIBUTING.md](CONTRIBUTING.md) covers installing the tools, the backend modes
(including an isolated local database), running the stack, tests, the pre-push
gate, migrations and the documentation rules. The coding and review rules are in
[CLAUDE.md](CLAUDE.md). Installing needs read access to the Harbor fork until it
is public.

## License

[Apache License 2.0](LICENSE).

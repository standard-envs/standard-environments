---
type: index
title: "Open Knowledge Format (OKF v0.2) Knowledge Base"
description: "Graph-validated OKF foundation for selected general-environments architecture, operations, dataset, and research knowledge."
tags:
  - okf
  - knowledge-base
  - index
  - architecture
  - documentation
status: stable
sources: []
generated:
  by: "process:security-threat-model-index-sync"
  at: "2026-09-03T18:47:09-04:00"
verified:
  by: "claude/okf-graph-html"
  at: "2026-10-04T16:05:00Z"
  details: "Strategy section (2026-10-04): the index gains a Strategy domain linking the vision and plan and the workflow-to-model package, and the research list links the October 2026 sandbox pricing note. Earlier: HTML graph page (2026-10-03): the Diagrams section links the committed interactive graph page and gives the command that refreshes it. Earlier: Diagram redrawn (2026-10-03): the Diagrams entry gains one sentence on what the drawing shows. Earlier: Docs guard (2026-10-03): the opening paragraph names the gate test that fails on a tracked file under docs/. Docs folded into okf (2026-10-03): this index now says okf/ is the documentation (the docs/ tree was folded in and deleted), lists the three ADRs and seventeen other notes it had not linked, adds a Diagrams entry for okf/diagrams/, and drops its three docs/ sources. Earlier: Checksum runbook removed (2026-10-03): the runbook index drops the archipelago skills checksum entry; that note pinned plugin skills from another repository by laptop path and is deleted."
  method: "Skill2Env consolidation (2026-10-09): checked its existing index entry still targets the sole Skill2Env note and regenerated the dated HTML graph from this tree; the graph payload contains that note and no retired numbered Skill2Env node. Strict graph validation passes; no new browser graph-interaction check is claimed. Earlier: Aikido inventory (2026-10-05): checked only the new research link and its matching title; ge-graph validation with .notes as the external root passes. No whole-index re-verification is attested. Earlier: Strategy section (2026-10-04): checked the four new links resolve to notes whose frontmatter titles match the link text, and that ge-okf validate under the ge-graph strict profile passes with them. Earlier: HTML graph page (2026-10-03): the Diagrams entry for okf/diagrams/graph.html read against graph.py export_html and graph_viewer.html; the regenerated page was opened from disk offline and search, both filters and node details were exercised. Earlier: Diagram redrawn (2026-10-03): the Diagrams entry describes what the redrawn canvas covers; checked each topic named here is a section of okf/diagrams/ge-okf-architecture.excalidraw and that the rendered PNG was read at full size and in crops. Earlier: Docs guard (2026-10-03): read the added sentence against cli/tests/test_repo_tooling.py::test_no_file_is_tracked_under_docs, which failed with a probe file added under docs/ and passes without it. A review then showed the hook skipped docs-only pushes as metadata; read scripts/run_touched_tests.py (_is_metadata, touched_surfaces), which now sends a docs/ path to cli/tests, and test_pre_push_runs_the_tooling_suite_for_a_file_under_docs went red then green. Docs folded into okf (2026-10-03): listed every Markdown file under okf/ that has frontmatter (nested folders included) whose path the index body did not link and added each with its frontmatter title; a review found the first pass had missed okf/research/wheel-104d81c8-evidence/README.md, now linked, and the recheck lists none; Checked that ge-okf validate under the ge-graph strict profile passes with docs/ deleted (82 files, 0 errors, 0 warnings). Earlier: Checksum runbook removed (2026-10-03): checked that no other note, script or policy file links okf/runbooks/archipelago-checksum-validation.md and that validate and impact pass without it. Earlier: AWS Batch retired (2026-10-02): checked the index line against okf/architectures/aws-batch.md, now a deprecated tombstone. Earlier: automated-schema-and-graph-check"
  status: pass
stale_after: "2027-08-29T00:00:00Z"
related:
  - "okf/agents/README.md"
  - "okf/architectures/security-threat-model.md"
  - "okf/architectures/skill2env-authoring.md"
  - "okf/architectures/conversion-import-boundary.md"
  - "okf/architectures/two-vm-gcp-batch.md"
  - "okf/architectures/aws-batch.md"
  - "okf/architectures/run-outcome-classification.md"
  - "okf/architectures/harbor-harness-matrix.md"
  - "okf/architectures/muse-code-harness.md"
  - "okf/architectures/content-addressed-storage.md"
  - "okf/architectures/oidc-byok-vaulting.md"
  - "okf/architectures/auth-byok-run-security-spec.md"
  - "okf/architectures/auth-byok-user-flows.md"
  - "okf/runbooks/workos-auth-foundation.md"
  - "okf/architectures/temporal-orchestration.md"
  - "okf/architectures/ui-lab-consoles.md"
  - "okf/architectures/dataset-loading-pipeline.md"
  - "okf/adrs/adr-0001-conversion-import-boundary.md"
  - "okf/runbooks/benchmark-onboarding.md"
  - "okf/datasets/harbor-task-shape.md"
  - "okf/research/sandbox-providers-and-byok.md"
  - "okf/schemas/okf-frontmatter-v02.md"
  - "okf/strategy/vision-plan.md"
  - "okf/strategy/workflow-to-model-package.md"
  - "okf/research/sandbox-pricing-2026-10.md"
depends_on: []
implements: []
supersedes: []
covers:
  # Deleted with docs/ (2026-10-03); kept so a change at this path still maps here.
  - "docs/beast-wheel-validation.md"
  - "docs/benchmark-onboarding.md"
  - "docs/harbor-harness-provider-matrix.md"
---

# Open Knowledge Format (OKF v0.2) Knowledge Base

## Welcome to the Canonical Knowledge Base

This directory is the documentation for `general-environments`: architectures, decisions, runbooks, dataset specs, schemas, research and diagrams, validated as one graph. The former `docs/` tree was folded into it on 2026-10-03, so there is no second place to look. The pre-push gate fails when a file is tracked under `docs/` (`test_no_file_is_tracked_under_docs`).

Every concept document is a UTF-8 Markdown file adhering to the [OKF v0.2 Frontmatter Specification](schemas/okf-frontmatter-v02.md), with automated link resolution and graph verification.

## Internal authority and evidence

This is an internal engineering knowledge base. `.notes` is the owner's private
Obsidian notebook and remains an external companion; it is not public onboarding
material. Use current source to resolve implementation claims, dated run/deployment
records for operational claims, and ADRs for historical decisions. An automated
schema-check badge does not certify the prose or a deployed service.

Start with [OKF integrity and maintenance](architectures/knowledge-integrity.md),
[run submission](architectures/run-submission.md), and the
[freshness triage](research/okf-freshness-triage.md). Updated pages distinguish
implemented, deployed, runtime-proven, and planned behavior. Other pages may still
need the reconciliation explicitly recorded in the triage ledger.

## Knowledge Base Domains

### [Agents and harnesses](agents/README.md)

Benchmark-authored policies ported directly to Harbor, their source provenance,
task requirements, and [real-run qualification](agents/qualification-2026-09-10.md).

### 1. [Architectures](architectures/)
System blueprints, component topologies, and runtime data flows:
- [Standard Environments Threat Model](architectures/security-threat-model.md)
- [Skill2Env private task conversion](architectures/skill2env-authoring.md) — removed 2026-11-21 (tombstone; the guards on tasks it generated stay).
- [Conversion and Import Boundary Architecture](architectures/conversion-import-boundary.md)
- [Two-VM GCP Batch Execution Architecture](architectures/two-vm-gcp-batch.md)
- [AWS Batch Resilience Lane](architectures/aws-batch.md) — retired 2026-10-02 (tombstone).
- [Run Outcome Classification](architectures/run-outcome-classification.md) — how a trial's outcome is decided at ingest and partitioned by a run group.
- [Harbor Harness and Provider Matrix Architecture](architectures/harbor-harness-matrix.md)
- [Muse Code Harness: Credentials, Model List and Launch Options](architectures/muse-code-harness.md): credentials, the stored model list, launch options, tasks with skills and the unpinned install
- [Self-Hosted Model Relay Architecture](architectures/self-hosted-model-relay.md)
- [Content-Addressed Storage Architecture](architectures/content-addressed-storage.md)
- [OIDC and BYOK Credential Vaulting Architecture](architectures/oidc-byok-vaulting.md)
- [Auth and BYOK Security Specification](architectures/auth-byok-run-security-spec.md)
- [Auth and BYOK User Flows](architectures/auth-byok-user-flows.md)
- [WorkOS Authentication Foundation](runbooks/workos-auth-foundation.md)
- [Temporal Workflow Orchestration Architecture](architectures/temporal-orchestration.md)
- [UI Lab and Workbench Console Architecture](architectures/ui-lab-consoles.md)
- [Dataset Loading Pipeline Architecture](architectures/dataset-loading-pipeline.md)
- [Platform Gateway Architecture](architectures/platform-gateway.md)
- [Capacity Model](architectures/capacity-model.md)
- [GCP Control Plane Architecture](architectures/gcp-control-plane.md)
- [Network topology](architectures/network-topology.md): which private network each machine sits in, what it accepts and reaches, the deployed firewall rules, and why batch VMs take a public address
- [AWS EC2 Lane](architectures/aws-ec2-lane.md) — retired 2026-10-05 (tombstone).
- [Lane Contract](architectures/lane-contract.md) — what an execution lane must do; read before designing one.
- [Harbor Fork Chain: Pin, Wheels, Install and Proof Identity](architectures/harbor-fork-chain.md)
- [Harness Release Catalog](architectures/harness-release-catalog.md)
- [Per-Task Image Builds](architectures/per-task-image-builds.md)
- [Source Image Approval](architectures/source-image-approval.md)
- [Source-Build Networking](architectures/source-build-network.md)
- [Identity and BYOK Specification Review Ledger](architectures/auth-byok-spec-review.md)
- [Harness source library](architectures/harness-library.md)
- [Compute usage metering](architectures/compute-usage-metering.md)
- [Prepared task and trajectory reads](architectures/prepared-display-reads.md)
- [Zero Display Sync Pilot](architectures/zero-display-sync.md) — the Zero read replica that keeps display pages current.
- [Analyze board: stored statistics per leaderboard group](architectures/analyze-board.md)
- [Campaigns: a public benchmark run by a team](architectures/campaigns.md)
- [Task orgs: who may publish under an `org/name`](architectures/task-orgs.md)
- [Task QA conversations](architectures/task-qa.md)
- [Task QA comparison preparation](architectures/task-qa-comparisons.md)
- [Benchmark builder](architectures/benchmark-builder.md)
- [Benchmark builder evals](architectures/benchmark-builder-evals.md)
- [The run-analysis plugin (GE Analyze)](architectures/run-analysis-plugin.md)
- [The alert-triage plugin](architectures/alert-triage.md)
- [The run-analysis evals](architectures/run-analysis-evals.md)
- [The code-review plugin and its evals](architectures/code-review-plugin.md)
- [The Open Code Review evals](architectures/open-code-review-eval.md)
- [Repository sources through the GitHub App](architectures/repo-sources.md)
- [Repository imports: a repository's committed evals as tasks and a benchmark](architectures/repo-imports.md)
- [Prompt workspaces on repository benchmarks](architectures/prompt-workspaces.md)
- [Repository-declared human preference](architectures/repository-human-review.md)
- [Retained human review documents](architectures/human-review-artifacts.md)

### 2. [Architectural Decision Records (ADRs)](adrs/)
Immutable historical records of key engineering decisions:
- [ADR-0001: Separate Dataset Conversion from Harbor Import](adrs/adr-0001-conversion-import-boundary.md)
- [ADR-0002: Content-Addressed Storage and Immutable Task Bundles](adrs/adr-0002-content-addressed-task-store.md)
- [ADR-0003: Provider-Neutral Model Gateway and Credential Isolation](adrs/adr-0003-provider-neutral-model-gateway.md)
- [ADR-0004: Two-VM Isolated Execution Topology on GCP Batch](adrs/adr-0004-two-vm-isolated-execution.md)
- [ADR-0005: Temporal Workflow Engine for Long-Running Operations](adrs/adr-0005-temporal-workflow-orchestration.md)
- [ADR-0006: Self-Hosted Model Endpoints Reach the Platform Through a Platform-Owned Relay](adrs/adr-0006-self-hosted-endpoints-via-platform-relay.md)
- [ADR-0007: The Platform LiteLLM Gateway Runs on Cloud Run with a Cloud SQL Key Store](adrs/adr-0007-platform-gateway-on-cloud-run.md)
- [ADR-0008: Subscription Tokens in the Vault Are Refreshed by the Platform](adrs/adr-0008-platform-owned-subscription-refresh.md)
- [ADR-0009: Retries Preserve the Original Credential Identity](adrs/adr-0009-explicit-credential-retry.md)
- [ADR-0010: Invite-Only Access with a Dev Role, on One Hosted VM](adrs/adr-0010-invite-only-hosted-dev.md)
- [ADR-0011: Production on One Main VM, Released Through a Bucket](adrs/adr-0011-main-vm-hosting.md)
- [ADR-0012: Users' CLI Model Lists Are Listed on the Main VM and Stored](adrs/adr-0012-user-model-lists-on-main-vm.md)
- [ADR-0013: Self-Service CLI Keys Expire, Need OIDC and a Push-Capable Role](adrs/adr-0013-self-service-api-keys.md)
- [ADR-0014: Private Means Everyone in the Organization](adrs/adr-0014-private-means-organization.md)
- [ADR-0020: Accounts See What They Are Charged, Never Our Cost](adrs/adr-0020-accounts-see-charges-not-cost.md)
- [ADR-0021: The Alert-Triage Eval Is One Multi-Step Harbor Task Over Six Real Cases](adrs/adr-0021-alert-triage-eval-one-multi-step-task.md)
- [ADR-0022: The Alert-Triage Eval's Apps Are MCP Servers We Write](adrs/adr-0022-alert-triage-eval-apps-are-our-mcp-servers.md)
- [ADR-0023: The Alert-Triage Eval Is Graded From World State With Tiered Rubrics](adrs/adr-0023-alert-triage-eval-graded-from-world-state.md)
- [ADR-0024: Alert-Triage Seats Run Live and Talk Over Messaging, With No Needs-You Ending](adrs/adr-0024-alert-triage-seats-talk-over-messaging.md)
- [ADR-0025: The Alert-Triage Eval's Sandbox Comes From the Task's Sandbox Spec, on Linux](adrs/adr-0025-alert-triage-sandbox-from-the-task-spec.md)
- [ADR-0028: Production Deploys Ship on a GitHub Release, Not on Every Merge](adrs/adr-0028-deploys-ship-on-a-release.md)
- [ADR-0036: Open Self Sign-Up](adrs/adr-0036-open-self-signup.md)

### 3. [Runbooks](runbooks/)
Operational procedures, validation checklists, and execution workflows:
- [Runbook: Benchmark Onboarding onto GCP Batch](runbooks/benchmark-onboarding.md)
- [Runbook: Beast RewardKit Wheel Validation](runbooks/beast-wheel-validation.md)
- [Release the se CLI to PyPI](runbooks/cli-pypi-release.md)
- [Runbook: Task Execution through the Internal Worker Queue](runbooks/worker-loop.md)
- [Runbook: Agent Execution, LLM Judging, and Independent Ticket Review](runbooks/agent-and-review.md)
- [Runbook: Connect a Self-Hosted Model Server](runbooks/connect-self-hosted-server.md)
- [Runbook: Relay Operations](runbooks/relay-operations.md)
- [Runbook: Isolated Worktree Dev Stack for Real Trials](runbooks/isolated-worktree-dev-stack.md)
- [Runbook: Platform Gateway on Cloud Run](runbooks/platform-gateway-cloud-run.md)
- [Runbook: GE Development Database Cloud SQL Cutover](runbooks/cloud-sql-database-cutover.md)
- [Runbook: Main VM](runbooks/main-vm.md)
- [Runbook: Nightly Database Dumps](runbooks/nightly-database-dumps.md)
- [Runbook: Cloud SQL Migrations on Release](runbooks/approved-database-migrations.md)
- [Runbook: Controlled Taxonomy Rollout](runbooks/controlled-taxonomy-rollout.md)
- [Runbook: Dataset Image Readiness and Pre-Publish](runbooks/dataset-image-readiness.md)
- [Runbook: Local WorkOS Setup](runbooks/local-workos-setup.md)
- [Runbook: WorkOS Identity Lifecycle Preparation](runbooks/workos-identity-lifecycle.md)
- [Hosted Temporal Server](runbooks/temporal-server.md)
- [Temporal host outage, 2026-10-07](runbooks/temporal-host-outage-2026-10-07.md)
- [Worker rollback regression fixture](runbooks/worker-poll-order-test.md)
- [Runbook: Harbor Update](runbooks/harbor-update.md)
- [Pre-push reviews](runbooks/pre-push-reviews.md)
- [Human preference reviews from a repository](runbooks/repository-human-review.md)
- [Runbook: Aikido Findings](runbooks/aikido-findings.md)

### 4. [Datasets](datasets/)
Dataset taxonomy, task shapes, corpus inventories, and conversion adapters:
- [Canonical Harbor Task Shape Specification](datasets/harbor-task-shape.md)
- [Dataset Taxonomy and Publication Pipeline](datasets/dataset-taxonomy-publication.md)
- [Custom Benchmarks and One-Step Forks](datasets/custom-benchmarks.md)
- [Supported Benchmark Suites and Corpus Inventory](datasets/benchmark-suites.md)
- [APEX Benchmark Adapter and Conversion Specification](datasets/apex-adapter.md)

### 5. [Research](research/)
Empirical findings, provider evaluations, probe matrices, and audit records:
- [Research: Sandbox Providers, BYOK Vaulting, and Execution Topologies](research/sandbox-providers-and-byok.md)
- [Research: Task Artifacts to Composed Images Gap Matrix](research/ticket-133-task-artifact-gap-matrix.md)
- [Research: Run and Trial Metadata Inventory and Capture Design](research/ticket-143-metadata-capture.md)
- [Research: Local Model Endpoints and Hugging Face Probes](research/ticket-144-local-endpoint-hf-probes.md)
- [Research: Local Model Server Facts (LM Studio, Ollama, vLLM, LiteLLM)](research/local-model-server-facts.md)
- [Research: Relay and Tunnel Options for Self-Hosted Model Servers](research/relay-and-tunnel-options.md)
- [Research: S4 Acceptance Trials and Model-Agent Journey Verification](research/acceptance-trials.md)
- [Research: Milestone Ticket History and Monorepo Roadmap Reconciliation](research/milestone-ticket-history.md)
- [Harbor gateway route matrix (Ticket 152)](research/harbor-gateway-route-matrix.md)
- [LiteLLM 1.97.0 Runtime Route Inventory](research/litellm-runtime-route-inventory.md)
- [Reviewed Harbor wheel acceptance at 104d81c8](research/wheel-104d81c8-evidence/README.md)
- [Research: Sandbox and Cloud Compute Prices (October 2026)](research/sandbox-pricing-2026-10.md)
- [Prepared comparison read mechanism experiment (2026-10-20)](research/zero-comparison-2026-10-20.md)
- [RandomBench hardening (November 2026)](research/randombench-hardening-2026-11/README.md)

### 6. [Schemas](schemas/)
Formal JSON and TOML contracts, data models, and specification standards:
- [Schema: Harbor task.toml Specification](schemas/task-toml.md)
- [Schema: Harbor Dataset Manifest v1 Specification](schemas/harbor-dataset-manifest-v1.md)
- [Schema: CTRF and RewardKit Evaluation Results Specification](schemas/ctrf-test-results.md)
- [Schema: Agent Roster and Harness Interface Contract](schemas/agent-roster.md)
- [Schema: OKF v0.2 YAML Frontmatter Specification](schemas/okf-frontmatter-v02.md)
- [Schema: Graphify Structural Knowledge Graph Specification](schemas/graphify-knowledge-graph.md)

### 7. [Diagrams](diagrams/)
Drawings of the system, kept beside the notes they are drawn from:
- [Platform architecture](diagrams/ge-okf-architecture.png), rendered from its Excalidraw source [`ge-okf-architecture.excalidraw`](diagrams/ge-okf-architecture.excalidraw).
  It shows where each part runs, the dataset, submission, model-access and storage paths, the thirteen ADRs and the features added since 2026-10-03, with a caption on every component saying what it does (redrawn 2026-10-03, refreshed 2026-10-22 and 2026-11-02).
  The 2026-11-02 refresh adds the Pub/Sub job events that wake each workflow, the `ge-billing` Cloud Run job, the main VM's score and finish workers, and a features row for what landed after 2026-10-22.
  The 2026-11-11 refresh adds section 6, the network: the three private networks, each machine's address and what it accepts, the deployed firewall rules, and the idle Cloud NAT gateways. Render it with `--scale 1`; at the default scale the image is too large for the browser canvas and comes out blank.
  The 2026-11-26 refresh, read from the code and configuration at commit `701671e` and not from the live project, renames it Standard Environments and adds the GitHub review runners, the SE keys and call records on the gateway, the classify publish step, the job workflow's wait phase and admission checks, the vault's current providers and the graph's new counts; the features row drops Skill2Env, removed on 2026-11-21, and adds stored leaderboards, live page reads, the benchmark builder, fork updates and alert triage.
  The 2026-12-01 refresh, read from the code at commit `ea34a0a`, drops the retired `ec2` and `awsbatch` lanes from section 2 so `gcpbatch` reads as the one production lane, names every Pub/Sub source (adding the gateway's call records, the `alert-triage-gmail` trigger, the runner image build notices and the worker's build recovery hint), moves Zero to 1.12 with its newer reads, adds Beast's release healer and the live-page path (Postgres `NOTIFY`, the API's `LISTEN`, an SSE notice).
- [System overview](diagrams/ge-system-design.png), rendered from [`ge-system-design.excalidraw`](diagrams/ge-system-design.excalidraw), a one-screen map of every running component and who talks to whom, drawn 2026-12-01 from the code at commit `ea34a0a`: clients, the Cloudflare edge, the main VM, state (Cloud SQL, Zero, Temporal), storage, execution on GCP, Beast, and Pub/Sub drawn as the event bus that wakes the workers, with one trial's event path spelled out.
- [System design](diagrams/system-design.html), a single self-contained page for a reader new to the system, with six parts: the system map, the life of one run, why a score can be trusted, where it runs, who owns what, and what can reach what; open it from disk. It was checked against the code at commit `8151d33`, and the last part against the live project on 2026-11-11; on 2026-11-26 it was refreshed from the code and configuration at commit `701671e`, adding the review runners and the `se-landing` site and correcting the harness count, plugin hosts and gateway facts. Later that day its type moved onto the `DESIGN.md` ramp, with no text under 12px, and the map's boxes widened to fit; the map now draws at its full 1280px width and scrolls sideways in a narrower window, and the build box's group label dropped "off Google Cloud", which the legend already says. The page's column widened from 1180 to 1306px to hold the map, the map and the three tables became keyboard stops, muted text is a shade lighter, and the section eyebrows lost their capitals and grew to 14px. On 2026-12-01 its text dropped the Batch status sweep, removed on 2026-11-28, moved Zero to 1.12 and named the `alert-triage-gmail` topic and the two runner build topics among the job events, with the recovery topic carrying the worker's reconcile hint, and narrowed the reconcile to what it actually catches.
- [Improvement loop](diagrams/improvement-loop.png), rendered from [`improvement-loop.excalidraw`](diagrams/improvement-loop.excalidraw), drawn from [Analyze board](architectures/analyze-board.md), [Task QA](architectures/task-qa.md), [Task QA comparisons](architectures/task-qa-comparisons.md) and [prompt workspaces](architectures/prompt-workspaces.md).
  It maps each step of LangChain's hill climb to the GE part that does it and draws one lap as a cycle around `improvement_issues`, started when a person clicks Analyze.
  Each step of that lap is marked as run on production by 2026-11-02 or built but never run, beside the first production refinement's verdict and the row counts behind each mark.
  Two panels below the lap list where GE's loop differs from the deepagents loop (the verdict is not passed into the next refinement) and the four actions that would run a second lap on the parts already built.
  On 2026-11-26 it was redrawn from the code: a person's click replaces the watched-group trigger removed on 2026-11-21, run-analysis 0.21.0 files attempts only and reads no known issues, so the lap's issues and analyst verdicts come from reports before 0.21.0, a measured verdict still moves the issue it came from, the verdict panel uses the `comparison_verdicts` column names, and Apply to Prompts writes `prompt_workspace_files`. Its production figures are still those read on 2026-11-02.
- [Alert triage](diagrams/alert-triage.png), rendered from [`alert-triage.excalidraw`](diagrams/alert-triage.excalidraw), drawn from [the alert-triage plugin](architectures/alert-triage.md).
  It follows one alert from email to pull request across the trust boundary: the trusted steps hold every write credential, the agents work in a sandbox with one-hour read tokens, and only files cross back, which trusted code checks before acting on them.
- [Open Code Review evals](diagrams/open-code-review-eval.png), rendered from [`open-code-review-eval.excalidraw`](diagrams/open-code-review-eval.excalidraw), drawn from [the Open Code Review evals](architectures/open-code-review-eval.md).
  It follows one task from the private repository to a reward: who starts whom, how each step's setup runs `ocr review` up to that step's model call, OCR's own report, the grader, and what is proven so far.
- [Interactive knowledge graph](diagrams/graph.html), a dated page written by `uv run ge-okf graph okf/ -o okf/diagrams --format html`. Open it from disk: pan, zoom, search, filter by domain and relation, and click a node for its record and edges.
- [Project asset monitoring dashboard](diagrams/dashboard.json), the Cloud Monitoring config for CPU on the `ge-dev-*` VMs, CPU and memory on Cloud SQL, request rate, per-service p99 latency and job executions on Cloud Run, live and soft-deleted bytes per GCS bucket, and the Pub/Sub backlog. Batch VMs are left out because they are temporary. The GCS and job charts move hourly at most, so read them over a day or more.
  Check it with `gcloud monitoring dashboards create --project=general-envs-poc-20260824 --config-from-file=okf/diagrams/dashboard.json --validate-only`, which prints `Created` but saves nothing. It does not catch a metric name that does not exist, so open the dashboard after a change to confirm each chart draws.
  `create` adds a new dashboard on every run, so change the live one instead: read its current `etag` with `gcloud monitoring dashboards describe 679c67ea-0f5c-41f5-8b36-84eab97e995c --project=general-envs-poc-20260824 --format='value(etag)'`, add it to a copy of this file, and run `gcloud monitoring dashboards update 679c67ea-0f5c-41f5-8b36-84eab97e995c --project=general-envs-poc-20260824 --config-from-file=<copy>`.

### 8. [Strategy](strategy/)
What the platform is for and where it is going:
- [Standard Environments: Vision and Plan](strategy/vision-plan.md), with the market evidence in the research note above.
- [Workflow-to-Model Package](strategy/workflow-to-model-package.md), a proposed package for a business training an open model on one workflow.
- [GE Analyze implementation and real-run evidence](strategy/ge-analyze-implementation.md)
- [GE Analyze private-run arithmetic audit](strategy/ge-analyze-math-audit.md)

## Tooling & Validation

The OKF knowledge base is managed and verified using the repository's `ge-okf` toolchain:

```bash
# Validate portable OKF and the stricter GE graph profile independently
uv run ge-okf validate okf/ --profile okf-v0.2
uv run ge-okf validate okf/ --profile ge-graph --strict --external-root .notes

# Rebuild the knowledge graph by hand; the git hooks do it after a pull or checkout
uv run ge-okf graph okf/ -o okf/ --format all

# Run deterministic freshness audit
uv run ge-okf freshness okf/ --external-root .notes

# Require governed source changes to update a covering concept
uv run ge-okf impact okf/ --base origin/main --policy okf/coverage-policy.json

# Reject newly introduced findings; retain existing warnings in the report
uv run ge-okf freshness okf/ --no-strict --external-root .notes --base origin/main
```

The strict repository gate declares `.notes` as an external companion root because
that tracked symlink points to a separately managed local knowledge repository that
is intentionally absent from a portable checkout. References under that exact root
are excluded, but should be included separately if it is pertinant; missing repository-owned links 
continue to fail validation.

- [Aikido security findings, 2026-10-05](research/aikido-2026-10-05.md)
- [Aikido Node dependency findings, 2026-10-20](research/aikido-2026-10-20.md)
- [Aikido and Render security findings, 2026-10-23](research/aikido-2026-10-23.md)
- [LiteLLM 1.107.0 and HTTP2Shell checks, 2026-10-25](research/aikido-2026-10-25.md)

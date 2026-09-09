---
type: runbook
title: "Benchmark-native harness integration"
description: "Procedure for preserving upstream agent behavior while adapting and validating it through Harbor."
tags:
  - agents
  - harbor
  - benchmark-native
status: draft
sources:
  - resource: "okf/agents/catalog.json"
  - resource: "scripts/agents/inventory.py"
  - resource: "packages/ge-core/src/ge_core/benchmark_agents/archipelago_recovery.py"
  - resource: "packages/ge-core/src/ge_core/benchmark_agents/archipelago_delivery.py"
  - resource: "packages/ge-core/src/ge_core/harbor/native_launch.py"
  - resource: "packages/ge-core/src/ge_core/harbor/native_admission.py"
  - resource: "packages/ge-core/src/ge_core/harbor/native_task.py"
  - resource: "packages/ge-core/src/ge_core/harbor/harness_registry.py"
  - resource: "services/worker/src/ge_worker/native_launch.py"
  - resource: "services/api/src/ge_api/services/native_launches.py"
generated:
  by: "process:benchmark-native-harness-survey"
  at: "2026-09-09T19:02:45Z"
stale_after: "2026-12-09T19:02:45Z"
related:
  - "okf/agents/README.md"
  - "okf/agents/survey.md"
  - "okf/architectures/harbor-harness-matrix.md"
depends_on: []
implements: []
supersedes: []
covers:
  - "packages/ge-core/src/ge_core/benchmark_agents/**"
  - "packages/ge-core/src/ge_core/harbor/custom_agents.py"
  - "packages/ge-core/src/ge_core/harbor/native_launch.py"
  - "packages/ge-core/src/ge_core/harbor/native_admission.py"
  - "packages/ge-core/src/ge_core/harbor/native_task.py"
  - "packages/ge-core/tests/test_native_launch.py"
  - "packages/ge-core/tests/test_native_gateway.py"
  - "packages/ge-core/tests/test_native_admission.py"
  - "packages/ge-core/tests/test_native_task.py"
  - "packages/ge-core/src/ge_core/harbor_process.py"
  - "services/worker/src/ge_worker/native_launch.py"
  - "services/api/src/ge_api/services/native_launches.py"
---

# Benchmark-native harness integration

Use this runbook when adding an adapter, updating an upstream pin, changing an environment bridge or promoting a catalog record. Read the corresponding family page before choosing runtime boundaries.

## Establish reproducible provenance

1. Locate the original repository using acquisition metadata or its Git remote. Identify the agent entrypoint and distinguish its loop from environment runners, graders, bundled dependencies and configurations of existing agents.
2. Record a full commit SHA, license evidence and exact source entrypoints in [catalog.json](catalog.json). Compare the source to that immutable revision and record local modifications. A URL using `main` is discovery evidence only. Missing SHA or unresolved code reuse terms stays an explicit blocker.
3. Package upstream source and dependencies from immutable inputs. Preserve upstream notices and lockfiles; use an isolated runtime where requirements conflict with the worker. Runtime execution must not depend on workstation HDD paths.

This stage is complete when another worker can reproduce the inspected source and dependencies without the survey machine.

## Bind the task and agent lifecycle

Harbor owns environment creation, task timeout, cancellation, artifact collection and verification. A lightweight approved adapter imports or invokes the pinned upstream runtime, maps the task instruction and explicitly supported environment endpoints, and collects its result. The client selects a namespaced catalog identity; server-owned code resolves its approved import path.

Preserve prompts, tool names and descriptions, observation formats, loop budgets, truncation, summarization, planning, memory and stopping rules. Keep task-specific behavior in an explicit environment bridge. Single-request agents remain described as single-request agents. A benchmark association in the catalog is not a claim of universal task compatibility.

Resolve credentials from the selected platform route and pass only the required values to the isolated runtime. Preserve model wire protocol requirements: a Chat Completions endpoint alone does not establish Responses API support.

This stage is complete when deterministic fixtures demonstrate the same relevant decisions, tool calls and stopping behavior as the pinned source, and missing prerequisites produce actionable errors.

### Explicit compatibility policies

If interoperability requires changing model interaction, make the policy opt-in
and record it in native artifacts, Harbor metadata and normalized trajectories.
Never present those results as unchanged upstream behavior or inherit their
admission evidence into the default mode. Keep the pinned source unmodified.

Archipelago Loop/Truncated Tools currently offer
`tool_call_recovery=true` (`regenerate-invalid-tool-calls-v1`) on Chat Completions:
withhold the whole malformed response, ask the model to regenerate at most twice,
and execute no rejected sibling calls. Preserve raw rejected usage and account
for it in Harbor counters. Native token/cost budgets and non-default accounting
modes are incompatible because withheld responses bypass native accounting;
require gateway/outer runtime limits instead. Test default-mode parity,
mixed-batch non-execution, exhaustion, transport failure and cancellation against
the actual pinned loops before accepting a policy change.

For a console-answer benchmark converted to a file-based grader, configure
Archipelago's `final_answer_path` explicitly. It defaults to no file delivery.
The `native-final-answer-file-v1` policy preserves a nonempty agent-authored file;
otherwise it publishes the native final response after successful completion,
with source/path/hash evidence in native JSON, ATIF and Harbor metadata. This is
adapter output delivery, not a fabricated upstream tool action. Delivery failure
must retain native usage and fail at the boundary. A prose-only task's verifier
must also reject missing prose even when unrelated files changed. Do not apply
that prose-only guard to file-output tasks without checking their contract.

## Retain evidence and promote availability

### Trusted launch profiles

`ge_core.harbor.native_launch` defines frozen profile, evidence, record, registry
and request types. `resolve_native_launch(registry, request, now=...)` resolves
an exact harness/task archive/model/API-operation/lane/adapter/image pairing.
It returns a profile whose `agent_entry()` constructs fresh Harbor kwargs and
the approved import. This pure function performs no credential or job allocation.

Profile identity hashes canonical JSON, including upstream revision, canonical
task-tree digest and allowed non-secret kwargs. Evidence binds it to a retained trial
and result digest with recording/expiry timestamps. The loader rejects duplicate
records, mismatched evidence, mutable image tags and ambiguous JSON or known
route/credential override fields. Cloud profiles require registry image refs.
Expired/future evidence, source drift and ambiguous matches refuse resolution;
retries can require the original `profile_id` explicitly.

These contracts are server-owned data, not proof a browser or task author may
supply. Structural validation cannot establish that an artifact contains a real
successful integration, detect secrets hidden in arbitrary prompt prose, check
live image availability or qualify a gateway. Operators must audit retained
artifacts; later consumers must independently derive actual task/source/image
identities, resolve caller visibility and validate live routing and credentials.
The worker and API submission now consume these profiles; GUI task-aware
selection is not connected. No qualifying operator registry is installed and
all ten bindings remain unavailable in the global roster. Test fixtures grant
no permission outside their isolated test application.

### Source-bound gateway routing

The shared admission functions in `native_admission.py` combine exact profile
resolution with retained gateway proof. `freeze_native_agents` copies approved
native entries into a config and records ordered profile IDs under
`ge_native_launch`; `validate_frozen_native_agents` re-resolves those same IDs and
refuses changed model/import/kwargs/env or replacement profiles. The worker loads
`data_dir/registry/native-launches.json` and current gateway evidence after task
materialization, before resolving credentials or activating a gateway key.
It hashes the actual canonical task tree, including executable modes, against the
profile's required `task_tree_digest`; the cache directory name alone proves nothing.
It checks one owned task path, images, source, frozen entries and exact route model,
then strips the GE receipt only from the copy passed to Harbor. The saved config
retains it. Native cloud lanes, environment overrides and alternate agent keys
remain refused. Invalid profiles produce non-retryable `native_launch_invalid`.
The worker checks the durable `GatewayProtocol.OPENAI_COMPATIBLE` value
(`openai_compatible`), not the shorter source-audit protocol label `openai`.
Run-group replacement admission and native grader-only retry handling remain open.

The API dependency constructs `NativeTaskAdmission` from server settings, storage,
the current harness registry and the platform catalog service. After resolving
task visibility or draft ownership/revision, native preflight runs before
credential probes and sandbox resolution. Run groups check every canonical
selected task before the first child submission. The submission service repeats
admission and freezes the resulting profiles into the stored Harbor config.
Single-job agent retries revalidate the original receipt before credential
selection; removed proof cannot silently become a different profile.

Layered tasks use at most an 8 MiB manifest and 1 MiB per control file, with
manifest and file digest/size checks. Non-control world files are not downloaded
for admission. Legacy archives retain materialization-based inspection; the worker
still checks the actual whole tree before launch. Both forms reuse one strict
image parser. A native model must also remain available in the platform's fresh
OpenRouter catalog; old profile evidence cannot replace a current model listing.
These checks neither execute task code nor activate gateway keys.

`native_task_images(root)` independently reads the task-owned prebuilt main and
separate-verifier images, plus explicit Compose service overrides. It recognizes
Harbor's `PREBUILT_IMAGE_NAME` reference without shell expansion. Mutable images,
build-only services, unresolved image variables, external Compose includes/extends,
duplicate YAML keys and symlinked control inputs refuse. Other task shapes need
an explicit supported inspection path, not an assumed image list. This does not
probe whether Docker or a registry currently has the images, or inspect arbitrary
task scripts for nested container launches.

`load_native_launch_registry(path)` reads only an operator-selected registry:
absence returns an empty registry; malformed or incoherent data refuses. Task
authors and browsers cannot supply this path as authorization. Caller visibility,
stored-bundle identity and live credential/model/image checks remain required at
the consumer boundary. No fixture registry is installed as an admission seed.

The existing harness registry now projects all ten custom bindings after the
unchanged Harbor factory inventory. Each binding declares its `GatewayChannel`
and package-owned source inputs. The source fingerprint covers wrapper, runner,
shared helpers, installer/dependency inputs and the routing declaration. Reads
use the installed package, not the survey HDD or process working directory.

Snapshot cache reuse and native route planning compare those current inputs.
Missing custom source refuses that family without removing Harbor-native routes.
Bootstrap smoke plans only establish how to deliver scoped credentials; ordinary
plans additionally require retained evidence. Native evidence binds an exact model
and explicit Chat Completions/Responses operation; it does not inherit Harbor's
more general transport-proof model expansion. Old Harbor proof records still load.

Adapters capture source identity, upstream revision and declared operation before
execution, including cancelled runs. The native trial-result proof builder checks
these facts and the approved import against current bindings. These recorded
declarations do not independently prove what went over the wire: retained request
artifacts, gateway usage and task-specific integration qualification remain required.
Historical results without these facts are not rewritten or silently promoted.

### Qualifying runtime evidence

Collect native traces, normalized Harbor trajectory, provider usage, final answer and failure information. For planner or delegated agents, include component traces and total usage. Keep timeout, cancellation, model failure and task failure distinguishable. Artifacts must identify adapter revision, upstream revision, environment image/task revision and model route.

Run representative Harbor trials for every variant and declared initial environment/model pairing. Exercise multiple tools, tool failure, cancellation, limits and final-answer termination; add truncation, summarization, notebook/game transitions or desktop actions where relevant. Verify actual grader execution and inspect retained artifacts. A benchmark score alone cannot prove a correct integration.

Update the catalog evidence and status only when these checks pass. The launch registry must also verify compatibility, runtime availability and caller credentials. Deploying a catalog page does not promote an unproven adapter.

## Maintain the catalog

For the sampled APEX prose pairing, the
[preparation tool](../../scripts/agents/README.md) turns an explicitly
checksummed source task into a fresh local task, agent configuration and receipt.
It packages the already-tested output adaptation without editing the source
dataset. Its narrow contract checks deliberately reject other task shapes.
Build/runtime evidence and a representative trial are still required for every
new image or pairing; preparation does not change admission.

Rerun the read-only survey after adding source acquisitions:

```bash
python scripts/agents/inventory.py --data-root /path/to/datasets/data --arco-root /path/to/datasets/arco
```

Review the emitted JSON against [survey.json](survey.json); update dispositions and the semantic-review ledger deliberately. The command never edits the maintained catalog or source archives. New filename matches are candidates to inspect, not automatically new harnesses.

When source, catalog, registry or adapter code changes, update the corresponding OKF concept, run graph and freshness checks, and review change-impact coverage. Keep stale proof visible until replaced; do not automatically follow upstream branches.

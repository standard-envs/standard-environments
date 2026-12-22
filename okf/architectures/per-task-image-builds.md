---
type: architecture
title: "Per-Task Image Builds"
description: "How an on_demand task builds its own agent and verifier images on the execution host: the supported Compose and Dockerfile subset, admission, evidence and cleanup."
resource: "packages/ge-core/src/ge_core/harbor/image_sources.py"
tags:
  - architecture
  - source-builds
  - images
  - compose
timestamp: "2026-11-11T23:39:00Z"
status: draft
sources:
  - "packages/ge-core/src/ge_core/harbor/image_sources.py"
  - "packages/ge-core/src/ge_core/harbor/image_build.py"
  - "packages/ge-core/src/ge_core/gcp_batch/manifest.py"
  - "services/api/src/ge_api/services/dataset_images.py"
verified:
  - by: "claude/batch-graded-in-place"
    at: "2026-10-12T00:51:35Z"
    details: "Attestation only: gcpbatch grades a task Harbor cannot regrade in place (new job column, sandbox kwarg and handle schema 6) instead of refusing it. Nothing this note describes changes."
    method: "Attestation only: searched the body for [[steps]], multi-step, shared mode, environment_mode, sandbox columns, environment_kwargs, regrade, grader phase and schema heads; its body names no steps, verifier mode, sandbox kwarg, regrade or handle schema. Not re-read otherwise."
    status: pass
  - by: "claude/allowlist-build-registry"
    at: "2026-10-10T23:56:32Z"
    method: "Read the offline/allowlist sentence against TaskImageBuilder.__init__ (daemon and RUN policies) and BuildNetwork; the real split-port test and its control pass. The rest of the note was not re-read."
    details: "RUN egress kept narrow (2026-10-10): the sentence now says allowlist builds add the registry hosts for the daemon only, and RUN instructions keep the task's hosts on their own proxy port."
  - by: "claude/allowlist-build-registry"
    at: "2026-10-10T22:31:37Z"
    method: "Read the offline/allowlist sentence against TaskImageBuilder.__init__ and registry_fetch_policy; test_an_allowlist_without_registry_hosts_still_fetches_approved_bases fails before and passes after. The rest of the note was not re-read."
    details: "Allowlist registry fetches (2026-10-10): one sentence says allowlist recipes get the approved bases' registry transport hosts added to their own."
  - by: codex/skill2env-hosted-acceptance
    at: "2026-10-10T15:49:08.547085+00:00"
    method: "Attestation only: manifest.py adds the GE_BATCH_SECRET_VERSION environment-name constant; payload and PhaseManifest schemas are unchanged. Searched this note's body for secret, credential, manifest and environment variable, and read the matching passages. None names the Batch secret environment transport; source-build and gateway contracts are unchanged. No whole-note verification."
    status: pass
  - by: "claude/local-image-review-fixes"
    at: "2026-10-07T00:26:44Z"
    method: "Attestation only (local image platform review fixes, 2026-10-06): image_build.py gains one three-line comment in _dependency_platform and no behaviour; searched each note for --platform, per-stage and selector. per-task-image-builds.md's platform paragraph already states the intersection the comment sits in; the other notes name none of it. The bodies were not otherwise re-read. Earlier: Platform on a non-amd64 host (2026-10-05): read the new paragraph against image_build._dependency_platform and build_recipe; the unreadable-manifest, sibling-inheritance and two-platform paths each have a test in test_local_image_platform.py. Earlier: Latest #678 check: read this note and the image_sources.py delta; leading RUN flags are unquoted with the existing raw-word parser, without parsing the shell tail. The converter uses the same final-stage dependency closure. All 593 converter/image-source/task-build/source-network checks pass (16 Docker cases excluded). Earlier evidence and unread cleanup/rollout passages below retain their original scope. Moved from docs/implementation/per-task-image-builds.md (2026-10-03). Checked by search, not a full read: image_sources.py has POLICY on_demand, the Compose include, extends and profiles refusals, target and platform handling, heredoc-aware instruction parsing and the stage and image dependency-cycle refusals; dataset_images.py reports build_on_run; manifest.py carries source_build_protocol. The AWS Batch sentences were removed because that lane was retired on 2026-10-02. The cleanup-journal, evidence-file and acceptance passages were carried over without a re-read, which is why the status is draft."
    details: "Attestation only (local image platform review fixes, 2026-10-06): no note text changes; image_build.py changed only by a comment. Earlier: Platform on a non-amd64 host (2026-10-05): one paragraph on --platform for recipes whose registry base lacks the host platform. Earlier: Review fix (2026-10-03): covers the path this note had under docs/, so ge-okf impact maps a file re-created there to this note. Docs folded into okf (2026-10-03): the legacy page becomes this note, minus its AWS Batch sentences."
    status: pass
stale_after: "2027-03-30T00:00:00Z"
related:
  - "okf/architectures/source-image-approval.md"
  - "okf/architectures/source-build-network.md"
  - "okf/runbooks/dataset-image-readiness.md"
depends_on: []
covers:
  # This note's path before docs/ was folded in (2026-10-03); a file re-created there maps here.
  - "docs/implementation/per-task-image-builds.md"
implements: []
supersedes: []
---

# Per-Task Image Builds

Opted-in task bundles build their images on the selected GCP Batch execution host
(ticket GE-265; the AWS Batch lane this also covered was retired on 2026-10-02). Existing shared-image tasks retain their registry protocol.
Harbor still owns environment setup, trials, grading, and failure isolation.

## Dataset handoff

Start with `terminal-bench-2-verified` (89 tasks), then prioritize
`terminal-bench-4` (66 tasks). Sandboxes and Science follow afterward.
The dataset generator must put this explicit policy in each opted-in task:

```toml
[metadata.ge]
image_policy = "on_demand"
```

Package the complete agent context in `environment/` and the verifier context in
`tests/` (when separate), each with its Dockerfile. `image_sources.executed_build_roles`
treats `tests/` as a build role only when Harbor uses it as a separate verifier: for
single-step tasks when `task_layout.step_verifier_separate` holds, and for multi-step
tasks only when at least one separate step lacks its own `steps/<name>/tests`
definition (`Dockerfile`, `docker-compose.yaml`, or `docker_image`) and falls back to
`tests/`; shared-verifier tasks ignore `tests/Dockerfile` and `tests/docker-compose.yaml`
in both `image_sources._inspect_image_sources` and `sandbox._compose_pull_policies`.
Keep existing task-local `docker_image` aliases:
the corresponding recipe produces that alias logically, and another recipe can
reference it in `FROM` or `COPY --from`. Runtime tags are unique to each build.
So Batch sizing counts an on-demand verifier that names a `docker_image` as built, and
reads the policy value from `ge_cli_core.task_layout`, which `image_sources.POLICY` re-exports.
The grader rebuilds its dependency closure from source on its own VM; agent images
are never transferred between phases. Source bundles and their digests are unchanged
by execution.

Compose supports self-contained `docker-compose.yaml` service builds with local
`context`, `dockerfile`, explicit `args`, and `target`, plus service `platform`.
Dependency discovery follows the selected target (or final stage) and its ancestors,
including `COPY --from` after other options and `RUN --mount` sources. Heredoc
bodies are literal content, so embedded `FROM` text does not alter the dependency
graph. Explicit image declarations must be nonempty strings; build argument names
must be strings and values must be explicit scalars. Global build arguments are supported
with one declaration per `ARG` instruction. Platform values must be resolved,
nonempty strings. An image-only consumer requesting a platform requires its local
alias producer to declare a compatible platform; both may omit it to use the host
default. Contexts, Dockerfiles, and their symlinks must remain inside the
recipe's role directory; agent dependencies cannot consume verifier recipes.
Behind a build proxy the builder builds a copy of each recipe in which every stage
(`image_sources.with_stage_arg`, which skips heredoc text) defaults the proxy variables of tools that
ignore `HTTP(S)_PROXY` to private `GE_BUILD_PROXY_<NAME>` build arguments: `JAVA_TOOL_OPTIONS` (Maven,
Gradle, sbt), `NODE_USE_ENV_PROXY` (corepack's fetch), `YARN_HTTP(S)_PROXY` (Yarn 2+) and
`NPM_CONFIG_UPDATE_NOTIFIER=false` (npm 10's update check hangs behind the proxy); the task's own
files and their digests are unchanged. The default fills only an unset name: the build never passes the
real names, so a stage's own `ARG` or `ENV`, a global `ARG` the stage redeclares and a Compose build arg
each keep their value by Docker's ARG scoping.
Other build options, Compose includes/extends/profiles, escaping contexts, duplicate output
aliases, and dependency cycles are refused instead of silently changing behavior.
Image-only services that reference a task-produced alias use the same freshly built
image as its producer. A verifier role that only consumes an agent alias still
rebuilds that agent recipe on the verifier VM. Other image-only services retain
their normal registry mapping requirements.
RUN mount flags are unquoted before dependency discovery; shell commands and heredoc
bodies remain unparsed. External Dockerfile bases are pulled as declared; an existing
platform mapping, when available, binds the base to its published registry digest.
For offline recipes, only approved immutable bases use the registry transport network;
RUN instructions retain their offline policy. In allowlist builds the daemon gets those
transport hosts added to the task's, so an approved base is fetched in either mode, while
RUN instructions keep only the task's hosts on their own proxy port.

The policy does not fix a non-rebuilding recipe. Missing source dependencies and
build failures remain errors, never a fallback to an archived image or a zero score.

## Admission and execution

`runtime_image_policy` indexes the immutable policy. Existing indexed shared-image
inventories remain readable without opening their source bundles. On-demand image
readiness validates packaged source, reports `build_on_run`, and excludes those
outputs from image publishing.
Individual and grouped cloud submissions use source
requirements rather than stale image aliases from the flattened runtime index.

Each Harbor environment owns a digest-pinned BuildKit container, unique image tags,
and temporary local OCI layouts for dependency handoff. Only a recipe another recipe in
the same build reads `FROM` (or `COPY --from`) is written as a layout; every recipe is
loaded into the Docker daemon (`--output type=docker`). Once a role's images are in the
daemon, `TaskImageBuilder.release_build_store` removes the BuildKit container, the build
network and the layouts in a task started as the build returns, so the removal does not
spend the start deadline; cleanup waits for it, and the images stay until cleanup.
A removal that fails is recorded as `release_deferred` and finished by cleanup.
Each of the builder's store, the daemon and a layout holds the whole image, bases
included. Measured on beast (2026-12-20, a cybench fork FROM `cybench/cybench`, 19.08 GiB
compressed): the BuildKit store and the daemon each held 51.7 GiB, so the build peaked
at 103 GiB and the trial then held 52 GiB. Before layouts were limited, the environment
build added a 19.1 GiB layout and held all three copies through the trial, and the
verifier's rebuild wrote 38 GiB of layouts. A task whose build network is
`mode = "none"` skips the BuildKit container and the layouts: it builds on the daemon's
`default` builder, which writes the one copy straight into the daemon (the same cybench
build peaked at 51.98 GiB that way), and a verifier recipe reads its sibling by tag
([ADR-0071](../adrs/adr-0071-offline-task-builds-on-dockers-builder.md)). The BuildKit
container honors the Harbor environment CPU/memory limits; the default builder does not.
Both honor the build timeout. Only Docker client settings
are passed to build commands; agent and judge environment credentials are not passed.
No image push, cache export to a cloud service, or boot-image baking is involved.
Before its network starts, a build moves any mirrored base with a compressed layer over
`MIRROR_LAYER_LIMIT` back to its approved reference ([source image approval](source-image-approval.md)).

On a host that is not `linux/amd64`, a recipe whose approved registry base has no
native platform is built with `--platform` set to a manifest platform the builder
can run (`image_build._dependency_platform`, from `buildx imagetools inspect`),
logged as emulation. The platforms of every base (an index's entries, a single
image's config, and the platform each earlier sibling recipe was built for, native
or not) are intersected: a host-native common platform adds no flag, no common
platform or an unrunnable one fails the build by name, and an unreadable manifest
leaves BuildKit's own choice. amd64 hosts make no lookup.

`image_sources.dockerfile_stage_platforms` returns each `FROM` stage's zero-based
index, optional alias, expanded source and stated platform. It expands `$NAME`
and `${NAME}` with the same global arguments as `dockerfile_dependencies`.
Unresolved references stay in the source. A missing, unresolved or malformed
`--platform` yields `None`. Platforms must have the form `os/arch` or
`os/arch/variant`, with each part matching `[a-z0-9_.-]+`.

The caller can supply `build_platform` and `target_platform` in that format.
Each sets its own automatic arguments (`BUILDPLATFORM`, `BUILDOS`, `BUILDARCH`,
`BUILDVARIANT` and their `TARGET` counterparts). An omitted variant is empty.
An `args` value for an automatic name overrides that name alone, even without
a declaration. For example, overriding `TARGETPLATFORM` leaves `TARGETARCH`
unchanged. A global Dockerfile default can replace an automatic value unless
`args` overrides that name. The parser uses the shared image work budget.
It does not select a build platform or calculate charges.

A final Compose overlay selects the freshly built images with pulling disabled.
Harbor executes the original services and tests. Build output and image IDs are
recorded in each trial's `image-build-environment.jsonl` or `image-build-tests.jsonl`.
Credential-shaped values are scrubbed from this evidence.

If Docker receives only part of a layer, the failure message gives the received
and expected byte counts. The runner checks the saved output tail for a failed
`buildx build`. The `importing to docker` step and its short read must share
a step number, and the error summary must name that import. The runner raises
`TaskImageBuildSetupError` and leaves retries to the
[run policy](run-outcome-classification.md#per-task-source-builds-ge-265).
Exit 130 or an unexpected EOF alone cannot trigger this rule.

Each recipe's `buildx build` command row adds `builder`, `recipe` and
`pull_candidates`. Recipes share a builder name. Step numbers belong to one
command. Before trimming output to the last 1 MiB, the driver scans complete
plain progress lines for a full SHA-256 digest and a current/total size pair.
Each step and digest keeps the first occurrence of each observation in order.
`zero` means a zero offset, `ingest` a positive offset and `commit` a blob
status ending in `done`. Extraction, `CACHED` and vertex `DONE` add no observation.
A failed command can still leave candidates.

A `remote` hint requires the displayed repository and pin to match the
recipe's approved source for the context, stage or syntax frontend.
Without a stage label, a `FROM` header must match exactly one unnamed stage
by repository and pin. A printed platform excludes stages with a different
declared platform. Two identical unnamed stages still count as two matches.
A context can suggest a platform when its stage selectors agree. A stage
can supply a declared or displayed platform. A frontend uses the host
platform if the builder has learned it during dependency selection.
A sibling context's `OCI load from client` identifies a `local_oci` hint.
Conflicting source hints leave the source `unknown`. Missing reference and
platform hints are null. Each candidate records `delivery` as `unknown`,
even after a commit. An empty list gives no evidence of a cache hit.

Cleanup removes only this builder, its local cache, runtime images, and OCI layouts, whichever the release after the build left.
A private journal outside uploaded job output lets the VM runner retry cleanup after
Harbor exits or is interrupted. Failed cleanup is surfaced alongside the original failure or cancellation; build
timeouts retain the non-retryable task-build classification. Host termination is the
backstop for a VM/runner failure. Never use a global Docker prune for this feature.

## Deployment and acceptance

Apply the task-policy migration before launching opted-in tasks. `PhaseManifest.source_build_protocol` changes the existing
manifest compatibility hash, so old runner images cannot silently accept the new
execution contract. Keep existing provider enablement and estate gates in force.

Before resuming image publication or grouped source-build admission, complete the
[required forced runtime backfill](../runbooks/worker-loop.md#required-upgrade-backfill).
Older fully indexed bundles can already declare `on_demand`; the automatic worker
sweep does not revisit them. The forced pass replaces their stale alias inventory
and derives the new policy. No production backfill is performed by migration.

1. Import the dataset lane's self-contained Terminal Bench 2 bundles and regenerated
   admission evidence. `ge-ingest dataset-images plan` / `verify` should report
   `build_on_run` for their recipes without publishing task images.
2. Run one lightweight task to a scored result on each enabled cloud lane.
3. Validate Terminal Bench 4 packaging and run a small representative sample next.
4. Retain task receipts, scored results, failure classifications, and cleanup evidence.
   Do not mark live acceptance complete from mocked provider tests or local Docker runs.

Focused verification (STA-107 deleted `services/api/tests/test_on_demand_images.py`):

```sh
uv run pytest -c pyproject.toml packages/ge-core/tests/test_image_sources.py packages/ge-core/tests/test_task_image_build.py
uv run pytest -c pyproject.toml packages/ge-core/tests/test_task_image_build.py -m docker
```

The Docker suite includes a real Harbor job where one task builds and scores while
another task's Dockerfile fails. Cloud benchmark acceptance still requires the
packaged dataset handoff and compatible deployed runner images.

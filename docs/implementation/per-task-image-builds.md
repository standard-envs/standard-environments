# Per-task image builds (GE-265)

Opted-in task bundles build their images on the selected GCP Batch or AWS Batch
execution host. Existing shared-image tasks retain their registry protocol.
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
`tests/`, each with its Dockerfile. Keep existing task-local `docker_image` aliases:
the corresponding recipe produces that alias logically, and another recipe can
reference it in `FROM` or `COPY --from`. Runtime tags are unique to each build.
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
Other build options, Compose includes/extends/profiles, escaping contexts, duplicate output
aliases, and dependency cycles are refused instead of silently changing behavior.
Image-only services that reference a task-produced alias use the same freshly built
image as its producer. A verifier role that only consumes an agent alias still
rebuilds that agent recipe on the verifier VM. Other image-only services retain
their normal registry mapping requirements.
External Dockerfile bases are pulled as declared; an existing platform mapping,
when available, binds the base to its published registry digest.

The policy does not fix a non-rebuilding recipe. Missing source dependencies and
build failures remain errors, never a fallback to an archived image or a zero score.

## Admission and execution

`runtime_image_policy` indexes the immutable policy. Existing indexed shared-image
inventories remain readable without opening their source bundles. On-demand image
readiness validates packaged source, reports `build_on_run`, and excludes those
outputs from image publishing. AWS disk sizing includes recorded external source-base image sizes.
Individual and grouped cloud submissions use source
requirements rather than stale image aliases from the flattened runtime index.

Each Harbor environment owns a digest-pinned BuildKit container, unique image tags,
and temporary local OCI layouts for dependency handoff. The builder honors the
Harbor environment CPU/memory limits and build timeout. Only Docker client settings
are passed to build commands; agent and judge environment credentials are not passed.
No image push, cache export to a cloud service, or boot-image baking is involved.

A final Compose overlay selects the freshly built images with pulling disabled.
Harbor executes the original services and tests. Build output and image IDs are
recorded in each trial's `image-build-environment.jsonl` or `image-build-tests.jsonl`.
Credential-shaped values are scrubbed from this evidence.

Cleanup removes only this builder, its local cache, runtime images, and OCI layouts.
A private journal outside uploaded job output lets the VM runner retry cleanup after
Harbor exits or is interrupted. Failed cleanup is surfaced alongside the original failure or cancellation; build
timeouts retain the non-retryable task-build classification. Host termination is the
backstop for a VM/runner failure. Never use a global Docker prune for this feature.

## Deployment and acceptance

Apply the task-policy migration and rebuild both cloud runner variants before
launching opted-in tasks. `PhaseManifest.source_build_protocol` changes the existing
manifest compatibility hash, so old runner images cannot silently accept the new
execution contract. Keep existing provider enablement and estate gates in force.

Before resuming image publication or grouped source-build admission, complete the
[required forced runtime backfill](../../okf/runbooks/worker-loop.md#required-upgrade-backfill).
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

Focused verification:

```sh
GE_API_TEST_DATABASE_URL=postgresql+asyncpg://ge:ge@localhost:5432/ge_test_265 \
  uv run pytest -c pyproject.toml services/api/tests/test_on_demand_images.py \
  packages/ge-core/tests/test_image_sources.py packages/ge-core/tests/test_task_image_build.py
uv run pytest -c pyproject.toml packages/ge-core/tests/test_task_image_build.py -m docker
```

The Docker suite includes a real Harbor job where one task builds and scores while
another task's Dockerfile fails. Cloud benchmark acceptance still requires the
packaged dataset handoff and compatible deployed runner images.

---
type: runbook
title: "Runbook: Dataset Image Readiness and Pre-Publish"
description: "How to verify a dataset's container images are live in the registry, publish them, and how the submit-time gate handles a run whose images are missing: refused for a non-admin or any other reason, held PENDING on the publish it starts for an admin (422)."
resource: "services/api/src/ge_api/services/dataset_images.py"
tags:
  - runbook
  - gcp-batch
  - dataset-images
  - registry
  - pre-publish
  - verification
timestamp: "2026-10-12T13:56:04.749368+00:00"
status: stable
covers:
  - "infra/control-plane/dev/protected_evidence.tf"
sources:
  - "services/api/src/ge_api/services/cli_evidence_storage.py"
  - "services/api/src/ge_api/settings.py"
  - "services/api/src/ge_api/services/sandbox.py"
  - "services/api/src/ge_api/services/image_bindings.py"
  - "services/api/src/ge_api/cli.py"
  - "packages/ge-core/src/ge_core/harbor/source_approval.py"
  - "packages/ge-core/src/ge_core/harbor/image_build.py"
  - "packages/ge-core/src/ge_core/harbor/image_sources.py"
  - "packages/ge-core/src/ge_core/harbor/source_environment.py"
verified:
  by: "claude/docker-auto-publish"
  at: "2026-10-12T13:56:04Z"
  details: "Docker auto-publish (2026-10-12): a paragraph says the Docker lane starts the dataset publish and holds the job like gcpbatch, what the held row keeps, and which refusals stay. Earlier: Attestation only (task storage unreachable, 2026-10-12): sandbox.py adds TaskStorageUnreachable at admission; the registry fail-open check is unchanged. Earlier: RUN egress kept narrow (2026-10-10): the build_network sentence says the added registry hosts are for the daemon only. Earlier: Allowlist registry fetches (2026-10-10): the build_network sentence says allowed_hosts lists package hosts and the builder adds the approved bases' registry hosts. Earlier: Attestation only (repo sources, 2026-10-10): settings.py adds the GE_API_GITHUB_APP_* fields and their PEM unescape; nothing this note describes changed. Earlier: Attestation only (local image platform review fixes, 2026-10-06): no note text changes; image_build.py changed only by a comment. Earlier: EC2 lane retired (2026-10-05): the 2026-10-02 principal-decision paragraph drops the sentence about ec2's central-only pins. Earlier: Docs folded into okf (2026-10-03): the source image approval and source-build networking links now point at the OKF notes those pages became (okf/architectures/source-image-approval.md, source-build-network.md). No other text changed. The per-task source builds section links okf/architectures/per-task-image-builds.md in place of docs/implementation/per-task-image-builds.md. Earlier: Catalog directory lookup (2026-10-03): the Commands section says how a task org's catalog directory is found and which orgs are refused as ambiguous. Earlier: OKF sweep (2026-10-02): read the image-publish hold paragraphs and the smoke-run step against services/worker/src/ge_worker/service.py (_check_image_publish, PREPARE_STEPS), phases.py, services/api/src/ge_api/services/jobs.py (pending_publish_hold), temporal_control.py (poll_images, start_images) and packages/ge-core/src/ge_core/runner_contract.py. Earlier: Attestation only (stored CLI lists, cleanup, 2026-10-02): this layer removes the in-process CLI catalogs, the darwin CLI rows, mise clis and the cli:* capabilities, and bakes each listing CLI's newest release into the control-plane image; cli.py stops passing cli_home_root; readiness is unchanged. OKF sweep (2026-10-02): the held-job restart text now names _check_image_publish and start_images with no stored run id; the replacement-job hold copies only wait_reason and last_error; the cloud smoke step says readiness reports runner_image_behind_contract instead of deploying runner images. The prepare-step claim was traced and kept."
  method: "Read the paragraph against _docker_images_from and resolve_run_group_sandboxes in sandbox.py, the ImagePublishPending environment handling in routers/jobs.py and run_groups.py, and the held-row skip in _check_image_publish; the new sandbox, run-group and worker tests pass. The rest of the note was not re-read. Earlier: Searched the body for unreachable and admission; the hits are the registry liveness fail-open, which the change does not touch. Earlier: Read that sentence against TaskImageBuilder.__init__ and BuildNetwork; not re-read otherwise. Earlier: Read that sentence against TaskImageBuilder.__init__ and registry_fetch_policy; searched the rest for build_network and allowlist (no other hit). Not re-read otherwise. Earlier: Repo sources (2026-10-10): searched the body for the schema head, GitHub App settings, requestErrorDetail, private-cache paths and route lists; no claim names what changed. Not re-read otherwise. Earlier: Attestation only (local image platform review fixes, 2026-10-06): image_build.py gains one three-line comment in _dependency_platform and no behaviour; searched each note for --platform, per-stage and selector. per-task-image-builds.md's platform paragraph already states the intersection the comment sits in; the other notes name none of it. The bodies were not otherwise re-read. Earlier: EC2 lane retired (2026-10-05): read against sandbox._require_stageable, which now checks a digest pin for the Docker lane only. Earlier: Docs folded into okf (2026-10-03): attestation only for the rest of the body. Checked that ge-okf validate under the ge-graph strict profile passes with docs/ deleted (82 files, 0 errors, 0 warnings). The validator resolves the new inline links. Earlier: Catalog directory lookup (2026-10-03): new paragraph under Commands read against dataset_images.dataset_dir_for and checked on this box's database: 206 of 209 task orgs resolve to an existing catalog directory (177 before), three are ambiguous. Earlier: Local Docker public digests (2026-10-02): extended the 2026-09-28 principal decision paragraph to the local Docker lane; read against sandbox._docker_images_from and local_image_staging. Earlier: Bridge-safe task Compose (PR 659, 2026-10-03): the Compose-after-readiness section says publish and import refuse an unrunnable task as task_compose_refused and names the allowed bridge forms; read against bundles.parse_bundle and harbor_dataset_import.py. Re-read after merging the PR 662 sweep."
  status: pass
stale_after: "2027-09-05"
related:
  - "okf/runbooks/benchmark-onboarding.md"
  - "okf/architectures/two-vm-gcp-batch.md"
---

# Runbook: Dataset Image Readiness and Pre-Publish

## Why this exists

For shared-image tasks, a Batch VM runs a task by pulling that task's container images (`<ds>-env`,
`<ds>-grader`, any prebuilt/verifier image) from Artifact Registry by digest.
If an image is not published, the run cannot pull it. Before 179 the submit-time
pre-flight trusted an `environment_images` **database row**, not the live
registry, so a **stale row** (the row exists but its digest was deleted or
garbage-collected) passed the check and the trial died mid-run as
`environment_image_unavailable`. That was the second half of the hil-bench
zero-success batch.

## The readiness model

A shared-image reference is **ready** only when its image is **live in the registry right
now** -- exactly the state `ge-ingest dataset-images plan` calls `mapped`. A
database row alone is not readiness. "Ready to run any dataset, anytime" means
every shared-image reference is `mapped`; opted-in source outputs use
`build_on_run` as described below.

Every `environment_images` row is written by one function, `record_image` in
`services/images.py` (484): ingest, the contract recorder and the publish path all
call it. It inserts on first sight of `(reference, digest)` with an insert that yields to a
concurrent writer on the unique key and reads back the row that won, and on a match a verified
registry resolution promotes the row (sets `registry_host`, the registry repository
and `digest_source=registry_digest`), replacing a host that was only parsed from the
name; a publish replaces the coordinates outright. Blanks are filled, nothing is
demoted, and `image_origin` never changes. Ingest and publish reuse an existing row
whatever origin they name; only a caller that asks (`reject_other_origin`, the
contract recorder) is refused, before any write, when its origin differs. The case that forced this: on a containerd image store ingest resolves a
local build to the very manifest digest the push later reports, so the publish landed on
the local-only row and, before 484, only re-dated it; `registry_image_map` then kept
refusing an image the registry had.

## Commands

Run these from a checkout with the catalog + registry reachable (the same
environment the build host uses). `<ds>` is the task org, e.g. `apex-accounting`,
or a catalog name such as `apex/apex-accounting`.

The org's catalog directory (`portfolio.toml`, Dockerfiles) is resolved by
`dataset_images.dataset_dir_for` through active definitions joined to an
admin-published canonical dataset and its pinned task membership in that org.
Among these proven associations, an exact or `/<org>` catalog name takes
precedence; otherwise the imported catalog ids supply the roots. Without an
association, the fallback directory is the org name. More than one root is
refused with `catalog_dataset_ambiguous`; one publish reads one directory.
The post-publication workflow may name a slash-qualified catalog id directly,
but it still needs an exact canonical publication with pinned task membership.

Which stored tasks the inventory reads depends on the selector
(`dataset_images._stored_task_scope`). A catalog name reads the members of its
current publication (`is_current`), each matched on the task id and digest the
publication pinned. A pinned member stays in even once superseded. Left out are
the newer version that supersedes it, an older revision's members and another
catalog in the same org. Portfolio entries are not scoped: a catalog name drops
only its own members' source-build aliases from `portfolio.toml`. A bare org
reads every stored task in the org, across all of its catalogs. Held jobs and `--all` select by org.
Plan, verify, the inventory activity and the known-dataset check all use this
scope, as does the stored-task check when the catalog directory is missing.

An org with stored tasks and no registered catalog may have no org directory;
inventory then uses the stored task references without a portfolio. A missing
registered catalog directory still fails inventory.
Automatic host-image inspection, push and build require exactly one active catalog
association matching the planned directory, rechecked when applying the plan.
An active definition or matching name alone grants no host authority. Before
canonical import, automatic publication remains registry-only, including under
`force`; this also applies to name-only CLI requests. The canonical publish
workflow imports and verifies tasks before starting image publication.
One readiness planning pass checks this association once for its image list;
standalone plans check independently, and apply still rechecks before host publication.
This proves an admin-created catalog association, not each image's provenance or
approval of the current catalog revision.
Uncataloged or mismatched datasets remain registry-only even with `force`: a live
mapping or existing central-registry tag can be used or recorded; otherwise the
publisher refuses with `image_unbuildable`. Both launch lanes and the CLI use this
boundary. `scripts/push_task_image.py` remains an explicit operator-directed path.
A repository digest alias and its registry target must each carry a valid digest,
and the two may differ. A publish records a new row for a pin only when the
registry manifest matches it exactly; a pin with no row stays with Docker at
runtime. Unverified digest aliases cannot trigger a host build or push, even under
`force`. Bare `sha256:` image-ID aliases retain their separate behavior.

- **verify** -- read-only readiness. Prints one `<ds>\t<image>\t<state>` row per
  image (`ready`, or the action that would publish it: `record`/`push`/`build`,
  or an error code such as `image_unbuildable`). **Exits non-zero if any required registry image
  is not ready or a source bundle is invalid**, so CI or a launcher can gate on it:

  ```sh
  uv run ge-ingest dataset-images verify <ds>
  ```

- **plan** -- the same per-image survey, diagnostic only: a not-ready image does
  not by itself fail the command (unlike `verify`). It still exits non-zero if a
  dataset raises an error -- an invalid portfolio, an unbuildable image, or a
  registry/database failure -- so scripts should not assume exit 0. `--all`
  surveys every org that has tasks.

- **publish --wait** -- publish every not-yet-live image, **block until the
  publish workflow finishes, then verify**. Exits non-zero if the dataset is
  still not fully ready afterward. Without `--wait` it stays fire-and-forget
  (starts the workflow, prints its id, returns immediately):

  ```sh
  uv run ge-ingest dataset-images publish <ds> --wait
  ```

Publishing reuses an existing live mapping or registry tag, or pushes an
already-present local image; it runs a dataset's `build.sh` on the build host
**only when the image is absent locally**. So after changing `build.sh`, rebuild
the image locally first (or remove the stale local image) before publishing, or
the registry keeps the old build. Automatic publishing defaults off (ticket 175).
When enabled on the dataset pipeline, its detached child uses
`dataset-images/auto/<publication UUID>` and inventories the current publication
of the catalog name.

If cancellation arrives while the local shell or SSH client starts, the image
publisher waits for startup to finish. If the process started, the publisher
kills its local process group, drains stdout and stderr and reaps the leader
before propagating cancellation. It uses the same cleanup when a running
command is cancelled or times out.

A task image whose path in this estate's own repository
(`GE_GCPBATCH__REGISTRY_HOST`/`GE_GCPBATCH__PROJECT`/`ge`,
`images.cleaned_repository`) starts with a cleaned package (`batch-runner`, from
`ge_core/registry_cleanup.json`) is refused by `images.record_image`, the writer that
`dataset-images publish`, `scripts/push_task_image.py` and corpus ingestion all reach
(publish and the push script report it as `registry_path_reserved`), because that
repository's cleanup policy deletes those packages' untagged builds by age. An image in
another registry or project, such as `ghcr.io/acme/batch-runner-env` or another project's
`ge/batch-runner-env`, is recorded as usual, and `plan()` keeps a live mapping like that
before it names a local target, so the reservation binds only when one is published.

### Catalog registry when runner signing is enabled

With `GE_RUNNER_PUBLICATION__PUBLIC_KEY_FILE` configured, set an explicit
`GE_API_IMAGE_REGISTRY` outside the configured GCP runner write scope. The
publisher refuses matching repositories, child paths and
ancestor scopes with `image_registry_runner_scope`; the activity marks that
configuration error non-retryable. Without public trust, the existing registry
fallback remains.

Artifact Registry scope is the hostname, project and IAM repository; endpoint
ports do not change it. Explicit `:443` and omitted ports therefore share the
protected scope. Use distinct repositories and separate registry identities.
Catalog scripts must
have neither the runner private key nor runner-repository write permission.
The catalog worker serves publishing and receipt storage with public trust only;
runner signing uses a dedicated worker queue, host and Docker daemon.
See [runner signing setup](../../infra/beast/runner-publications.md).

This section was read against `batch_registry`, the catalog worker startup and
the activity's non-retryable error set. The protected-registry tests passed for
GCP repository port aliases in both directions, ancestor and descendant paths,
and distinct-repository acceptance. The guard no longer reads retired AWS
settings. Source checks do not prove production host or IAM isolation; that
provisioning remains required.

## The submit-time gate

When `GE_API_IMAGE_LIVENESS_CHECK` is on, every job and run-group submission
verifies that each mapped image is still live in the registry. A dead or missing
image is refused **at submit**, before any VM, with:

> image '<ref>' is local-only with no pushed registry digest ...
> run `ge-ingest dataset-images publish <ds>`

Every registry lookup (`DatasetImagePublisher.registry_digest`) is cut off at 25 seconds
and a timed-out one is tried again, three attempts in all, before `command_timeout`
(2026-10-12; one lookup in about sixty got no reply from the registry and buildx has no
timeout of its own, so a plan over more than about sixty images always failed). The
submit-time probe makes one attempt on both lanes (the API host and the dataset queue), so a submit never waits on a retry; not found,
unreachable and a missing docker are answers and are not retried. A missing tool or credential
helper ("error getting credentials ... executable file not found") also prints "not found" but
is `registry_unreachable`, not an absent manifest, so a host fault under a concurrent claim no
longer fails live images (2026-10-29).

The check is **fail-open**: if the registry is unreachable from the API host it
never refuses a valid submission (the mid-trial classifier remains the backstop),
which is why the flag ships **off by default** -- turn it on only once the API
host can reach the registry. A host with neither docker nor ssh to the build host
(the main VM) also sets `GE_API_IMAGE_LIVENESS_VIA_DATASET_QUEUE`: the probe then
runs as `ImageLivenessWorkflow` on the dataset queue, on the orchestrator's host, and
a queue with no worker fails open like an unreachable registry. The liveness check is not admin-gated: a stale
image is caught for every submitter. What differs by role is what happens next:
a non-admin is refused at submit; an admin's job is held on the publish (below).

On Docker and GCP Batch, the API starts or joins a dataset image publish for an
admin's new job or team lineup after the ceiling and credit checks pass. For a
single team lineup, the API checks the seat keys and flushes the team rows before
requesting publication. A publisher outage returns 409 and rolls back those rows.
A replay of an active job makes no publish request. Groups and comparisons also wait for
the ceiling check on the sum of their child estimates.

Since 422 an admin submission whose *only* refusal is local-only images is not
refused when the publish workflow starts: the job (or that task's children in a
run group) is created `PENDING` with `wait_reason = 'image_publish'` and
`last_error = "waiting for image publish <workflow id>"`. Its job workflow waits in
the prepare step, reading the latest run of `images_workflow_id(<org>)` (the task's or the draft's, `jobs.publish_org`; a Harbor checks job's, from the task version or draft revision on its gate run)
(`poll_images`, one RPC), remaps the bundle's images from `environment_images` once
it completes and then waits for capacity. It fails the job with the resubmit text
after `IMAGE_PUBLISH_WAIT_CEILING` (45 minutes from submit) only while the publish is
still running or being restarted (472): a job queued behind quota past it launches
once its publish has completed.
Non-admins and any other refusal reason still get the submit-time refusal above.

The Docker lane holds the same way (2026-10-12): when the only refusal is a Compose
image with no recorded digest, an admin's submission starts the publish and the job is
created `PENDING` on `docker` with the same wait. The held row keeps the images its
submit already froze or pinned, and the worker's remap adds only the refs the job does
not have. Refused as before, without a publish: a ref bound to the task version without
a digest, ambiguous bindings, a Compose `pull_policy` that re-pulls (a service the source recipes build, including `main` built from `environment/Dockerfile`, is spared when its policy is `build`, which never pulls, and, in a source-build run, whatever its policy, because the build overlay sets `image` to the built tag and `pull_policy: never`), a non-admin, and a deployment with
no publisher; the refusal now names `ge-ingest dataset-images publish <org>` and why a
start failed.
A Docker run group starts the publish only after every task resolved, so a later task's
refusal starts none.
A draft run on its own never holds: its image is not in the saved tasks a publish inventories, so it
keeps the immediate refusal (publish the image, or save the draft as a version). A run-group draft
rides its saved task's images and holds like it. Every refusal is decided before any publish starts.
A replay of a held job's request may add image references the job lacks but cannot change a digest
it already froze.

A failed workflow is read to the activity's own error (ticket 458). Temporal wraps
it under "Activity task failed", and until 458 that wrapper was the whole error a job
showed. Below the activity's `ApplicationError` sits a second, synthetic one (type
`ImagePublishError`, never non-retryable), because the activity raises with
`from exc`; `_classified_cause` therefore takes the first `ApplicationError`, not
the innermost. `poll_images` reports its type and message
(`build_host_unreachable: ssh beast: ...`).
`source_image_invalid`, `bundle_inventory_too_large` and `image_digest_mismatch`
are deterministic inventory/publication refusals and do not retry the activity.
Image analysis and view-size checks cover ordinary and on-demand stored bundles;
unknown implementation errors keep their original type. A held job waits only for a cause in
`CONNECTIVITY_ERRORS` (`dataset_images.py`, the registry the readiness sweep
already aborts on: build host or registry unreachable, a command that timed out or
could not start) that the activity did not mark non-retryable:
`_check_image_publish` (`services/worker/src/ge_worker/service.py`) starts the workflow
again with `start_images`, records "started again" in `last_error` and waits for the build's
release (`AWAIT_RELEASE`; a Temporal outage on the restart looks again after
`retry_backoff_seconds`). No run id is stored: every look polls the latest run of the
workflow id, so when another job's restart has already finished, this job launches from it
and starts nothing. The 45-minute ceiling
is checked after the poll and a restart never extends it. The cause is scrubbed
(`ge_cli_core.scrubber.scrub`) and cut to 1000 characters before it reaches `last_error`,
which benchmark Runs tabs show publicly: a build failure carries 15 lines of `build.sh` output. Every other cause, a bad `portfolio.toml` included, still fails the job at once,
now with the real cause. On 2026-09-21 a build host that was offline failed all 50
jobs of run group `8f46380b` in two minutes.

A failed run that closed before the job was submitted is not that job's verdict
(2026-10-30, `ImagesPublishStatus.closed_at`). The org's last run had failed on another
image when Random Bench's freecad v2 was submitted, and the job failed on it with no
publish ever run for it. `_check_image_publish` starts such a run again under the same
ceiling; a run that closes after submit fails the job, so the restart happens once. A
successful run that began before submit restarts the same way when the job's images are
still unmapped: a run inventories first, so it may have missed them, and a retry's hold
starts no publish itself. A restarted run begins after submit, so this also happens once.

A replacement job inherits its source's hold (`pending_publish_hold` copies `wait_reason`
and the `waiting for image publish <workflow id>` text; no run id is carried). Before 458 an
operator retry of a publish failure could never succeed. The replacement now restarts the
publish by the same rule.

Since 2026-10-30 a replacement's images are recomputed, not copied (`jobs.replacement_images`,
used by `retry_agent_job`, `retry_grading_job`'s same-version regrade and both run-group
builders): every row the source froze keeps its digest, named by the stored
`runtime_image_references` or not (the index leaves registry pins out, and a stale index has not
learned what admission read from the bundle), a name not frozen is
resolved through `image_bindings.task_image_map` (the version's own bindings first, then the
newest published digest for a name it never bound). While a named reference is unmapped the
replacement holds on its org's publish (`publish_hold`), whoever pressed the retry (2026-10-30): the
worker starts or joins that publish, so a user's retry no longer launches without its image. A fresh
submit still starts a publish only for an admin (`routers/jobs.py`). The images it will run are
probed for liveness before the job is created.
A held source whose images were registered since (finqa and
referral in run group `b0407d05`) therefore yields a replacement with its images and no hold.
A row may name another digest than its reference pins (2026-10-30). A multi-arch pin's registry copy
reads as its amd64 manifest, as freecad's `condaforge/miniforge3@sha256:7de9...` and `a3eb...` do, so
`validate_digest_aliases` checks only that both digests are valid. That gives up the check that a row
names the exact manifest the task pinned. A digest pin with no row is not unmapped
(`image_bindings.pulled_at_runtime`): Docker pulls it at runtime, the publish plans nothing for it and
no image is mirrored. A publish records a new row for a pin only on an exact digest match, because it
probes the pin's registry path by tag, and that tag may be another version. Shorthand pins stay in the
runtime index, so a row that exists still maps one.
`tasks.runtime_index_revision` records the inspector revision (`RUNTIME_INDEX_REVISION`) a
task was indexed under. Import stamps it, and no worker sweep re-inspects rows stamped with another
value (the `task-runtime-index` sweep was retired with the reconcile): a revision bump runs
`ge-ingest task-runtime-backfill` (`_run_task_runtime_backfill` in `services/api/src/ge_api/cli.py`, which calls `backfill_task_runtime`).

### Team discovery (revision 3, 2026-12-18)

The default backfill includes revision 2 rows. It keeps existing tags and adds
`team-harness` when a roster uses a launcher other than `agent`.
Newly indexed versions receive `multi-step` for a nonempty steps list and
`start-sh` for a package launcher with a `start.sh` file and no team.
Reimporting the same digest leaves those two tags unchanged. Existing versions
need a separate retagging pass to add them.
Use the same `--limit` and `--after` paging as for declared limits.

### Declared limits (revision 2, 2026-10-30)

`inspect_task_runtime` also returns `DeclaredLimits`, held in the `tasks.declared_*` columns for
catalog search. Agent timeout, CPUs, memory, GPUs and the MCP server count are read as Harbor
reads them (`TaskConfig`), and a task Harbor would refuse keeps its other facts and null limits,
so indexing never fails an upload over them. A limit a bundle does not declare stays null, while
`declared_mcp_servers = 0` and `declared_env_names = []` are facts. A multi-step task reports its
total agent seconds, each step's `timeout_sec` or `[agent]`'s where a step names none, the sum
`declared_task` also takes for a Batch VM's run limit.

`declared_instruction_bytes` comes from the bundle manifest with no file read, so an instruction
past the 2 MiB read limit still indexes. A multi-step task reports its first declared step's
instruction, the one `resolve_instruction_path` names.

`declared_env_names` is `user_required_vars`: names a run leaves to its user. That is any
no-default `${VAR}` in `[environment.env]` or `[verifier.env]`, plus a secret-named `${VAR:-}` in
`[environment.env]`, which runs blank. The second clause exists because every one of the 124
`[environment.env]` references in a 520-task sample (2026-10-30) has that form, including the
third-party keys of `mcp-atlas` and `lhaw-mcpatlas`, so Harbor's no-default rule alone finds none
of them. "Secret-named" is Harbor's `is_sensitive_env_key`, so `APEX_MODEL_EXTRA_ARGS` is out, and
`SERVICE_CHANNEL_NAMES` (the judge, provider and gateway names the platform sends) are out in
every section. `HF_TOKEN` stays in: the run reads it from the user's vault, so the user still has
to hold it. Provider names an `apex-agents-v1.1` task reads as alternatives, such as
`FIREWORKS_AI_API_KEY`, are listed too, because nothing in the bundle says which one it needs.

### Reading a task's image sources (2026-09-29)

`_stored_image_inventory` and the worker's post-publish remap read a task's
admission files through its manifest (`admission_view`) rather than copying the
bundle; an indexed task with `runtime_image_references` and no `on_demand`
policy is still answered from the row. The view also holds Dockerfiles Compose
builds name (`declared_build_files`), matched by exact path so a Compose value
is never treated as a glob. Prebuilt-main tasks can build sidecars whose base
images need staging too; their Compose build dependencies, including `COPY --from` images, enter the
runtime inventory. Recipe discovery follows only Harbor's executed `docker-compose.yaml`;
`.yml` remains available for validation. Ordinary inventory preserves each service's
build arguments and target when computing reachable dependencies, including main
overrides. On-demand source validation remains strict and refuses `.yml`.
The accepted `${CONTEXT_DIR:-.}` path form uses Harbor's known context directory.
A selected dependency requiring an unresolved Compose build argument is refused
instead of silently omitting its base; inventory never reads the controller's
environment to resolve authored argument values.
Only executed `.yaml` service images enter the runtime inventory across root and
step roles. Shared recipe text and matching argument/target analyses are reused
within one inspection, with no cache carried across task versions or requests.
A task indexed under an older `RUNTIME_INDEX_REVISION` refreshes the dataset inventory on
`task-runtime-backfill` in pages (`--limit`, `--after`), with no `--force`, while
submission reads the stored bundle's current facts.
Since SN-U2/U3 (2026-10-01) that
view is a `ManifestTree` held in memory under per-file caps, never a temporary
directory, so `inspect_image_sources`, `approved_source_images` and the role-directory
containment check (`image_sources.contained`) take a `TaskPath` and answer the same
for a stored task as for a tree on disk.

## Tire-kick / functional test plan

1. `verify apex-accounting` -> every image `ready`, exit 0.
2. `verify <a-not-fully-published-ds>` -> `record`/`push`/`build` rows naming
   what is missing, exit non-zero.
3. `publish <ds> --wait` on (2)'s dataset -> completes, then `verify` is clean.
4. Launch real batches on a ready dataset -> zero `environment_image_unavailable`.
5. Gate (needs the API deployed with the flag on): submit against a dataset with a
   stale row as a non-admin -> early refusal that names the publish command, not
   a mid-trial death; as an admin -> a `PENDING` job whose `last_error` names
   the publish workflow, which launches once the publish completes.

## Per-task source builds (GE-265)

A bundle explicitly opts in with `[metadata.ge] image_policy = "on_demand"`.
For these tasks, readiness validates packaged recipes and reports `build_on_run`
in `plan` and `verify`; a successful source check does not prove the Dockerfile will
build. Publishing excludes source outputs. Image-only services retain registry
requirements through immutable task approvals, as do external Dockerfile bases.
When registry liveness is available, a missing approved digest refuses admission;
there is no mutable-tag fallback.
The readiness sweep inspects each bundle once and retains discovered source builds
even when its runtime index has not yet been populated. Build failures remain
per-task errors.
A Java build that fails only on the platform with `Could not transfer artifact` for an allowed
host, or a `corepack`/`yarn` step that times out connecting straight to its registry, is not getting
the tool proxy variables: check whether its Dockerfile (a stage, or a global `ARG` a stage redeclares)
or its Compose `build.args` set `JAVA_TOOL_OPTIONS`, `NODE_USE_ENV_PROXY` or `YARN_HTTP(S)_PROXY`; any of
those wins over the default `TaskImageBuilder.tool_proxied` gives each stage.
A verifier whose recipes rebuild the task's environment (a `tests/Dockerfile` built `FROM` the
task image) repeats that build first, so its clock is its own `build_timeout_sec` plus the task
environment's (`source_environment.source_build_clock`). The Batch budget reserves that sum for every
separate verify pass of an on-demand task, since task.toml cannot show which recipes build `FROM` it.

Principal decision (2026-10-14): configured Docker and GCP Batch submissions freeze
approved task dependencies under `GE_RUNNER__SOURCE_IMAGE_MIRRORS`, retaining the
approved digests. The owned Artifact Registry remote repository caches Docker Hub
content; uncached content still needs an upstream fetch. Unconfigured registries
and existing frozen jobs retain their original references. Private Batch mirrors
require the runner's configured Artifact Registry host and reader access; local
Docker uses operator credentials scoped to configured mirror hosts. Digest checks
remain unchanged. A build pulls a base with a layer past the remote repository's 9.9 GiB
fetch limit from its approved registry instead ([source image approval](../architectures/source-image-approval.md)). The separately pinned `moby/buildkit` bootstrap still pulls from
Docker Hub and is outside this task-dependency mapping.

Package self-contained `environment/` and `tests/` contexts, regenerate admission
evidence, then import Terminal Bench 2 verified before Terminal Bench 4. Apply the
task-policy migration and confirm cloud readiness reports no `runner_image_behind_contract`
reason (`runner_contract.contract_mismatch_reason`) before a scored cloud smoke run; runner
code ships per job, so only a change to the Harbor pin or the requirements or bootstrap
digest makes readiness report it. See [per-task image builds](../architectures/per-task-image-builds.md) for the supported
Compose subset, dependency handling, cleanup, and remaining live acceptance.

## Compose networks after image readiness (232 follow-up)

Registry readiness does not change dataset `plan`, `verify`, `publish`, or digest
liveness behavior. A ready image can still belong to a task whose Compose network
configuration refuses direct Harbor startup. Since 2026-10-02 publish and import
refuse such a task (`task_compose_refused`, naming the file and reason), so reauthor it
onto Compose-made bridges (`internal`, `driver: bridge`, aliases, `network_mode: none` or
a sibling service) before converting again. (The AWS host-capacity check
this section once described left with the AWS Batch lane on 2026-10-02.)

## Immutable source dependencies (GE-265B)

Readiness refuses missing or malformed task-owned image approvals, and probes
each unique approved digest directly. Missing or mismatched digests are reported
against the task archive and source alias; local recipes keep `build_on_run`.
This uses the same single bundle inventory as shared-image discovery and never
looks up a newer global catalog alias to approve a source base. Source-policy
alias conversion permits inherited references only when that literal alias is
already approved in the task's parsed closure; internal stage names stay local.
Group admission checks immutable source approval before legacy metadata fallback;
source tasks fail closed if runtime indexing still fails. Runtime backfill
refreshes discovery only; legacy tasks need a new imported or reviewed version.
See [source image approval](../architectures/source-image-approval.md) for the metadata
contract, supported dependency forms, receipts, and rollout limits.

Org-level source readiness checks accepted versions that are current or pinned by a canonical dataset publication; benchmark imports land accepted, so every imported on_demand version counts. It excludes unaccepted source drafts and superseded unpinned source versions, while preserving pinned historical versions as blockers when their approval is missing. Shared-image discovery keeps its existing inventory scope. Only included source versions contribute aliases that exclude task-local recipes and source dependencies from portfolio publication; inactive versions cannot hide portfolio shared-image requirements.

`plan` and `verify` share a single inventory and approved-digest probe path.
A missing source dependency appears as `unavailable` with its exact target in
`plan`; diagnostic planning still exits zero for missing images while `verify`
exits nonzero. Planning retains shared-image `--force` and unplannable-image
error behavior. The publication workflow receives only publishable shared
references, so it never pushes task-local recipes or approved source inputs.

## Isolated source-build networking (GE-265A)

Add [metadata.ge.build_network] with mode="allowlist" and exact lowercase allowed_hosts for the package destinations (the builder adds the approved bases' registry hosts for the daemon only), or mode="none" for builds requiring no fetches. Missing/invalid build permissions fail readiness and cloud admission. Immutable source_images approval remains independently required; do not derive build hosts from runtime allowlists. See [source build networking](../architectures/source-build-network.md).

Registry token fetching is forced into the isolated daemon. The private build client
retains authentication only for approved dependency hosts matching the trusted
provider registry origin: configured GCP registry host, or the local bootstrap
registry. A public GCP bootstrap does not narrow the private dependency grant;
task kwargs cannot expand it.

For long GCP phases, every source recipe/import refreshes the private client token
for the exact registry authorized by the GCP runner, intersected with approved
platform dependency hosts. The fixed metadata request bypasses environment proxies
and rejects redirects; task kwargs cannot grant this capability, and cleanup does
not depend on metadata. Local authentication behavior remains unchanged.

Exact digest-pinned ancillary images are sized without mutable task bindings.
Exact-reference inspection evidence is retained across registry-copy RepoDigest
differences; repository/alias fallback requires matching the pulled digest.
Duplicate content sizes use the maximum once, and unrelated mutable aliases remain
restricted to the accepted task's bindings.

## Retained evidence repair does not certify image readiness

The shared `ge-ingest cli-runs` command can attach exact completed evidence to an
existing canonical publication with `--existing-publication-evidence`, explicit
`--publication-id`, and exact `--run-id`. This mode does not publish or rebuild
images, re-admit mutable Task source, or promote catalog readiness. Canonical
Task membership and source/analyzer provenance still fail closed before CAS
writes; normal image plan/verify, source-build approval, submission, and
unscoped maintenance gates remain unchanged.

All imports default to `full`, including existing-publication evidence. An
administrator can explicitly select the legacy numeric policy, which retains
complete originals and creates a numeric derivative for indexed results.
Authorized artifact routes recover available originals, including analysis
traces and reference text; missing or unavailable originals leave the derivative
readable. Existing policy or digest drift is refused before upload. Neither
policy proves image readiness or that a new trial can execute.


## Retained evidence storage

Numeric repair imports use existing storage by default. The optional
`GE_API_PROTECTED_EVIDENCE_STORAGE__*` override does not require a new bucket.
Check task configuration and resolved sandbox mounts/injected credentials when
assessing agent access; worker-level bucket permissions are not sufficient proof.

## Native source recipe options

Explicit `on_demand` tasks may retain a leading Dockerfile `# syntax=` directive. Its exact frontend reference is a separate required `metadata.ge.source_images` key alongside FROM/COPY dependencies; approve a fully qualified immutable digest. The task builder passes the approved digest (or a digest-preserving mirror) as `BUILDKIT_SYNTAX` without rewriting the recipe. Missing/mutable approvals and caller-supplied `BUILDKIT_SYNTAX` remain refused. A directive inside a heredoc or after an ordinary comment is not a frontend declaration.

Compose `build.no_cache` accepts a boolean and is forwarded per recipe as BuildKit `--no-cache`; omission or `false` retains caching. These options do not infer source mode, change prebuilt tasks, or establish full build-network/download closure.

## Native Compose build-context compatibility

Source inspection resolves only Harbor's known `${CONTEXT_DIR}` placeholder in
Compose build contexts to the resolved task role directory. The existing bundle
containment guards still reject parent traversal and escaping symlinks; arbitrary
host environment variables are not interpolated. Relative task roots and the
prebuilt policy path retain their behavior. Native Compose files remain unchanged.

Validation: 165 focused image-source/build/recovery tests passed, with 10 Docker
fixtures deselected. Both exact Terminal-Bench-Science 0.1 native sidecar contexts
(inverse-lithography and noisy-blackbox-optimization) pass static inspection through
a pure source-policy selection hook with unchanged task/Compose hashes. This is
parser compatibility evidence, not a completed image build or cloud acceptance.

The dataset importer's `ge-harbor-import-*` snapshot root is removed on every exit, including a cancel that lands while the worker thread is still creating it (the thread records the path before the await returns) and a failure closing the manifest root. A stateless task image builder's `ge-task-build-*` temp root is removed when the builder is released, as the worker-loop runbook describes.

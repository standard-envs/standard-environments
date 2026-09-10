---
type: runbook
title: "Runbook: Dataset Image Readiness and Pre-Publish"
description: "How to verify a dataset's container images are live in the registry, publish them, and how the submit-time gate refuses a run whose images are missing instead of dying mid-trial."
resource: "services/api/src/ge_api/services/dataset_images.py"
tags:
  - runbook
  - gcp-batch
  - dataset-images
  - registry
  - pre-publish
  - verification
timestamp: "2026-09-10T00:55:52Z"
status: stable
sources:
  - "services/api/src/ge_api/services/sandbox.py"
  - "services/api/src/ge_api/cli.py"
  - ".notes/tickets/functional/179-per-dataset-image-prepublish.md"
verified:
  by: "codex/ticket-232-runtime-followup"
  at: "2026-09-10T00:55:52Z"
  method: "232 follow-up bounded source/diff inspection at fee32776 and AWS admission regression: task-bound recorded sizes now govern AWS disk reservation. Dataset plan/verify/publish and registry liveness logic unchanged; no dataset publishing, paid execution or live image probe performed."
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

## Commands

Run these from a checkout with the catalog + registry reachable (the same
environment the build host uses). `<ds>` is the task org, e.g. `apex-accounting`.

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
the registry keeps the old build. Publishing stays an explicit operator action
(auto-publish is off; ticket 175 owns that security decision).

## The submit-time gate

When `GE_API_IMAGE_LIVENESS_CHECK` is on, every job and run-group submission
verifies that each mapped image is still live in the registry. A dead or missing
image is refused **at submit**, before any VM, with:

> image '<ref>' is local-only with no pushed registry digest ...
> run `ge-ingest dataset-images publish <ds>`

The check is **fail-open**: if the registry is unreachable from the API host it
never refuses a valid submission (the mid-trial classifier remains the backstop),
which is why the flag ships **off by default** -- turn it on only once the API
host can reach the registry. It is not admin-gated: a stale image is caught for
every submitter, not only admins.

## Tire-kick / functional test plan

1. `verify apex-accounting` -> every image `ready`, exit 0.
2. `verify <a-not-fully-published-ds>` -> `record`/`push`/`build` rows naming
   what is missing, exit non-zero.
3. `publish <ds> --wait` on (2)'s dataset -> completes, then `verify` is clean.
4. Launch real batches on a ready dataset -> zero `environment_image_unavailable`.
5. Gate (needs the API deployed with the flag on): submit against a dataset with a
   stale row -> early refusal that names the publish command, not a mid-trial death.

## Per-task source builds (GE-265)

A bundle explicitly opts in with `[metadata.ge] image_policy = "on_demand"`.
For these tasks, readiness validates packaged recipes and reports `build_on_run`
in `plan` and `verify`; a successful source check does not prove the Dockerfile will
build. Publishing excludes source outputs. Image-only services retain registry
requirements, and external Dockerfile bases are pulled as declared or bound to an
existing published digest mapping. When registry liveness is available, stale
optional base mappings are dropped so the declared base can be pulled directly.
The readiness sweep inspects each bundle once and retains discovered source builds
even when its runtime index has not yet been populated. Build failures remain
per-task errors.

Package self-contained `environment/` and `tests/` contexts, regenerate admission
evidence, then import Terminal Bench 2 verified before Terminal Bench 4. Apply the
task-policy migration and deploy compatible cloud runner images before a scored
cloud smoke run. See `docs/implementation/per-task-image-builds.md` for the supported
Compose subset, dependency handling, cleanup, and remaining live acceptance.

## AWS capacity checks after image readiness (232 follow-up)

Registry readiness and host capacity are separate checks. AWS admission now
calculates recorded image bytes from the accepted task version's image bindings,
so a newer small catalog image with the same alias cannot undersize the host for
an older large digest. An insufficient disk class refuses before allocation;
missing size evidence remains best-effort zero.

This correction does not change dataset `plan`, `verify`, `publish`, or digest
liveness behavior. A ready image can still belong to a task whose Compose network
configuration refuses AWS admission or direct Harbor startup. Reauthor network
overrides as default managed bridges before submitting that task version.

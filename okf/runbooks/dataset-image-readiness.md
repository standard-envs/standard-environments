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
timestamp: "2026-09-09T17:24:14Z"
status: stable
sources:
  - "services/api/src/ge_api/services/sandbox.py"
  - "services/api/src/ge_api/cli.py"
  - ".notes/tickets/functional/179-per-dataset-image-prepublish.md"
verified:
  by: "claude/lane-229d-admission"
  at: "2026-09-09T17:24:14Z"
  method: "229d follow-on: deployment-wide AWS RUNNING cap (AwsBatchSettings.max_running_jobs, test_aws_running_jobs_are_capped_deployment_wide), slot ceiling evaluated before matrix expansion (test_aws_ceiling_refuses_before_resolving_sandboxes_or_expanding_the_matrix), disk reservation from recorded image bytes, lanesUnknown gates Run, accepts_drafts lane registry column hides draft-refusing lanes; touched governed sources re-verified by their focused suites (330 passed) and web vitest (82 passed); then as before: PR 248: cli.py --sandbox choices derive from the execution-lane registry; image readiness flow unchanged; then as before: source review; re-attested for ticket 191, which passed a secret store and refresh-interval setting into build_model_catalog_service() at cli.py's job-submission call site -- a live model catalog concern, not the image-readiness gate this runbook covers"
  status: pass
stale_after: "2027-09-05"
related:
  - "okf/runbooks/benchmark-onboarding.md"
  - "okf/architectures/two-vm-gcp-batch.md"
---

# Runbook: Dataset Image Readiness and Pre-Publish

## Why this exists

A Batch VM runs a task by pulling that task's container images (`<ds>-env`,
`<ds>-grader`, any prebuilt/verifier image) from Artifact Registry by digest.
If an image is not published, the run cannot pull it. Before 179 the submit-time
pre-flight trusted an `environment_images` **database row**, not the live
registry, so a **stale row** (the row exists but its digest was deleted or
garbage-collected) passed the check and the trial died mid-run as
`environment_image_unavailable`. That was the second half of the hil-bench
zero-success batch.

## The readiness model

A reference is **ready** only when its image is **live in the registry right
now** -- exactly the state `ge-ingest dataset-images plan` calls `mapped`. A
database row alone is not readiness. "Ready to run any dataset, anytime" means
every one of that dataset's referenced images is `mapped`.

## Commands

Run these from a checkout with the catalog + registry reachable (the same
environment the build host uses). `<ds>` is the task org, e.g. `apex-accounting`.

- **verify** -- read-only readiness. Prints one `<ds>\t<image>\t<state>` row per
  image (`ready`, or the action that would publish it: `record`/`push`/`build`,
  or an error code such as `image_unbuildable`). **Exits non-zero if any image
  is not ready**, so CI or a launcher can gate on it:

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

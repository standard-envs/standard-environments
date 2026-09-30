---
type: dataset
title: "Custom Benchmarks and One-Step Forks"
description: "Private, user-owned benchmarks built from forked tasks: the fork path, image inheritance, private saves, membership, and runs over them."
resource: "services/api/src/ge_api/services/custom_benchmarks.py"
tags:
  - dataset
  - custom-benchmark
  - fork
  - privacy
timestamp: "2026-09-30T18:00:00Z"
status: stable
sources:
  - "services/api/src/ge_api/services/custom_benchmarks.py"
  - "services/api/src/ge_api/services/forks.py"
  - "services/api/src/ge_api/services/private_versions.py"
  - "services/api/src/ge_api/db/tables/custom_benchmarks.py"
  - "services/api/migrations/versions/20260930_custom_benchmarks.py"
verified:
  by: "claude/custom-benchmarks"
  at: "2026-09-30T18:00:00Z"
  details: "New note (2026-09-30), stack layer 1 (API). Read against custom_benchmarks.py (registry-owned taxonomy caps, owner-only reads, archive refusal, reorder never adds and refuses a changed member set), forks.py (fork_for_user, inherit_image_bindings, _free_fork_name, parent state inherited), private_versions.py (owned private base only, no gate or review, members repointed), run_groups.py (custom_benchmark_digest, unset source key popped from the request digest) and the migration."
  method: "Read against the code; test_forks_api.py, test_forks.py, test_custom_benchmarks_api.py, test_custom_benchmarks_constraints.py, test_private_versions.py, test_run_groups_custom_source.py and test_migrations.py."
  status: pass
stale_after: "2027-09-30"
related:
  - "okf/architectures/run-submission.md"
  - "okf/datasets/dataset-taxonomy-publication.md"
  - "okf/architectures/ui-lab-consoles.md"
covers:
  - "services/api/src/ge_api/services/custom_benchmarks.py"
  - "services/api/src/ge_api/services/forks.py"
  - "services/api/src/ge_api/services/private_versions.py"
  - "services/api/src/ge_api/routers/custom_benchmarks.py"
  - "services/api/src/ge_api/routers/forks.py"
  - "services/api/src/ge_api/db/tables/custom_benchmarks.py"
  - "services/api/migrations/versions/20260930_custom_benchmarks.py"
---

# Custom Benchmarks and One-Step Forks

A custom benchmark is a user's own ordered list of forked tasks, with a name,
a description, taxonomy and tags. It is private: only its owner (and an admin)
reads it, and it never enters `/datasets`, the catalog filters or their facets.
It has no converter, licence or upstream source, because every member is a fork
of a task that already went through import.

## Forking

`POST /forks` takes up to 50 visible task ids and, optionally, a target: an
existing live benchmark the caller owns (`benchmark_id`) or the fields to create
one (`new_benchmark`). One request is one transaction. For each parent,
`fork_for_user` runs the one-step `fork_task` under the caller's own org
(`org = user_id`), naming it `<parent>-fork`, then `-fork-2` and so on while a
task or an open new-task draft holds the name. The fork is `private`, keeps the
parent's `provenance` (a fork of a benchmark task is still benchmark-derived),
records `forked_from_digest`, and takes the parent's review `state`, so the AWS
Batch and approved-source checks in `sandbox.py` treat it like its parent.
`inherit_image_bindings` copies the parent's `TaskEnvironmentImage` rows, so the
fork resolves the same registry images without a rebuild. A missing or invisible
parent refuses the whole request with 404 and nothing is written; an archived or
foreign benchmark is refused before any fork.

## Membership

`custom_benchmark_tasks` pins each member to an exact `(task_id, task_digest)`
pair by foreign key, in `ordinal` order. The service admits a task only when its
contributor is the benchmark's owner and `forked_from_digest` is set, so forking
is the only way in. `PUT /custom-benchmarks/{id}/tasks` takes the full list in
its new order with `expected_task_ids`, the members the client read; a member
left out is removed, an id that is not a member is refused, so reordering never
adds, and a member set that changed since the read is refused with 409 so a stale
tab cannot drop a fork added elsewhere. Taxonomy keys are validated against
`TAXONOMY_REGISTRY` (domain and capability need a primary, the registry's caps
apply) and stored with its version. `visibility: public` is refused with 422
until publishing exists. Names are unique per owner among live benchmarks;
archiving frees the name and refuses further edits, forks and launches (409).

## Private saves

Editing a fork opens a successor draft (`POST /tasks/{id}/drafts`).
`POST /drafts/{id}/versions` saves it as the task's next version with no gate,
no submission and no review, because nothing private is published. It is refused
for a new-task draft, a stale revision, and a base the caller does not own or
that is not private. The new version keeps the base's state, inherits its image
bindings for the references it still uses, and every benchmark holding the old
version is moved to the new one.

## Runs

A run group names exactly one task source: `dataset_id` or `custom_benchmark_id`
(a CHECK on `run_groups` and a validator on the request). Over a custom
benchmark, "all" means every member in order and a subset must be members. The
group's manifest digest is `custom_benchmark_digest` over the whole
`[ordinal, task_id, digest]` membership, so the comparison fingerprint moves when
a member's version does. The request digest pops an unset source key, so a
dataset request hashes exactly as it did before this source existed. Only the
owner launches, and not over an archived benchmark.


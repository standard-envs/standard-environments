---
type: adr
title: "ADR-0132: Read and manage Eval library artifacts through the owner's account"
description: "The app signs owner requests and requires a browser session to save or delete a copy."
tags: [adr, evals, authorization, storage]
timestamp: "2027-01-01"
status: stable
sources:
  - "services/api/src/ge_api/routers/refinement.py"
  - "services/api/src/ge_api/services/refinement_service.py"
  - "services/api/tests/test_refinement_eval_artifacts.py"
related:
  - "okf/adrs/adr-0086-refinement-service.md"
  - "okf/adrs/adr-0121-committed-eval-reads.md"
  - "okf/architectures/trace-data.md"
  - "okf/architectures/run-submission.md"
links:
  - "https://linear.app/standard-environments/issue/STA-2048"
  - "https://linear.app/standard-environments/issue/STA-2067"
  - "https://linear.app/standard-environments/issue/STA-2084"
  - "https://linear.app/standard-environments/issue/STA-2090"
---

# ADR-0132: Read and manage Eval library artifacts through the owner's account

## Context

A person can edit a saved eval after downloading it. The download must match the
manifest they opened, even when a newer revision appears during that work.

## Decision

Use the [refinement service](adr-0086-refinement-service.md) for the owner's saved
copies. Keep their files in that owner's part of the refinement bucket. Give clients
a section and artifact ID to select a copy. The app signs each request for the caller
with an empty workflow list. Sharing a workflow grants no access to these copies.

The [artifact API](../architectures/trace-data.md#routes-and-access)
returns the current manifest. Clients pass its revision for previews and downloads.
On a revision conflict, fetch the manifest again before choosing what to download.
Stream the gzip tar through the app and close the service connection when the
reader leaves. Clients must discard interrupted downloads.

A state-pack manifest adds the pack's opening fields: `gym`, `project`,
`save_id`, `captured_at`, `repo` and `scenario_files`. `privacy` lists `tier`,
`sanitized`, `redacted`, `contains_db_dump` and `excluded_count`. The Saved
artifacts view shows those fields for a state pack and labels the copy
**Browse & pull only**. That label is not permission to run the pack.

Require the owner's browser session for saves and deletions. Send a request
UUID with each change so the owner can retry it after a lost response. Pin a
plan save to the draft version and a deletion to the manifest revision.
A build save selects the task by UUID.

## Consequences

Each download uses an app connection for the duration of the transfer.
The reader needs no bucket credentials or separate download link.
[Committed eval files](adr-0121-committed-eval-reads.md) keep their own Git revision rules.

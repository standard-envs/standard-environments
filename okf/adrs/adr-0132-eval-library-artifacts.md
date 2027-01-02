---
type: adr
title: "ADR-0132: Read and manage Eval library artifacts through the owner's account"
description: "The app signs owner requests and accepts personal keys with push access for State Pack uploads."
tags: [adr, evals, authorization, storage]
timestamp: "2027-01-01"
status: stable
sources:
  - "cli/src/ge_cli/_eval.py"
  - "services/api/src/ge_api/routers/refinement.py"
  - "services/api/src/ge_api/services/refinement_service.py"
  - "services/api/tests/test_refinement_eval_artifacts.py"
  - "web/src/data/state-items-client.ts"
  - "web/src/data/state-pack-client.ts"
  - "web/src/data/state-pack-hash.worker.ts"
  - "web/src/app/(app)/tasks/eval-state-items-upload.tsx"
  - "web/src/app/(app)/tasks/eval-state-pack-upload.tsx"
related:
  - "okf/adrs/adr-0086-refinement-service.md"
  - "okf/adrs/adr-0121-committed-eval-reads.md"
  - "okf/adrs/adr-0136-direct-state-pack-uploads.md"
  - "okf/architectures/trace-data.md"
  - "okf/architectures/run-submission.md"
links:
  - "https://linear.app/standard-environments/issue/STA-2048"
  - "https://linear.app/standard-environments/issue/STA-2067"
  - "https://linear.app/standard-environments/issue/STA-2084"
  - "https://linear.app/standard-environments/issue/STA-2090"
  - "https://linear.app/standard-environments/issue/STA-2092"
  - "https://linear.app/standard-environments/issue/STA-2104"
  - "https://linear.app/standard-environments/issue/STA-2124"
  - "https://linear.app/standard-environments/issue/STA-2132"
  - "https://linear.app/standard-environments/issue/STA-2133"
  - "https://linear.app/standard-environments/issue/STA-2135"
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

Require the owner's browser session to save plans, EDD boards and builds or delete any copy.
Send a request UUID with each change so the owner can retry after a lost reply.
Pin a plan save to the draft version and a deletion to the manifest revision.
A build save selects the task by UUID. An [EDD save](adr-0133-hosted-edd-whiteboard.md)
selects the board by ID and includes the scaffold by default.

Accept a browser session or a personal key with push access for State Pack uploads.
A key mapped to a workflow cannot write to the owner's library. Stream the
gzip tar through the app so the CLI can use its existing login. The service
checks the archive before storage. For larger packs, keep the same owner
checks and [stage files directly in Cloud Storage](adr-0136-direct-state-pack-uploads.md)
before publishing the saved copy. Keep the control requests on the same
owner-authenticated API, with a 1 MiB budget for the original JSON. The
companion validates the JSON. The signed target response uses
`Cache-Control: no-store`. A newly committed finalize triggers the owner's
Eval notice. An ambiguous finalize also triggers a refresh to recover from
a lost reply.

Save owner-reviewed manual text fixtures in the separate `state-items` section.
Require a browser session for saves and use the same 16 MiB compressed streaming
limit as State Packs. The service validates fixtures and preserves accepted bytes.
Show them in API lists when the caller selects `section=state-items` or adds
`include_sections=state-items`. The default list and counts retain the earlier sections.
Use the normal owner manifest, preview, revision-pinned download and confirmed deletion.

In the Saved artifacts UI, mount the manual-item drag-and-drop and multi-file upload
panel on **All** and **State items** (including empty states), require local preflight
checks and explicit **Reviewed locally for secrets** confirmation before building the
non-executable `artifact.json` gzip tar in the browser, retain the frozen `request_id`
and archive bytes across transient retries, and label saved manual items **Browse & pull only**
(never runnable or automatically sanitized). Distinguish legacy list responses that omit
`state-items` counts as **All (legacy)** without fabricating a zero count.

Mount the complete State Pack folder drag-and-drop and directory picker panel on **All**
and **State packs** (including empty states). Strip only the single selected folder root,
validate `state-pack.json` raw bytes, `initial_state/` and `scenario/` file sets, optional
`initial_state/manifest.json` consistency, and streaming per-file SHA-256 hashes in a
dedicated worker before any network transfer. Open the direct upload with raw manifest
bytes, request just-in-time signed `https://storage.googleapis.com` PUT targets only for
missing digests without caching signed URLs in React Query, stream `File` bodies with
`credentials: "omit"` and `redirect: "error"`, finalize and select the returned revision,
and keep every label **Browse & pull only**.

## Consequences

Each download uses an app connection for the duration of the transfer.
The reader needs no bucket credentials or separate download link.
[Committed eval files](adr-0121-committed-eval-reads.md) keep their own Git revision rules.

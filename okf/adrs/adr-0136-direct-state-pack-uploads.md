---
type: adr
title: "ADR-0136: Stage State Pack uploads directly in Cloud Storage"
description: "Keep upload permissions separate from the owner's saved Eval library."
tags: [adr, evals, authorization, storage]
timestamp: "2027-01-01"
status: stable
sources:
  - "cli/src/ge_cli/_eval.py"
  - "cli/src/ge_cli/_state_pack_upload.py"
  - "infra/refinement/main.tf"
  - "infra/refinement/variables.tf"
  - "infra/refinement/outputs.tf"
  - "infra/refinement/tests/access.tftest.hcl"
  - "services/api/src/ge_api/routers/refinement.py"
related:
  - "okf/adrs/adr-0132-eval-library-artifacts.md"
  - "okf/architectures/gcp-control-plane.md"
  - "okf/runbooks/refinement-service.md"
links:
  - "https://linear.app/standard-environments/issue/STA-2134"
  - "https://linear.app/standard-environments/issue/STA-2122"
  - "https://linear.app/standard-environments/issue/STA-2048"
---

# ADR-0136: Stage State Pack uploads directly in Cloud Storage

## Context

The app accepts gzip State Packs up to 16 MiB. Git history and database
dumps can push a pack past that limit. A browser or CLI needs a way to
send large files without gaining write access to saved copies.

## Decision

Keep the [owner checks](adr-0132-eval-library-artifacts.md) in the app.
For direct uploads, send the manifest first. Have the refinement service
issue a signed PUT for each missing digest. Verify the length and digest of
the uploaded generation before publishing it to the owner's library.
Keep the existing gzip route available during rollout.

Use [the same CLI command](../architectures/trace-data.md#routes-and-access)
for both transports. Choose direct upload on local archive size overflow.
Verify a temporary copy before opening the session so a later source edit
cannot change the bytes sent. Use a fresh HTTPS client for each signed PUT.
Honor the CLI proxy settings, keep the API key on control requests and
keep signed URLs out of request logs.

Give the service `iam.serviceAccounts.signBlob` on a dedicated signer.
Grant that signer `storage.objects.create` under `state-pack-uploads/`
in the refinement bucket. Keep the app and job accounts out of that grant.
Use exact Hub origins for browser PUTs. The [bucket configuration](../../infra/refinement/README.md#state-pack-staging)
can ship independently of the upload routes and clients.

## Consequences

A signed PUT may complete after cancellation or account removal.
Clean up staged files when the upload ends and use a [lifecycle rule](https://docs.cloud.google.com/storage/docs/lifecycle)
for late or abandoned objects. They become eligible for deletion one day
after creation. Deletion can happen later. The trailing slash keeps
similarly named folders outside the rule.

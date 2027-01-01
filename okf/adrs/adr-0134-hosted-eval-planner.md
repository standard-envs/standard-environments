---
type: adr
title: "ADR-0134: Proxy hosted Eval Planner drafts"
description: "Forward the owner's Eval Planner catalog and draft requests to the refinement service."
status: stable
timestamp: "2027-01-01"
tags: [adr, refinement, evaluations]
sources:
  - "web/src/app/(app)/tasks/eval-planner/eval-planner-catalog.tsx"
  - "web/src/app/(app)/tasks/eval-planner/eval-planner-workspace.tsx"
  - "web/src/data/eval-planner-client.ts"
  - "services/api/src/ge_api/routers/refinement_eval_planner.py"
  - "services/api/src/ge_api/routers/refinement_repo_scan.py"
  - "services/api/src/ge_api/services/refinement_claim.py"
  - "services/api/src/ge_api/services/refinement_service.py"
related:
  - "okf/adrs/adr-0086-refinement-service.md"
  - "okf/architectures/live-events.md"
links:
  - "https://linear.app/standard-environments/issue/STA-2117"
  - "https://linear.app/standard-environments/issue/STA-2108"
  - "https://linear.app/standard-environments/issue/STA-2095"
  - "https://linear.app/standard-environments/issue/STA-2072"
  - "https://linear.app/standard-environments/issue/STA-2048"
---

# ADR-0134: Proxy hosted Eval Planner drafts

## Decision

The app forwards catalog and draft requests under `/refinement/eval-planner`
to the refinement service. Read claims name the caller as owner and do not
permit actions. Create, update and delete require a browser session and an
acting owner claim. Plan identifiers are validated before forwarding.

Trace search and scope changes name a workflow in the signed claim only after
the app verifies that the caller owns it; shared and inaccessible workflows are
not accepted. Scope without a workflow names none. Brief, scaffold and gym
previews use read-only claims and do not notify or commit a change in the app.
Scope, convert and checks use the existing draft mutation and notice path.

The service owns draft contents and checks `request_id` and `expected_version`
on draft changes. The app carries recognized stale-version and repeated-request
conflicts back with a safe summary and an integer version when supplied.

The app sends the owner's `refinement_evals` notice when a draft action may have
changed the service's data. Reads do not send a notice. This uses the existing
live event stream; the app adds no polling.

## GitHub sources

POST `/refinement/eval-planner/plans` creates a blank draft when `sources` is
absent or null. With sources, creation and POST `/plans/{plan_id}/rescan` under
the same prefix require the owner's browser session and use the
[shared scanner](../architectures/repo-sources.md#repository-scans-for-edd-and-eval-planner).
Rescan takes the complete selection and `expected_version`.

The service matches a connection and folder across branch changes. The app
rejects a repeated pair with 422 before scanning, including an omitted folder
and an empty one. A scan sends the connection UUID, repository name, commit
SHA, file map, empty symlink list and optional role. The service joins the
folder to the branch path, so the app sends them separately.

The app holds the scan slot through the write. It replaces service refusal
text on 402, 409 and 422 to avoid quoting source code. Named version conflicts
keep their code and any integer version.

## Workspace

Open `/tasks?section=eval-planner` for the App Library. A `plan` parameter
selects Plan unless `view` is `catalog`, `plan`, `traces`, `convert`, `seeds`
or `previews`. An unrecognized view uses the same default. Changing a draft from
Convert, Seeds or Previews keeps that view.
The workspace checks ID syntax before reading a draft. A malformed ID or a
404 on a draft read, refresh, save or delete shows “Draft not found.” in Plan
without retry, save or delete controls for that draft.

Signed-in owners can create drafts, save a version to the
[Eval library](adr-0132-eval-library-artifacts.md) and confirm deletion.
Retry save repeats the original request UUID, version and scaffold choice
after a lost reply while the workspace stays open. A newer-version conflict
offers Reload draft before the owner tries again.

The App Library and draft controls share the workspace's refinement status
check. The standalone catalog checks availability when it mounts.

Traces lists the owner's workflows and searches the selected workflow's recorded
sessions. A selected session stays in the view until the workflow changes; it
does not change the draft. Convert and Seeds display the selected draft's data.
Previews renders a brief, scaffold or gym for the selected draft and version.
These three views prompt for a draft when none is selected.

## Rollout

The routes need the matching refinement service contract. An installation
without a service address answers 404; a configured service that cannot answer
returns 503.

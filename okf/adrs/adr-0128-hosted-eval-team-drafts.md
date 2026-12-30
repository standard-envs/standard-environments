---
type: adr
title: "ADR-0128: Edit the team for one hosted eval"
description: "Use the round's published build and linked plugins to check a per-eval draft and preview member commands before mapping the workflow."
status: stable
timestamp: "2026-12-29"
tags: [adr, refinement, evaluations, teams]
sources:
  - "services/api/src/ge_api/routers/refinement.py"
  - "services/api/src/ge_api/services/refinement_service.py"
  - "web/src/data/refinement-client.ts"
  - "web/src/app/(app)/tasks/workflows/[workflowId]/rounds/[roundId]/eval/eval-form.tsx"
  - "web/src/app/(app)/tasks/workflows/[workflowId]/rounds/[roundId]/eval/team-editor.tsx"
related:
  - "okf/adrs/adr-0086-refinement-service.md"
  - "okf/architectures/trace-data.md"
links:
  - "https://linear.app/standard-environments/issue/STA-1887"
  - "https://linear.app/standard-environments/issue/STA-1881"
---

# ADR-0128: Edit the team for one hosted eval

## Decision

The workflow owner edits the team for **Map the workflow** on the round's MAC eval form. The tab
stores overrides with the published commit in the viewer's workflow and round
draft. A source change stops the earlier draft from being applied. **Start over**
clears the form's draft.

The app checks that the caller owns the workflow and that the round is not
in a deleting lane. It makes a signed read with the published commit and
typed overrides to the refinement service. The service owns the linked folder
choices, roster validation and member command projection. The picker offers
the repository-relative sources it returned. **Check team** shows command
previews or indexed problems for the submitted draft.

**Map the workflow** sends the typed team changes for this eval. The service
checks them again before queuing, applies them to the eval's own team, and
leaves the saved round team and existing maps intact. The app carries indexed
Start refusals back to the affected rows. A sign-in or key picked for this eval that is no longer
offered shows as Unavailable and holds the start until another is chosen (STA-1921).

## Rollout

The editor needs the STA-1881 service contract. If the service cannot return
an editable baseline, the page shows the check's problems or a read failure.
An untouched form can still map the stored team.

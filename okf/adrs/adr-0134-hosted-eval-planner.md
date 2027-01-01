---
type: adr
title: "ADR-0134: Proxy hosted Eval Planner drafts"
description: "Forward the owner's Eval Planner catalog and draft requests to the refinement service."
status: stable
timestamp: "2027-01-01"
tags: [adr, refinement, evaluations]
sources:
  - "services/api/src/ge_api/routers/refinement_eval_planner.py"
  - "services/api/src/ge_api/services/refinement_claim.py"
  - "services/api/src/ge_api/services/refinement_service.py"
related:
  - "okf/adrs/adr-0086-refinement-service.md"
  - "okf/architectures/live-events.md"
links:
  - "https://linear.app/standard-environments/issue/STA-2072"
  - "https://linear.app/standard-environments/issue/STA-2048"
---

# ADR-0134: Proxy hosted Eval Planner drafts

## Decision

The app forwards catalog and draft requests under `/refinement/eval-planner`
to the refinement service. Read claims name the caller as owner and do not
permit actions. Create, update and delete require a browser session and an
acting owner claim. Plan identifiers are validated before forwarding.

The service owns draft contents and checks `request_id` and `expected_version`
on draft changes. The app carries recognized stale-version and repeated-request
conflicts back with a safe summary and an integer version when supplied.

The app sends the owner's `refinement_evals` notice when a draft action may have
changed the service's data. Reads do not send a notice. This uses the existing
live event stream; the app adds no polling.

## Rollout

The routes need the matching refinement service contract. An installation
without a service address answers 404; a configured service that cannot answer
returns 503. Other Planner actions and its interface are separate work.

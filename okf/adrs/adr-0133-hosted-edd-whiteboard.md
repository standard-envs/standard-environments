---
type: adr
title: "ADR-0133: The app proxies the hosted EDD whiteboard for its owner"
description: "Owner-only /refinement/edd routes forward to the refinement service and tell open pages on commit."
tags: [adr, refinement]
timestamp: "2027-01-01"
status: stable
sources:
  - "services/api/src/ge_api/routers/refinement_edd.py"
  - "services/api/src/ge_api/services/refinement_service.py"
  - "services/api/src/ge_api/services/refinement_claim.py"
related:
  - "okf/adrs/adr-0086-refinement-service.md"
  - "okf/architectures/live-events.md"
links:
  - "https://linear.app/standard-environments/issue/STA-2071"
---

# ADR-0133: The app proxies the hosted EDD whiteboard for its owner

## Decision

The hosted Eval-Driven Development whiteboard lives in the refinement service.
The app reaches it through `/refinement/edd`, which forwards to the service's
`/v1/edd` and adds nothing of its own store.

1. **Owner only.** Each call carries the claim of [ADR-0086](adr-0086-refinement-service.md)
   decision 3 for the caller as owner of no workflow. A read or a preview passes
   `may_act` false, so the service treats it as read-only. A stored change passes
   it true. The signer still refuses action to anyone who is not the owner.
2. **What is stored.** Creating, replacing or deleting a board, and appending an
   iteration, are stored changes. They take a browser session, and on the
   service's answer they queue `refinement_evals:<user id>` through
   `notify_refinement`, which [live events](../architectures/live-events.md)
   delivers on commit. A brief, a validation and a scaffold preview are not
   stored, so they queue nothing.
3. **A missing board.** A board id the service would not store is answered 404
   before the call. The service's own `not_found` for a board is answered 404.
   A 404 that does not say `not_found` stays 503, the app's answer when the
   service has no such address.
4. **Not here yet.** Saving a board into the eval library waits for the artifact
   store. The live sandbox monitor is not part of this proxy.

## Consequences

- An owner signed in with an API key can read a board and cannot change one.
- A page showing boards re-reads on `refinement_evals` for that owner. Nothing
  in this proxy polls.

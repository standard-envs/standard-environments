---
type: adr
title: "ADR-0133: The app proxies the hosted EDD whiteboard for its owner"
description: "Owner-only /refinement/edd routes forward to the refinement service and tell open pages on commit."
tags: [adr, refinement]
timestamp: "2027-01-01"
status: stable
sources:
  - "services/api/src/ge_api/routers/refinement.py"
  - "services/api/src/ge_api/routers/refinement_edd.py"
  - "services/api/src/ge_api/services/refinement_service.py"
  - "services/api/src/ge_api/services/refinement_claim.py"
  - "web/src/app/(app)/tasks/edd/edd-library.tsx"
related:
  - "okf/adrs/adr-0086-refinement-service.md"
  - "okf/architectures/live-events.md"
links:
  - "https://linear.app/standard-environments/issue/STA-2071"
  - "https://linear.app/standard-environments/issue/STA-2104"
  - "https://linear.app/standard-environments/issue/STA-2109"
---

# ADR-0133: The app proxies the hosted EDD whiteboard for its owner

## Decision

The hosted Eval-Driven Development whiteboard lives in the refinement service.
The app reaches it through `/refinement/edd`, which forwards to the service's
`/v1/edd` and adds nothing of its own store.

1. **Owner only.** Each call carries the claim of [ADR-0086](adr-0086-refinement-service.md)
   decision 3 for the caller as owner of no workflow. A read or a preview signs
   `may_act` false. A stored change signs it true, as any owner's claim does.
   `sign` takes `may_act` only to narrow an owner's claim: it stays false for
   anyone who is not the owner.
2. **What is stored.** Creating, updating or deleting a board, and appending an
   iteration, are stored changes. They take a browser session, and on the
   service's answer they queue `refinement_evals:<user id>` through
   `notify_refinement`, which [live events](../architectures/live-events.md)
   delivers on commit.
3. **Previews have their own call.** A brief, a validation and a scaffold preview
   store nothing and queue nothing. They go through `RefinementService.preview`,
   which always sends a POST (an empty object when the browser sent no body),
   always signs a claim that may not act, and passes on the service's 409 or 422
   with its sentence. `read` picks GET or POST by the body and answers 503 for a
   422, so a preview sent through it could go out as a GET or hide a refusal.
4. **Who checks what.** The app checks that a board id in the address is lowercase
   letters, digits, `-` and `_`, starting with a letter or digit, and answers
   404 before the call when it is not. How long an id may be, and the id sent when
   creating a board, are the service's to check; the app passes on its 404 or 422.
   A `port_base` outside 1024-64500 is answered 422 before the call, for a
   validation and a scaffold preview. A validation forwards its other fields as sent.
5. **A missing board.** The service's own `not_found` for a board is answered 404.
   A 404 that does not say `not_found` stays 503, the app's answer when the
   service has no such address.
6. **Saved copies.** Use the [Eval library write routes](adr-0132-eval-library-artifacts.md)
   to save a board with or without its scaffold. The save uses the same board ID
   format and port range as the scaffold preview and requires the owner's browser session.
   The service looks up a repeated `request_id` before it reads the board. The workspace
   therefore repeats a request only after an unconfirmed outcome, and only while the save
   options and the board's `updated_at` are unchanged. A save after an edit gets a new ID.
   The live sandbox monitor is outside this proxy.

## Consequences

- An owner signed in with an API key can read and preview a board and cannot
  change one.
- A page showing boards re-reads on `refinement_evals` for that owner. Nothing
  in this proxy polls.

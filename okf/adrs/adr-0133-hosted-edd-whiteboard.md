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
  - "services/api/src/ge_api/routers/refinement_repo_scan.py"
  - "services/api/src/ge_api/services/refinement_service.py"
  - "services/api/src/ge_api/services/refinement_claim.py"
  - "web/src/app/(app)/tasks/edd/edd-library.tsx"
  - "web/src/app/(app)/tasks/edd/edd-agent-loop-view.tsx"
  - "web/src/app/(app)/tasks/edd/edd-architecture-bar.tsx"
  - "web/src/app/(app)/tasks/edd/edd-board-view.tsx"
  - "web/src/app/(app)/tasks/edd/edd-drafts.tsx"
  - "web/src/app/(app)/tasks/edd/edd-handoff-modal.tsx"
  - "web/src/app/(app)/tasks/edd/edd-repos-panel.tsx"
  - "web/src/app/(app)/tasks/edd/edd-scaffold-modal.tsx"
  - "web/src/app/(app)/tasks/edd/edd-seed-view.tsx"
  - "web/src/components/repo-imports.tsx"
  - "web/src/app/(app)/tasks/edd/edd-types.ts"
  - "web/src/app/(app)/tasks/edd/edd-workspace.tsx"
related:
  - "okf/adrs/adr-0086-refinement-service.md"
  - "okf/architectures/live-events.md"
  - "okf/adrs/adr-0131-authorized-repository-tree-scans.md"
links:
  - "https://linear.app/standard-environments/issue/STA-2071"
  - "https://linear.app/standard-environments/issue/STA-2104"
  - "https://linear.app/standard-environments/issue/STA-2109"
  - "https://linear.app/standard-environments/issue/STA-2089"
  - "https://linear.app/standard-environments/issue/STA-2113"
  - "https://linear.app/standard-environments/issue/STA-2116"
  - "https://linear.app/standard-environments/issue/STA-2119"
  - "https://linear.app/standard-environments/issue/STA-2126"
  - "https://linear.app/standard-environments/issue/STA-2128"
  - "https://linear.app/standard-environments/issue/STA-2184"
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
2. **Stored changes** require a browser session. They include board creation,
   updates, deletion, iterations, repository scans, generation and repository
   removal. Each EDD write opts into `notify_on_ok` so even an unreadable 200
   without a change header queues `refinement_evals:<user id>` once before
   decoding. [Live events](../architectures/live-events.md) delivers it on commit.
3. **Previews have their own call.** A brief, a validation and a scaffold preview
   store nothing and queue nothing. They go through `RefinementService.preview`,
   which always sends a POST (an empty object when the browser sent no body),
   always signs a claim that may not act, and passes on the service's 409 or 422
   with a filtered sentence. By default, `read` picks GET or POST by the body
   and answers 503 for a 422, so a preview sent through it could go out as a GET
   or hide a refusal.
4. **Who checks what.** The app checks that a board id in the address is lowercase
   letters, digits, `-` and `_`, starting with a letter or digit, and answers
   404 before the call when it is not. How long an id may be, and the id sent when
   creating a board, are the service's to check. A refused create can return 422.
   A `port_base` outside 1024-64500 is answered 422 before the call, for a
   validation and a scaffold preview. A validation forwards its other fields as sent.
5. **A missing board.** The service's own `not_found` for a board is answered 404.
   On routes with a missing-record message the client also recognizes
   `file_gone` as 404. An unrecognized service 404 becomes 503.
6. **GitHub repositories** come from the caller's own connections, even for
   admins. Under `/boards/{board_id}`, POST `repos/scan-repo` refreshes one shelf
   entry via `repos/scan-tree`. POST `generate` sends 1 to 100
   [scanned trees](../architectures/repo-sources.md#repository-scans-for-edd-and-eval-planner)
   to `generate-from-trees` in one whole-board request. Generation rejects a repeated
   source, branch and folder combination with 422 before scanning. An empty folder
   and an omitted folder both select the root. Roles and notes do not distinguish
   selections. Generation accepts up to 20 distinct source and `ref` pairs.
   Omitting `ref` and naming the default branch count separately. More pairs
   return 422 before source lookup. Each source gets one access check, one
   lookup per branch name and one archive per distinct commit. The service
   receives the trees in request order.
   Both POST routes use a fixed message
   for a service refusal with status 402, 409 or 422 because a summary could quote code.
   DELETE `repos/{repo_id}` takes the board's repository ID. It starts with an
   ASCII letter or digit and may also contain dots, hyphens and underscores.
   Invalid characters give 404. The service checks length.
   In Hub, the Repositories panel lists attachments and discovery counts for readers and writers.
   It displays the stored GitHub branch and folder when available. Writers scan a connected
   repository at its default or a named branch and an optional relative subfolder, and confirm
   removal by attachment. Blank Branch or Subfolder values are trimmed and omitted so the request
   targets GitHub's default branch or the repository root; nonblank Subfolder values keep nested
   slashes and inner spaces. Path, seed, board, architecture and
   iteration drafts and in-progress board changes block repository writes. An open Delete board
   confirmation blocks repository writes for its target. A repository write also blocks Confirm
   delete for that board until it finishes, even if the viewer has switched boards. A repository
   write suspends the selected board's edit controls and library submission until it answers.
   Success publishes the returned board and refreshes the detail and list. On a 404 or 409 the write
   keeps the board locked until both reads settle, even if the viewer switches boards. Refusals appear
   in the panel while the board remains open.
   Restoring the iteration form's saved values clears its draft guard.

   **Generate board from repos** requires at least one attachment. Writers review the
   connected GitHub name for each source ID and the branch and folder from its stored
   path. A missing selection or connection blocks generation and leaves removal available.
   Adding a deleted source again creates a new source ID. Remove the old attachment
   and scan the current connection to include the repository again.
   Confirmation compares the ordered source IDs, names, branches and folders with the
   review. A mismatch requires another review.

   `useRepoSources` accepts a Zero list immediately unless a write has expired.
   While waiting for Zero or refreshing through REST, the panel suspends generation
   even with cached rows. A failed REST read offers Retry. A matching answer lets the
   writer continue the open review.
7. **Scan capacity.** Both POST routes that scan repositories hold one
   [scanner slot](adr-0131-authorized-repository-tree-scans.md) through the
   refinement write. They return 429 if the owner or process is busy and 503
   if GitHub is unconfigured. The scanner shares the archive expansion allowance
   across the request and returns 422 if the combined archives exceed it.
   The app counts notes across the request before scanning. If notes alone
   exceed 8,000,000 characters, it returns 422 before looking up a connection.
   Each eligible file adds its path and text to that count. Exceeding the
   character budget or 5,000 files returns 422 before any trees reach the
   service. The service also checks each tree and note separately.
8. **Saved copies.** Use the [Eval library write routes](adr-0132-eval-library-artifacts.md)
   to save a board with or without its scaffold. The save uses the same board ID
   format and port range as the scaffold preview and requires the owner's browser session.
   The service looks up a repeated `request_id` before it reads the board. The workspace
   therefore repeats a request only after an unconfirmed outcome, and only while the save
   options and the board's `updated_at` are unchanged. A save after an edit gets a new ID.
   In Validate & Compose, **Pull locally with CLI** displays `Open saved artifact` and the
   revision-pinned `se eval pull` command only once the board has a valid saved artifact;
   before the first save it asks the user to save first and offers **Save to library**.
   In Seed First, nodes with `state_pack` read the caller's saved `state-packs` artifacts
   on demand (keeping the list live via `refinement_evals`, with pagination and retry) while
   leaving `State Pack ID` editable for manual or unlisted IDs.
   The live sandbox monitor is outside this proxy.

9. **Board-first shell, architecture bar, and Eval Planner handoff.** `/tasks?section=edd`
   opens on `Board` by default (`Board` → `Paths & Probes` → `Seed First` → `Agent Loop & QA`)
   with live tab count badges (`Board`, `Paths & Probes`, `Agent Loop & QA`), board picker counts
   (`{name} ({node_count} nodes · {iteration_count} runs)` when returned by the list endpoint),
   header actions (`Generate from Repos`, Architecture toggle, `Validate & Compose`, `Brief`,
   `Create Eval Plan`, `Save to Evals` / `Update in Evals`, `Delete board`), and a subnav strip
   showing the clickable `Saved in Evals · rev <8> →` link, `generation_summary` chip, and
   `board.goal`. `New EDD board` offers clickable template cards with summaries, runtime notes,
   safe http(s) GitHub links, and an optional `template_repo` field sent to `POST /refinement/edd/boards`.
   The collapsible **Agent Architecture & Model Track** drawer (`edd-architecture-bar.tsx`)
   renders all service templates, 6 architecture fields, and the 3-step Model Roadmap persisted
   via `PUT /refinement/edd/boards/{board_id}` (merging only changed fields over a fresh read
   while keeping untouched keys), plus **Drop starter agent on board**, which merges template
   `suggested_nodes` and `suggested_edges` into the board draft without duplicating IDs and
   switches to `Board`; read-only viewers can open and inspect the drawer with write controls
   disabled or hidden. Writers can add, edit and delete nodes (label, kind, runtime mode,
   description) and edges (source, target, kind, label) directly in the Hub Board view; saving
   sends merged `graph.nodes` and `graph.edges` through `PUT /refinement/edd/boards/{board_id}`
   and drops edges and scenario path references for deleted nodes. Writers can also launch
   **Create Eval Plan** from a loaded board to create a new draft via
   [Eval Planner](adr-0134-hosted-eval-planner.md) seeded with the board's name,
   goal, and optional deduplicated connected GitHub repository selections, then
   navigate to `/tasks?section=eval-planner&plan=<id>&view=plan`.

## Consequences

- An owner signed in with an API key can read and preview a board and cannot
  change one.
- The owner's eval list and eval detail page subscribe to `refinement_evals`.
  The proxy sends notices without polling.

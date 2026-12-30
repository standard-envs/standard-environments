---
type: adr
title: "ADR-0124: Every page reads from Zero, the API keeps the writes"
description: "Page display reads come from authorized Zero projections. The API keeps writes, session and token exchange, file bytes, live discovery, ranked search, event transports and programmatic clients."
tags: [adr, zero, display]
timestamp: "2026-12-30"
sources:
  - "web/src/app/(app)/layout.tsx"
  - "web/src/lib/early-mint.ts"
  - "web/src/lib/live-events.tsx"
  - "web/src/data/trial-stream.ts"
  - "services/api/src/ge_api/routers/identity.py"
  - "services/api/src/ge_api/routers/sync_reads.py"
  - "services/api/src/ge_api/routers/trials.py"
  - "services/api/src/ge_api/routers/agents.py"
  - "services/api/src/ge_api/routers/judges.py"
  - "services/api/src/ge_api/services/judge_catalogs.py"
  - "services/api/src/ge_api/routers/tasks.py"
  - "services/api/src/ge_api/routers/task_qa_sessions.py"
  - "services/api/src/ge_api/services/trial_artifacts.py"
  - "services/api/src/ge_api/services/dataset_filters.py"
  - "packages/ge-core/src/ge_core/adapters/provider_http_catalogs.py"
  - "cli/src/ge_cli/_task_io.py"
  - "packages/plugins/run-analysis/src/scripts/ra_fetch.py"
status: stable
related:
  - "okf/adrs/adr-0027-harness-catalog-through-zero.md"
  - "okf/adrs/adr-0049-leaderboard-first-read.md"
  - "okf/adrs/adr-0061-public-analyze-boards.md"
  - "okf/adrs/adr-0119-ranked-dual-tantivy-search.md"
  - "okf/architectures/zero-display-sync.md"
  - "okf/architectures/live-events.md"
links:
  - "https://linear.app/standard-environments/issue/STA-1867"
  - "https://linear.app/standard-environments/issue/STA-1915"
  - "https://linear.app/standard-environments/issue/STA-1916"
  - "https://linear.app/standard-environments/issue/STA-1354"
---

# ADR-0124: Every page reads from Zero, the API keeps the writes

## Context

Page reads of stored data grew up route by route, some through Zero and some
still through the API, and the research audit behind
[STA-1916](https://linear.app/standard-environments/issue/STA-1916) found no
written rule for which is which. The ruling this records settles it.

## Decision

The decision is accepted and its rollout is open: a reader sees `stable` here
for the rule, and the Rollout section for the reads that still move.

Recorded from the principal's ruling on
[STA-1867](https://linear.app/standard-environments/issue/STA-1867)
(2026-12-29 23:25 UTC): every page reads from Zero, and the API keeps the writes.

A page's display of persisted data comes from an authorized Zero projection:
first paint, paging, a filter or tab change, and an event-driven refresh alike.
Where a stored row already gives the same answer, the page reads that row.
A derived fact is computed at the write or event that owns it and stored there,
keeping its authorization, ordering, totals and the difference between a known
empty result and a missing one. The write itself stays the API's: the same
transaction commits the row and its acknowledgement.

Code rules 10–13 in CLAUDE.md apply as written: a page waits for an event, the
only recurring recovery is the one shared batched reconcile, a new cap needs a
recorded incident, and no API or worker process holds application data in
memory across requests. The browser's event path is in
[live events](../architectures/live-events.md), "Rules this sets for users".

## Existing contracts this keeps

- **Visibility and withdrawal.** A row reaches a viewer through the visibility
  keys already applied at delivery, and a withdrawn row clears. Server
  authorization stays at the command and at any external boundary.
- **Signed-out reads.** A signed-out page that shows stored data uses an
  explicit public projection, as the landing Benchmarks page does
  ([zero display sync](../architectures/zero-display-sync.md), lines 845–855).
  Being reachable while signed out is not by itself an exception.
- **Transitional fallback.** The cold, unsupported and revocation fallback
  audited in [ADR-0049](adr-0049-leaderboard-first-read.md) (lines 38–83) and
  [ADR-0061](adr-0061-public-analyze-boards.md) (lines 183–229) stays while each
  reader moves. Pending, a real empty result, withheld and access denied stay
  distinct. A fallback that continues for a stored page names its path and the
  condition that ends it.
- **Release order.** Publication changes follow
  [STA-1354](https://linear.app/standard-environments/issue/STA-1354) first,
  then [STA-1149](https://linear.app/standard-environments/issue/STA-1149) and
  [STA-1217](https://linear.app/standard-environments/issue/STA-1217) together,
  then [STA-870](https://linear.app/standard-environments/issue/STA-870) and the
  remaining readers of
  [STA-1034](https://linear.app/standard-environments/issue/STA-1034). The
  remaining page reads still served by the API move after those, worst first,
  and each one is measured before it is moved.

## Exceptions

These are boundaries the API keeps. Each is the boundary itself: a mixed
endpoint earns no exception for the stored rows it also returns. `GET /agents`
(`services/api/src/ge_api/routers/agents.py`, lines 92–189) and
`GET /judges/models` (`services/api/src/ge_api/routers/judges.py`) both mix
stored display with live discovery, and their stored rows
move to Zero like any other stored display.

| Boundary | What stays at the API | Why |
| --- | --- | --- |
| Session, identity verification and the Zero token exchange | The app layout resolves the verified session before any protected read (`web/src/app/(app)/layout.tsx`, lines 17–48). `GET /identity/current` answers API clients (`services/api/src/ge_api/routers/identity.py`, lines 22–47). `POST /sync/token` mints the five-minute replica token (`services/api/src/ge_api/routers/sync_reads.py`, lines 9–32), which the early mint posts to (`web/src/lib/early-mint.ts`, line 12). | The session is verified and the authorization minted before a protected Zero read. Ordinary profile fields still read from Zero. |
| File and stream bytes, and the current protected inventory | `GET /trials/{id}/artifacts` resolves the local, retained and original trees and pages them (`services/api/src/ge_api/routers/trials.py`, lines 1668–1708). The scrubbed output download (`services/api/src/ge_api/routers/trials.py`, lines 1793–1820), the trace download (`web/src/data/trial-stream.ts`, lines 830–850) and the listing that opens archives and applies the run's scrubber (`services/api/src/ge_api/services/trial_artifacts.py`, lines 2084–2128) stay here. | The object, the archive and the live stream, with request-time access and scrub rules, stay at the API. A vetted immutable summary or sanitized manifest can still move to Zero. |
| Live service discovery, probes and admission | `POST /agents/reprobe` re-probes stale public endpoints (`services/api/src/ge_api/routers/agents.py`, lines 76–89). The live branches of the model catalog adapters, reached from roster and judge selection (`services/api/src/ge_api/routers/agents.py`, lines 129–174; `services/api/src/ge_api/services/judge_catalogs.py`, `build_judge_catalogs`), list from the provider when no stored display answers (`packages/ge-core/src/ge_core/adapters/provider_http_catalogs.py`, lines 236–272). Launch admission stays server-side. | The API and the worker hold the credentials and talk to providers. Safe persisted registry and discovery results are projected, as the harness catalog is ([ADR-0027](adr-0027-harness-catalog-through-zero.md), lines 51–105). |
| Ranked index-backed search | Public task-text matches in `GET /tasks?q=…` come from the index while private matches come from PostgreSQL (`services/api/src/ge_api/routers/tasks.py`, lines 225–244). Legacy `GET /datasets` task search takes its counts and task ids from the same index (`services/api/src/ge_api/services/dataset_filters.py`, lines 156–193). [ADR-0119](adr-0119-ranked-dual-tantivy-search.md) (lines 24–41) makes ranked search its own API contract. | Positional ranked lookup stays in Tantivy with PostgreSQL authorization. Browsing and simple authorized views stay on Zero. |
| Interactive operation and event transports | The browser live stream (`web/src/lib/live-events.tsx`, line 80) and the Task QA event stream (`services/api/src/ge_api/routers/task_qa_sessions.py`, lines 564–572). A command preflight that checks current authorization or needs an authoritative operational answer. The Task QA export (`services/api/src/ge_api/routers/task_qa_sessions.py`, lines 682–693) returns the stored conversation through `read_session`, so its stored display moves to Zero like any other stored row; the export action itself stays. | The protocol and the operation stay at the API. Persisted selection and display data that a preflight or an export also returns moves once its parity is shown. |
| CLI and programmatic clients | The CLI's task resolution reads `GET /tasks` (`cli/src/ge_cli/_task_io.py`, lines 215–233). The run-analysis plugin lists run groups with `GET /run-groups` (`packages/plugins/run-analysis/src/scripts/ra_fetch.py`, lines 161–173). | Moving a browser read to Zero leaves the API contract these clients call in place. |

## Rollout

No new work comes from this record. The sequence above is the one the ruling
sets, and the display-sync note
([zero display sync](../architectures/zero-display-sync.md)) is where each
reader's current source is described. A page read that still reaches the API
for stored data is a migration, measured on its own path before it moves, and
it lands under this rule rather than under a new exception.

STA-1920 P2 stores [judge sources](../schemas/agent-roster.md#stored-judge-sources-sta-1920-p2)
from the same builder as REST. STA-1920 P3 moves the judge picker to them:
`judgeSources.own` returns the token owner's rows while both of the account's
rebuild marks are clear, and `GET /judges/models` answers when Zero has no whole
catalog ([zero display sync](../architectures/zero-display-sync.md)). While Zero
answers, the endpoint re-probe that GET queued goes through `POST /agents/reprobe`.

STA-870 moves the Run scores tab. `customBenchmarks.rounds` returns a published
benchmark's public answer and `customBenchmarks.authorizedRounds` the answer stored for
the owner, operators, sharees or organization members. `GET /custom-benchmarks/{id}/rounds`
answers the tab when neither has a page
([zero display sync](../architectures/zero-display-sync.md#custom-benchmark-run-scores)).

STA-881 moves stored Standard and Model leaderboard pages and their evidence
to Zero for [eligible direct shares](adr-0129-reader-page-grants.md#delivery-through-zero).
The browser prefers the reader page to an authorized owner page. REST still
handles unsupported selections and missing or withdrawn pages.

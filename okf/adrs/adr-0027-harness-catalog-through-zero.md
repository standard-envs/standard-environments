---
type: adr
title: "ADR-0027: The Harness Catalog Reaches the Web as Stored Rows, Rewritten at Start Only Where They Changed"
description: "The harness catalog, built from installed code, is stored in harness_catalog at each API start with Zero enabled, rewriting only rows whose digest moved; each row says why each source view cannot be browsed here, and the harness pages read it through Zero with REST as the fallback."
tags:
  - adr
  - harnesses
  - zero
  - display
timestamp: "2026-12-09"
status: stable
related:
  - "okf/architectures/harness-library.md"
  - "okf/architectures/zero-display-sync.md"
  - "okf/architectures/harbor-harness-matrix.md"
depends_on:
  - "okf/architectures/zero-display-sync.md"
links:
  - "https://linear.app/standard-environments/issue/STA-470"
  - "https://linear.app/standard-environments/issue/STA-463"
---

# ADR-0027: The Harness Catalog Reaches the Web as Stored Rows, Rewritten at Start Only Where They Changed

## Status

Accepted on 2026-12-09: the team orchestrator approved the STA-470 plan, in the run the principal started to
build the Performance project's tickets (STA-470).

## Date

2026-12-09

## Context

`/harnesses` and `/harnesses/<name>` read `GET /agents/catalog` on every visit, and the catalog is
built from installed code (Harbor's factory and `okf/agents/catalog.json`), so it changes only with a
release. The source page opened every harness on its original view, and 20 originals cannot be browsed
here: 18 Harbor built-ins such as `claude-code` opened on a 404 shown as a warning, and the two Hugging Face
originals (`pathology-json-agent`, `digital-hospital-role-agent`) on the muted outside-GitHub notice. Those
two have no Harbor adapter either, and 12 benchmark harnesses have an original but no adapter.

## Decision

1. **Stored rows.** `harness_catalog` holds one row per catalog entry: the item, its list position, and a
   digest over both plus the reasons below. With Zero enabled, each API start builds the catalog and,
   under a table lock, upserts only rows whose digest moved and deletes entries no longer built, so an
   unchanged catalog writes nothing. A start whose Harbor discovery is degraded removes the rows instead.
   A start whose write fails hands it to the start-pass retry (`retry_beside`), which writes again on a
   doubling wait until one succeeds; until then the earlier rows stay.
2. **Two reasons, not one flag.** Each row records why its original and its adapter view cannot be
   browsed here (`original_unavailable`, `adapter_unavailable`): the tree route's own refusal, or the
   import failure of a Harbor agent whose module does not load. `GET /agents/catalog` returns them too.
3. **Zero first.** `useAgentCatalog` answers from `harnesses.catalog` and asks REST only when Zero is off,
   its read is withdrawn, the table has no rows, or a row fails the wire schema; the launch selectors share the hook.
4. **Default view.** With no view in the address, the source page opens on the adapter only when the
   original cannot be browsed and the adapter can, else on the original. A view with a reason shows it
   as muted status, requests no tree, and counts as the page's settled content for `page_load`.

## Alternatives considered

- **One digest for the whole catalog.** A single changed entry would rewrite all 74 rows and send Zero
  74 changes; a digest per row rewrites only what moved and still writes nothing when nothing did.
- **One "original can be browsed" flag.** It would send the two Hugging Face harnesses to an adapter
  that does not exist and leave the 14 adapter-less views on a warning 404.
- **REST with a longer browser cache.** Still a REST read where a stored row and its event exist.

## Consequences

- A start whose Harbor discovery is degraded (an agent class failed to load) removes the stored rows
  instead of storing the failure, so the pages read REST, which retries discovery itself, until a start
  with a confirmed discovery writes the catalog again; no timer re-checks it.
- A failed start write is retried only after the failure, on the shared start-pass backoff, because no
  later path writes the rows and Zero would otherwise serve the earlier catalog until another start.
- The last start wins, so a rollback's start, or any later start of older code, restores the catalog that
  code builds until a newer start.
- With Zero off, REST answers as before, with the same two reasons.

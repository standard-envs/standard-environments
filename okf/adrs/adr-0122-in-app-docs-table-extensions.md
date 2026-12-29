---
type: adr
title: "ADR-0122: Render-only extension slot for in-app documentation tables"
description: "Add a neutral render-only extension slot beneath top-level tables in the signed-in published DocsReader, with an empty default component and no changes to public SSR or stored guide schemas."
resource: "web/src/components/docs/docs-table-extension.tsx"
tags:
  - adr
  - documentation
  - web
status: stable
timestamp: "2026-12-29"
sources:
  - "web/src/components/docs/docs-table-extension.tsx"
  - "web/src/components/docs/docs-blocks.tsx"
  - "web/src/components/docs/docs-reader.tsx"
  - "services/api/src/ge_api/docs_seed/billing.json"
related:
  - "okf/adrs/adr-0062-public-core-private-hosted-boundary.md"
  - "okf/adrs/adr-0111-public-guides-from-checked-in-files.md"
  - "okf/architectures/docs-rendering.md"
  - "okf/architectures/docs-authoring.md"
links:
  - "https://linear.app/standard-environments/issue/STA-1910"
---

# ADR-0122: Render-only extension slot for in-app documentation tables

## Context

Some deployments want to display live deployment-owned data beside a guide table
in the signed-in documentation reader while keeping checked-in guides static
and free of commercial or deployment-specific logic
([ADR-0062](adr-0062-public-core-private-hosted-boundary.md),
[ADR-0111](adr-0111-public-guides-from-checked-in-files.md)).

## Decision

1. **Neutral default module.** `web/src/components/docs/docs-table-extension.tsx`
   exports `DocsTableExtensionProps` (`{ slug: string; blockId: string }`) and
   `DocsTableExtension`, which returns `null`, imports nothing, and performs no
   network request. A deployment that needs table add-ons may replace that single
   module at web assembly time.
2. **Optional top-level callback on `DocsBlocks`.** `DocsBlocks` accepts an
   optional `renderAfterTable?: (blockId: string) => ReactNode` callback and
   wraps each top-level `table` block (whose `content` is a non-array table
   object) in a `Fragment` keyed by `block.id`, rendering any non-nullish,
   non-false output immediately after the table wrapper. It avoids synthetic
   sibling keys, does not pass the callback to nested child blocks, and
   preserves the table's block ID, stored content, sibling order, and discussion
   control.
3. **Signed-in reader opt-in only.** Only the signed-in published `DocsReader`
   (`web/src/components/docs/docs-reader.tsx`) supplies `renderAfterTable`,
   passing the active page's `slug` and each table's `blockId`. Public SSR
   (`/docs/[slug]`), preview, revision history, and suggestion renderers omit
   `renderAfterTable` and never import `docs-table-extension.tsx`.
4. **Guide cross-link.** The Billing guide's **Sandboxes and paid downloads**
   section links to `/docs/sandboxes?docsBlock=sandboxes-sizes-table` so readers
   can jump directly to the static `Sizes` table anchor (and any deployment
   extension attached beneath it in the signed-in reader).

## Alternatives considered

- **Add a new persisted block type.** Rejected: would require changing the API
  block allowlist, visual editor, and static public projection for data the
  stored guide does not own.
- **Replace the entire `DocsReader` module at build time.** Rejected: broader
  override surface than needed and risks drifting from core reader updates.

## Consequences

- Public core carries zero pricing or deployment-specific logic and no new API
  route or migration.
- When no override is assembled, the rendered DOM of every table block is
  unchanged.
- Public `/docs/[slug]` pages continue to render static guide HTML with zero
  runtime requests.

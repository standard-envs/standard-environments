---
type: architecture
title: "Documentation rendering"
description: "Typed documentation reads and safe rendering of persisted blocks."
resource: "web/src/data/docs-client.ts"
status: draft
tags: [architecture, web, documentation]
related:
  - "okf/architectures/in-app-docs.md"
covers:
  - "web/src/data/docs-client.ts"
  - "web/src/components/docs/docs-blocks.tsx"
  - "web/src/components/docs/docs-diagram.tsx"
---

# Documentation rendering

The typed client validates page and hierarchy responses before use and preserves
cancellation while reading response bodies and reports validation details through
the shared API error policy. The block renderer preserves anchors, line breaks,
table headers, widths and merged cells; each block’s styles stay separate from
its nested children. Empty table cells default to empty content. Consecutive bullet and
numbered items use accessible lists, legacy toggleable headings provide disclosures,
and read-only checklist controls expose their
checked state. Invalid preview spans are limited before table layout, and invalid
numbered-list starts continue the current sequence. An overlapping preview span
does not release a longer occupied rowspan early. Links with backslashes or ASCII control characters
are rejected and render as text; image URLs must name
the authenticated documentation image route. An image with its preview disabled is a link and is
not fetched until opened. Preview images use at most two active loads, with
three failure-only retries and an explicit retry control after exhaustion.

Mermaid diagrams render locally into sanitized SVG images. Configuration
directives, embedded resources and unsafe CSS are rejected; ordinary color rules
remain supported. Plain diagram labels, including round and diamond nodes, and descriptions may
contain web addresses and words such as
data or file;
resource directives remain rejected before rendering. An attribute mixing local
and external URLs is removed whole;
local-only markers remain. A failed runtime load can be retried by a later diagram;
invalid diagrams retain their source as a readable fallback.

---
type: architecture
title: "Documentation rendering"
description: "Typed documentation reads and safe rendering of persisted blocks."
resource: "web/src/data/docs-client.ts"
status: draft
tags: [architecture, web, documentation]
covers:
  - "web/src/data/docs-client.ts"
  - "web/src/components/docs/docs-blocks.tsx"
  - "web/src/components/docs/docs-diagram.tsx"
---

# Documentation rendering

The typed client validates page and hierarchy responses before use. The shared
block renderer preserves block anchors, formatted text, table headers, widths and
merged cells. Read-only checklist controls expose their checked state. Invalid preview spans are limited before table layout. Image URLs
must name the authenticated documentation image route.

Mermaid diagrams render locally into sanitized SVG images. Configuration
directives, embedded resources and unsafe CSS are rejected; ordinary color rules
remain supported. Invalid diagrams retain their source as a readable fallback.

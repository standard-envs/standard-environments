---
version: 1
slug: "web-src-components-docs-docs-reader-tsx"
primary_target: "web/src/components/docs/docs-reader.tsx"
related_targets: ["web/src/components/docs/docs-dock.tsx","web/src/components/docs/docs-reader.module.css"]
---

# Documentation reader

Mode: Read.

Scope: The documentation pane, including its navigation, controls and feedback. The principal requested smaller text and less spacing across the docs, plus persistent guide navigation with manual arrow collapse.

Direction: Pale neutral gray document paper with charcoal ink. The guide rail and toolbar sit one tonal step deeper; a dark warm stone accent marks links and selection. The adjoining app retains its existing workbench palette.

Use scene: A signed-in reader consults a guide alongside the app while inspecting or configuring an evaluation. Clear text and familiar document contrast matter more than interface color.

Constraints: Preserve source content, pane behavior and the reader modal breakpoint. Use 14px body text at 1.6 line height, 24px titles, 20/18/16px section headings, 13px guide links and 12px metadata; cap prose at 72ch and reduce padding. Guide navigation stays available until manually collapsed. Text and placeholders need 4.5:1 contrast; focus and controls need 3:1. Status colors retain meaning on paper.

Verification: Native Safari verified the reader, collapse/expand, feedback contrast, two-way app following, pointer resizing and an 800px modal viewport. Physical mobile hardware is unavailable and is reported separately.

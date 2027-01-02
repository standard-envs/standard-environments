---
type: adr
title: "ADR-0131: HeroUI v3's default theme supplies the app's neutral colors"
description: "Our color names alias HeroUI's variables on every theme element, and globals.css sets only the colors we change, so light and dark are flat, neutral and readable."
resource: "web/src/app/globals.css"
tags: [adr, frontend, design, theme, accessibility]
timestamp: "2027-01-02"
status: stable
sources:
  - "web/src/app/globals.css"
  - "web/src/lib/theme-contrast.test.ts"
  - "web/src/components/docs/docs-surface.module.css"
  - "DESIGN.md"
related:
  - "okf/architectures/ui-lab-consoles.md"
  - "okf/runbooks/motion-graphics.md"
links:
  - "https://linear.app/standard-environments/issue/STA-2047/refresh-ui-with-heroui-v3-and-simplify-navigation"
  - "https://linear.app/standard-environments/issue/STA-2059"
  - "https://linear.app/standard-environments/issue/STA-2137"
---

# ADR-0131: HeroUI v3's default theme supplies the app's neutral colors

## Context

The app installed HeroUI v3 but overwrote its colors with a blue-tinted set of its own, then added
gradients, glows, blur and wide shadows. The principal asked for a neutral gray and white light mode
with no fading, and clean, simple surfaces in both modes (STA-2047). They approved the "STA-2047
Design & Navigation Refresh Plan (HeroUI v3)" on 2027-01-01, with HeroUI's near-black dark mode.

## Decision

1. **HeroUI owns the neutrals.** `--bg`, `--panel`, `--elev`, `--elev2`, `--text` and `--border-soft`
   are aliases of HeroUI's variables, and `--border` is HeroUI's own. A HeroUI upgrade that changes a
   neutral changes the app.
2. **Aliases sit on `:root, [data-theme]`.** An element inside the page can set `data-theme="light"`
   and every alias and mixed color is worked out again there. White paper and the docs reader do this
   in dark mode instead of restating the light palette.
3. **We set only what HeroUI's values do not give us:** two text strengths, a visible field border, state
   text colors, source code colors, a soft blue for secondary buttons (`--action-soft`), a table row
   hover that keeps links readable (`--row-hover`), and a blue and a red dark enough for a white label.
   HeroUI's own are 3.59:1 (blue) and 3.48:1 (light red), under the 4.5:1 WCAG AA asks for. Hover on
   the blue and red darkens, where HeroUI lightens. We also set colors HeroUI has no name for: the
   scrim, the entity and chart palettes, and the EDD whiteboard's note paper and edge
   (`--note-paper`, `--note-edge`, STA-2214).
4. **Fill and text take different shades.** `bg-accent` and `bg-danger` are the solid fills.
   `text-accent` and `text-danger` read `--accent-soft-foreground` and `--err`, through
   `--text-color-*` in `@theme`. CSS that colors text or icons uses those variables directly.
5. **Surfaces are flat.** A card is a fill and HeroUI's hairline shadow. A table takes the card fill and
   its `thead` the gray one from rules with no specificity in the base layer, so one that needs another
   fill sets it with a class (STA-2150).
6. **Buttons and chips are pills.** In `ui/button.tsx`, secondary actions use a blue label on a solid
   soft blue fill, and neutral actions stay gray (STA-2137, 2027-01-01). A soft danger button uses a
   10% red wash on hover to keep its label legible on dark surfaces.

## Consequences

- The root element must name its theme. HeroUI's bare `:root` is light, so the root layout,
  `global-error.tsx` and the `motion/` entry each set `data-theme="dark"`.
- A new white paper element needs both the `paper` class and `data-theme="light"`.
- `theme-contrast.test.ts` reads HeroUI's installed file with ours. It fails when an upgrade or an
  edit drops text below 4.5:1 or a field border below 3:1, or when a paper element names no theme.
- HeroUI's `input.css` is not imported, because its `.input` class would restyle ours. Neither is its
  `base.css`, which sets every element's border color, so `globals.css` sets the one variable from
  it that modals and drawers read, `--z-index-overlay`.

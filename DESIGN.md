---
name: Standard Environments
description: Enterprise evaluations system and community benchmark platform
colors:
  night-slate: "oklch(0.235 0.012 242)"
  slate-panel: "oklch(0.27 0.015 242)"
  slate-raised: "oklch(0.305 0.018 242)"
  slate-raised-2: "oklch(0.34 0.018 242)"
  slate-border: "oklch(0.43 0.025 238)"
  slate-border-soft: "oklch(0.355 0.018 240)"
  frost-text: "oklch(0.965 0.012 232)"
  frost-muted: "oklch(0.85 0.02 234)"
  frost-faint: "oklch(0.77 0.018 235)"
  signal-sky: "oklch(0.79 0.125 230)"
  signal-sky-ink: "oklch(0.16 0.025 235)"
  paper: "oklch(1 0 0)"
  paper-wash: "oklch(0.975 0.004 240)"
  paper-rule: "oklch(0.9 0.006 240)"
  ink: "oklch(0.14 0.012 250)"
  ink-muted: "oklch(0.22 0.012 250)"
  ink-link: "oklch(0.48 0.13 235)"
  pass-green: "#4ac26b"
  fail-coral: "#f68079"
  caution-amber: "#d6a53a"
  model-violet: "#b197fc"
  cost-cyan: "#56cfe1"
  pass-green-ink: "#197a35"
  fail-red-ink: "#cd222e"
  caution-amber-ink: "#8f6000"
  chart-aqua: "oklch(0.76 0.1 220)"
  chart-teal: "oklch(0.78 0.1 170)"
  chart-amber: "oklch(0.84 0.11 80)"
  chart-rose: "oklch(0.78 0.1 355)"
  chart-lime: "oklch(0.86 0.1 140)"
  chart-peach: "oklch(0.82 0.08 50)"
  chart-violet: "oklch(0.75 0.1 295)"
  paper-mat: "oklch(0.3 0.013 242)"
typography:
  title:
    fontFamily: "-apple-system, BlinkMacSystemFont, Segoe UI, Inter, sans-serif"
    fontSize: "22px"
    fontWeight: 600
    lineHeight: 1.3
  headline:
    fontFamily: "-apple-system, BlinkMacSystemFont, Segoe UI, Inter, sans-serif"
    fontSize: "14px"
    fontWeight: 600
    lineHeight: 1.4
  body:
    fontFamily: "-apple-system, BlinkMacSystemFont, Segoe UI, Inter, sans-serif"
    fontSize: "15px"
    fontWeight: 500
    lineHeight: 1.5
  label:
    fontFamily: "-apple-system, BlinkMacSystemFont, Segoe UI, Inter, sans-serif"
    fontSize: "12px"
    fontWeight: 600
    letterSpacing: "0.07em"
  data:
    fontFamily: "ui-monospace, SF Mono, Menlo, monospace"
    fontSize: "30px"
    fontWeight: 500
    letterSpacing: "-0.01em"
    fontFeature: "tnum"
rounded:
  glyph: "5px"
  control: "10px"
  card: "12px"
  sheet: "16px"
  pill: "9999px"
spacing:
  tight: "8px"
  row: "12px"
  card: "20px"
  section: "20px"
components:
  button-default:
    backgroundColor: "{colors.slate-raised}"
    textColor: "{colors.frost-text}"
    rounded: "{rounded.control}"
    height: "28px"
    padding: "0 11px"
  button-primary:
    backgroundColor: "{colors.signal-sky}"
    textColor: "{colors.signal-sky-ink}"
    rounded: "{rounded.control}"
    height: "28px"
    padding: "0 11px"
  button-ghost:
    textColor: "{colors.frost-muted}"
    rounded: "{rounded.control}"
    height: "28px"
    padding: "0 11px"
  chip-neutral:
    backgroundColor: "{colors.slate-raised}"
    textColor: "{colors.frost-muted}"
    rounded: "{rounded.pill}"
    padding: "2px 8px"
  card-chrome:
    backgroundColor: "{colors.slate-panel}"
    textColor: "{colors.frost-text}"
    rounded: "{rounded.card}"
    padding: "20px"
  card-paper:
    backgroundColor: "{colors.paper}"
    textColor: "{colors.ink}"
    rounded: "{rounded.card}"
    padding: "20px"
  input-field:
    backgroundColor: "{colors.slate-raised}"
    textColor: "{colors.frost-text}"
    rounded: "{rounded.control}"
    padding: "8px 12px"
---

# Design System: Standard Environments

## Overview

**Creative North Star: "The Enterprise Evaluation Record"**

Standard Environments is an enterprise evaluations system and a community benchmark platform. People come to it to launch runs, then to read what happened and decide whether a change held up. The interface is a dark slate-blue workbench: navigation, run selection, launch controls and tables live in this chrome, dense and quiet, so the evidence is what draws the eye.

Evidence presents like a document. Charts, analysis reports and anything a reader is meant to study sit on white paper with dark ink text and a real categorical palette, so a chart reads as a figure in a report, not as more blue interface. The chrome and the paper never blur: the app does not tint paper blue, and paper does not reuse the chrome's light-on-dark text tokens.

Components are precise and quiet. Depth comes from tonal steps of the slate and thin borders, hover is a border or background shift, and the one accent hue is spent on wayfinding.

**Key Characteristics:**
- Dark slate-blue chrome for navigation, controls and tables (dark-first); in the light theme the page stays white and paper cards are white with a pale-blue mat (the principal asked for lighter twice, then "white" on 2026-10-15) with blue-tinted tracks (principal, 2026-10-15: "blue background in the cards", "white background otherwise"). Light-mode ink on paper is navy (oklch(0.27 0.06 248)), never near-black, so text does not read hard-edged beside the blue-tinted tracks.
- White paper for evidence: charts, reports, task analyses.
- One accent, sky blue, for navigation, selection, links and focus.
- State is carried by green, red and amber; series in charts by a distinct categorical palette.
- System sans for reading, monospace with tabular figures for numbers.

## Colors

A cool slate chrome with a single sky-blue signal, white paper for evidence, and a categorical palette that only appears on paper.

### Primary
- **Signal Sky** (oklch(0.79 0.125 230)): the selected tab's border and tint, links, focus rings, the primary button. It marks where you are and what you can act on.
- **Signal Sky Ink** (oklch(0.16 0.025 235)): text on a Signal Sky fill.

### Neutral (chrome)
- **Night Slate** (oklch(0.235 0.012 242)): the page canvas, with a faint sky glow at the top-left.
- **Slate Panel / Raised / Raised 2** (oklch(0.27 / 0.305 / 0.34 …)): tonal steps for panels, rows, fields and hovers.
- **Slate Border / Border Soft** (oklch(0.43 0.025 238) / oklch(0.355 0.018 240)): control outlines and dividers.
- **Frost Text / Muted / Faint** (oklch(0.965 / 0.85 / 0.77 …)): chrome text in three strengths.

### Neutral (paper)
- **Paper** (white): the surface of every chart card and report body.
- **Paper Wash** (oklch(0.975 0.004 240) in dark mode; pale blue oklch(0.955 0.013 235) in light mode and on report sheets): bar tracks, table stripes and insets on paper.
- **Paper Rule** (oklch(0.9 0.006 240)): borders and rules on paper.
- **Ink / Ink Muted** (oklch(0.14 0.012 250) / oklch(0.22 0.012 250)): text on paper. Small and secondary text never goes lighter than 30% lightness; the principal found lighter gray unreadable.
- **Paper Mat** (4px oklch(0.3 0.013 242) dark / 2px oklch(0.955 0.01 235) light, kept subtle): a ring a few steps off the page around every paper card, like a mat around a print, so white cards sit in the slate instead of floating on it.
- **Ink Link** (oklch(0.48 0.13 235)): links on paper; the same blue, darkened to read on white.

### State
- **Pass Green / Fail Coral / Caution Amber** (#4ac26b / #f68079 / #d6a53a): pass, fail and warning in the chrome.
- **Pass Green Ink / Fail Red Ink / Caution Amber Ink** (#197a35 / #cd222e / #8f6000): the same states on paper.
- **Model Violet / Cost Cyan** (#b197fc / #56cfe1): model and cost entities in chips.

### Report paper (GE Analyze)
- **Report Sheet:** white paper like every card (principal's drawing, 2026-10-15: "WHITE"), full width, left-aligned, prose held to about 85ch; it opens with a lead sentence and a key-figures band, then sections divided by ruled headings, not nested boxes. Only its tables and rows carry blue.
- **Code on paper:** fenced code keeps the dark editor surface (night slate, frost text, 8px corners) in both themes; never white on white (principal: "this should stil be code editor").
- **Prompt editors on paper:** the Prompts tab's editor cards are prose a reader studies, so they are paper cards with ink text and a white textarea in both themes; the dark editor surface above is for fenced code only. The file rail beside them stays chrome.
- **Report Tables:** a pale-blue header row (sans, semibold, not mono), rows striped in two blues, tabular numerals, an 8px-rounded outline.
- **Dark-mode mat:** 4px oklch(0.3 0.013 242), the page background (oklch(0.235 0.012 242)) one step lighter in the same hue, so the mat blends with the page instead of framing the card (principal: "why dont we make them match"). The card's 1px edge takes the mat colour too; a pale edge line on top of the mat is the thing the principal circled.

### Chart palette (paper only)
- **Pastel Aqua, Teal, Light Green, Rose, Peach, Violet, Amber** (see frontmatter): series and categories in charts, in that order (amber last; the principal rejected it as a main series color), as soft pastels on a light track. A chart with one series uses Aqua; red and green stay reserved for fail and pass. Values are always printed beside the bar, so a pastel never carries meaning alone.
- **Color lives in the data, not the surface.** Pastels fill bars, points and series; card backgrounds stay white (principal, 2026-10-15: "i didnt mean the backgrounds").

### Named Rules
**The Paper Rule.** Anything the reader studies (a chart, a report, a task analysis) sits on white paper with ink text. Chrome tokens never render on paper; the paper surface itself stays white, and only tracks, rules and table rows take a pale blue.

**The One Signal Rule.** Signal Sky marks navigation, selection, links and focus. It is never a chart series, a card fill or body text.

**The Color-Blind Rule.** Any two series that share a chart must stay distinct under a deuteranopia simulation: pair a blue series (Aqua) with a yellow-green one (Light Green), never two blues (Aqua beside Violet merged in the 2026-10-15 check). Values are always labelled, so color is never the only code.

**The Meaning Rule.** Green, red and amber mean pass, fail and warning everywhere. Never use them as decoration or as an ordinary chart series.

## Typography

**Display Font:** none; the app uses one sans family.
**Body Font:** system sans (-apple-system, Segoe UI, Inter fallback)
**Label/Mono Font:** ui-monospace (SF Mono, Menlo) for identifiers, counts and metrics

**Character:** native and legible. The sans reads, the mono measures, and nothing is ornamental.

### Hierarchy
- **Title** (600, 22px, 1.3): the page's object name, such as a benchmark title.
- **Headline** (600, 14px, 1.4): card and panel titles.
- **Body** (500, 15px, 1.5): running text; reports cap lines at about 75–80ch.
- **Label** (600, 12px, 0.07em, uppercase): section labels and table headers.
- **Data** (mono, 500, 30px, tabular figures): headline metrics such as mean reward and cost.

### Named Rules
**The Mono Measures Rule.** Every number that is compared (rewards, costs, tokens, times) is monospaced with tabular figures, so columns of numbers align.

## Layout

Stack the page header, tab strip and active view with 16px side gutters. Tables, row lists, charts and the report sheet can fill the available width. Keep forms and settings panels within 56rem (`max-w-4xl`).

For a collection of cards such as triggers, benchmarks or plugins, put each `Tile` in a `TileGrid` (`web/src/components/ui/tile-grid.tsx`). Tiles sit side by side and wrap as space allows. Columns start at 20rem and shrink to fit narrower screens. A tile stays within 28rem even when it is alone. Use `expanded` to span the row while its editor is open.

Metrics lay out as a 4-up row of stat cards above two-column chart grids (one column below `lg`). Long lists (runs, criteria, tool activity, task analyses) scroll inside a capped height rather than stretching the page. The register is dense: 12px row gaps, 20px card padding, 20px between sections.

## Elevation & Depth

Flat by default, with depth carried by tonal steps of the slate and 1px borders. Buttons carry a small shadow; the primary button has a soft sky glow. Paper cards sit on the slate with a 1px Paper Rule border and no shadow, so the contrast of white on slate supplies the lift.

### Named Rules
**The Tonal Depth Rule.** Raise a surface by stepping it up the slate scale (panel, raised, raised 2), not by adding shadow.

## Shapes

Gently rounded and consistent. Controls use 10px corners, cards and panels 12px, sheets and dialogs 16px, glyph badges 5px, and chips are full pills. Borders are 1px throughout.

## Components

### Buttons
- **Shape:** gently rounded (10px), 28px tall, 11px side padding, 13px semibold text.
- **Default:** Slate Raised fill, Slate Border outline, Frost Text. On hover the border warms toward Signal Sky and the fill steps up.
- **Primary:** Signal Sky fill with Signal Sky Ink text and a soft sky glow; brightens on hover.
- **Ghost / Danger:** ghost is borderless Frost Muted text that gains a Slate Raised fill on hover; danger is a Fail Coral outline on a faint coral wash.
- **Focus:** a 2px Signal Sky outline, offset 1px.

### Chips
- **Style:** full pill, 1px border in the tone's color over its 10% wash, 10.5px medium text.
- **Tones:** neutral, accent, ok, warn, err, model and cost.

### Cards / Containers
- **Chrome card:** Slate Panel fill, Slate Border Soft outline, 12px corners, 20px padding. For controls, tables and lists.
- **Paper card:** white fill, Paper Mat ring (4px), Ink text, 12px corners, 20px padding. For charts, metrics and reports (The Paper Rule). In-card tabs select with a sky tint and Ink Link text, never gray.

### Task QA conversation

The Task QA and Benchmark builder conversation is a terminal window on the chrome tokens, so it follows the theme, and it is the one surface where running text is monospace. The window sits 12px inside its pane with a 1px Slate Border and 12px corners. In dark mode its screen is one step darker than Night Slate (oklch(0.19 0.012 245)), so the window is distinct from the page around it. In light mode the screen stays white and only the border marks the window. A 32px title bar on Slate Raised holds three neutral window lights in the border tone and the plugin's name, then the conversation's title. The start view before a conversation exists is the same window. Each message is a bubble with a 1px border and its own fill, so the two speakers never share a color (principal, 2026-11-11: "we like the terminal look but we don't like the whole thing looking the same color"). The person's message is on the right, at most 85% wide, with a 22% Signal Sky fill and a half-strength Signal Sky border. Its text is bold after a Signal Sky `>` prompt. The agent's answer is on the left in a neutral bubble (Slate Raised mixed into the screen, with a Slate Border Soft edge), headed by the plugin's name in Model Violet. The answer stays at one type size, with Markdown headings marked by weight alone. Each bubble has 14px corners, except a 4px corner at the bottom on its speaker's side. The composer is a box with a 1px Slate Border and 10px corners, and its border turns Signal Sky on focus. The status line under it names the model and the state. The evidence rail, header and export links stay in the surrounding chrome.

### Docs reader

The reader stays white paper in both app themes, so documentation reads as its own surface beside the slate app: Paper fill, Paper Rule hairlines, Ink text, Ink Link accent, held in `docs-surface.module.css`. The guide title scales with the dock from 26px to 34px at weight 600, section headings are 22px, and body text is 15px at 1.7 line height with the article capped at 72ch. Navigation is a text list: labels share one left edge, the expand control follows the label, and the active row is a sky tint with no rule. Code is the one dark surface, Night Slate with 12px corners. A terminal has window lights and green prompts; a file has a title bar and syntax colors. Callouts are a 1px tinted outline on a 7% tint with an icon, never a left bar. Steps are numbered circles on a hairline rail, and diagrams use a white Mermaid theme.

### Inputs / Fields
- **Style:** Slate Raised fill, a mid-slate outline, 10px corners.
- **Focus:** the 2px Signal Sky outline.

### Navigation
- **Tabs:** text-only at rest in Frost Muted. The selected tab takes a Signal Sky border or underline and Signal Sky text, with a faint sky tint on pill-style tabs.

### Charts (signature component)
Bars, distributions, scatters and stacked rows render inside paper cards: Paper Wash tracks, categorical fills in palette order, Ink labels, and mono values. A chart with one series uses Aqua.

## Do's and Don'ts

### Do:
- **Do** put charts, metric cards and analysis reports on white paper with Ink text.
- **Do** use Signal Sky only for navigation, selection, links and focus.
- **Do** keep green, red and amber for pass, fail and warning.
- **Do** cap long lists to a scrolling height, as the run tables do.

### Don't:
- **Don't** render light-on-dark chrome text or near-black bars inside a paper card.
- **Don't** fill chart bars with Signal Sky or tint paper blue.
- **Don't** add shadows for depth; step the slate instead.

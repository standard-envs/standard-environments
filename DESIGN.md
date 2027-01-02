---
name: Standard Environments
description: Enterprise evaluations system and community benchmark platform
colors:
  canvas: "#f5f5f5"
  card: "#ffffff"
  fill: "#efeff0"
  fill-2: "#ebebec"
  border: "#dedee0"
  divider: "#e4e4e7"
  ink: "#18181b"
  ink-muted: "oklch(0.35 0.012 285.9)"
  ink-faint: "oklch(0.41 0.014 285.9)"
  field-border: "oklch(0.62 0.01 286)"
  canvas-dark: "#060607"
  card-dark: "#18181b"
  fill-dark: "#232325"
  fill-2-dark: "#27272a"
  border-dark: "#28282c"
  divider-dark: "#212124"
  ink-dark: "#fcfcfc"
  ink-muted-dark: "oklch(0.82 0.01 286)"
  ink-faint-dark: "oklch(0.705 0.015 286.067)"
  field-border-dark: "oklch(0.56 0.012 286)"
  signal-blue: "oklch(0.56 0.195 253.83)"
  signal-blue-label: "#fcfcfc"
  signal-blue-text: "#0d56a1"
  signal-blue-text-dark: "#549aec"
  action-soft: "#c8e7ff"
  action-soft-hover: "#b4ddff"
  action-soft-label: "#0d56a1"
  action-soft-dark: "#173758"
  action-soft-hover-dark: "#1e436a"
  action-soft-label-dark: "#aad6ff"
  danger-red: "oklch(0.58 0.2328 25.74)"
  danger-red-dark: "oklch(0.58 0.1967 24.63)"
  pass-green: "#166b2f"
  fail-red: "#b91c28"
  caution-amber: "#7d5300"
  model-violet: "#6a43b0"
  cost-cyan: "#07687c"
  pass-green-dark: "#4ac26b"
  fail-red-dark: "#f68079"
  caution-amber-dark: "#d6a53a"
  model-violet-dark: "#b197fc"
  cost-cyan-dark: "#56cfe1"
  chart-aqua: "oklch(0.76 0.1 220)"
  chart-teal: "oklch(0.78 0.1 170)"
  chart-amber: "oklch(0.84 0.11 80)"
  chart-rose: "oklch(0.78 0.1 355)"
  chart-lime: "oklch(0.86 0.1 140)"
  chart-peach: "oklch(0.82 0.08 50)"
  chart-violet: "oklch(0.75 0.1 295)"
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
    fontWeight: 400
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
  control: "8px"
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
    backgroundColor: "{colors.fill-2}"
    textColor: "{colors.ink}"
    rounded: "{rounded.pill}"
    height: "28px"
    padding: "0 11px"
  button-primary:
    backgroundColor: "{colors.signal-blue}"
    textColor: "{colors.signal-blue-label}"
    rounded: "{rounded.pill}"
    height: "28px"
    padding: "0 11px"
  button-secondary:
    backgroundColor: "{colors.action-soft}"
    textColor: "{colors.action-soft-label}"
    rounded: "{rounded.pill}"
    height: "28px"
    padding: "0 11px"
  button-ghost:
    textColor: "{colors.ink-muted}"
    rounded: "{rounded.pill}"
    height: "28px"
    padding: "0 11px"
  button-danger:
    backgroundColor: "{colors.danger-red}"
    textColor: "{colors.signal-blue-label}"
    rounded: "{rounded.pill}"
    height: "28px"
    padding: "0 11px"
  chip-neutral:
    backgroundColor: "{colors.fill-2}"
    textColor: "{colors.ink-muted}"
    rounded: "{rounded.pill}"
    padding: "2px 8px"
  card-chrome:
    backgroundColor: "{colors.card}"
    textColor: "{colors.ink}"
    rounded: "{rounded.sheet}"
    padding: "20px"
  card-paper:
    backgroundColor: "{colors.card}"
    textColor: "{colors.ink}"
    rounded: "{rounded.card}"
    padding: "20px"
  input-field:
    backgroundColor: "{colors.fill}"
    textColor: "{colors.ink}"
    rounded: "{rounded.control}"
    padding: "5px 9px"
---

# Design System: Standard Environments

## Overview

**Creative North Star: "The Enterprise Evaluation Record"**

Standard Environments is an enterprise evaluations system and a community benchmark platform. People come to it to launch runs, then to read what happened and decide whether a change held up. The interface is a flat neutral workbench: navigation, run selection, launch controls and tables sit on a plain gray page in white cards, or charcoal cards on near-black in dark mode, dense and quiet, so the evidence is what draws the eye.

Evidence presents like a document. Charts, analysis reports and anything a reader is meant to study sit on white paper with dark ink text and a real categorical palette, in both themes, so a chart reads as a figure in a report. Paper never takes the dark theme's light-on-dark text.

Components are precise and quiet. Depth comes from the step between page, card and fill, plus one hairline. Hover is a change of fill, and the one accent hue is spent on wayfinding and the main action.

HeroUI v3's default theme supplies the neutrals, and `web/src/app/globals.css` names them and sets the few colors we change (ADR-0131).

**Key Characteristics:**
- Gray page, white cards and neutral gray fills in light mode; near-black page with charcoal cards in dark mode. No gradients, glows, blur or colored rings in either (principal, 2027-01-01: "neutral light", "gray / white pallet with no fading").
- White paper for evidence in both themes: charts, reports, task analyses. Tracks, rules and table headers are gray; rows are white, apart from a report table's stripes. Ink is #18181b. This replaces the blue tracks, navy ink and mat of 2026-10-15.
- One accent, Signal Blue, for the main action, navigation, selection, links and focus.
- State is carried by green, red and amber; series in charts by a distinct categorical palette.
- System sans for reading, monospace with tabular figures for numbers.

## Colors

A neutral gray chrome with a single blue signal, white paper for evidence, and a categorical palette that only appears on paper. Values are light / dark.

### Primary
- **Signal Blue** (oklch(0.56 0.195 253.83), both themes): the primary button, the selected tab's border and tint, and focus rings. It is HeroUI's blue, darkened until its white label reads at 4.5:1, and its hover is darker again.
- **Signal Blue Text** (#0d56a1 / #549aec): the same hue for links and any other blue text, because a fill dark enough for a white label is hard to read as text in dark mode. `text-accent` gives this shade and `bg-accent` gives the fill.
- **Action Soft** (#c8e7ff / #173758, label #0d56a1 / #aad6ff): the baby blue fill of a secondary button.
- **Danger Red** (oklch(0.58 0.2328 25.74) / oklch(0.58 0.1967 24.63)): the fill of a button that destroys something. Error text uses Fail Red.

### Neutral (chrome)
- **Canvas** (#f5f5f5 / #060607): the page.
- **Card** (#ffffff / #18181b): panels, cards and page headers.
- **Fill / Fill 2** (#efeff0 / #232325, then #ebebec / #27272a): fields, insets, bands and table headers. Data rows are Card, and hover lays 5% Ink over a row.
- **Border / Divider** (#dedee0 / #28282c, then #e4e4e7 / #212124): control outlines and rules between rows.
- **Field Border** (oklch(0.62 0.01 286) / oklch(0.56 0.012 286)): the outline of a form field, 3:1 or more on every surface.
- **Ink / Muted / Faint** (#18181b / #fcfcfc, then the two steps in the frontmatter): text in three strengths.

### Neutral (paper)
- **Paper** (white): the surface of every chart card and report body, in both themes.
- **Paper tokens:** a paper element sets `data-theme="light"`, so every color inside it is the light theme's. Bar tracks, table stripes and insets are Fill, rules are Divider, and text is Ink, Muted or Faint. Text on paper is never lighter than Faint; the principal found lighter gray unreadable.
- **Edge:** HeroUI's 1px hairline. There is no mat or ring.

### State
- **Pass Green / Fail Red / Caution Amber** (#166b2f / #b91c28 / #7d5300 in light and on paper, #4ac26b / #f68079 / #d6a53a in dark): pass, fail and warning.
- **Model Violet / Cost Cyan** (#6a43b0 / #07687c in light, #b197fc / #56cfe1 in dark): model and cost entities in chips.
- **Washes:** each state's background is 10% of its own color.

### Report paper (GE Analyze)
- **Report Sheet:** white paper like every card (principal's drawing, 2026-10-15: "WHITE"), full width, left-aligned, prose held to about 85ch; it opens with a lead sentence and a key-figures band, then sections divided by ruled headings, not nested boxes. Its tables have a gray header and gray alternate rows.
- **Code on paper:** fenced code keeps a dark editor surface (#18181b, near-white text, 8px corners) in both themes; never white on white (principal: "this should stil be code editor").
- **Terminal:** a command to run in a shell sits on a black block (#060607, near-white text, 1px Border, 8px corners) in both themes. A `$` prompt marks commands only and is never copied.
- **Prompt editors on paper:** the Prompts tab's editor cards are prose a reader studies, so they are paper cards with ink text and a white textarea in both themes; the dark editor surface above is for fenced code only. The file rail beside them stays chrome.
- **Report Tables:** a gray header row (Fill 2, sans, semibold, not mono), rows striped white and Fill, tabular numerals, an 8px-rounded outline.

### Chart palette (paper only)
- **Pastel Aqua, Teal, Light Green, Rose, Peach, Violet, Amber** (see frontmatter): series and categories in charts, in that order (amber last; the principal rejected it as a main series color), as soft pastels on a light track. A chart with one series uses Aqua; red and green stay reserved for fail and pass. Values are always printed beside the bar, so a pastel never carries meaning alone.
- **Color lives in the data, not the surface.** Pastels fill bars, points and series; card backgrounds stay white (principal, 2026-10-15: "i didnt mean the backgrounds").

### Named Rules
**The Paper Rule.** Anything the reader studies (a chart, a report, a task analysis) sits on white paper with ink text. Dark-theme tokens never render on paper; the surface stays white, and only tracks, rules, table headers and a report table's alternate rows take a gray.

**The One Signal Rule.** Signal Blue marks the main action, navigation, selection, links and focus. Its soft tint, Action Soft, fills secondary buttons and nothing else. Neither is ever a chart series, a card fill or body text.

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
- **Body** (400, 15px, 1.5): running text; reports cap lines at about 75–80ch.
- **Label** (600, 12px, 0.07em, uppercase): section labels and table headers.
- **Data** (mono, 500, 30px, tabular figures): headline metrics such as mean reward and cost.

### Named Rules
**The Mono Measures Rule.** Every number that is compared (rewards, costs, tokens, times) is monospaced with tabular figures, so columns of numbers align. IDs, paths, commands and code are monospaced too. Sentences, labels, headings, placeholders, and loading, empty and error messages are sans; a number inside a sentence takes `tabular-nums`.

## Layout

Stack the page header, tab strip and active view with 16px side gutters. Tables, row lists, charts and the report sheet can fill the available width. Keep forms and settings panels within 56rem (`max-w-4xl`).

For a collection of cards such as triggers, benchmarks or plugins, put each `Tile` in a `TileGrid` (`web/src/components/ui/tile-grid.tsx`). Tiles sit side by side and wrap as space allows. Columns start at 20rem and shrink to fit narrower screens. A tile stays within 28rem even when it is alone. Use `expanded` to span the row while its editor is open.

Metrics lay out as a 4-up row of stat cards above two-column chart grids (one column below `lg`). Long lists (runs, criteria, tool activity, task analyses) scroll inside a capped height rather than stretching the page. The register is dense: 12px row gaps, 20px card padding, 20px between sections.

## Elevation & Depth

Flat. A surface stands out by its fill against the page, then by HeroUI's hairline shadow (`--surface-shadow`: a 1px ring and a 1px drop). Only menus, drawers and dialogs, which float over the page, cast a visible shadow, and a dialog dims the page with the scrim color. There are no gradients, glows or blur.

### Named Rules
**The Fill First Rule.** Raise a surface by its fill (page, card, fill, fill 2), not by adding a border or shadow. A group inside a card is a fill or a divider, never another outlined box. Gray frames and white holds content: a container, band or header row is Fill or Fill 2, and the rows, files or rules inside it are Card.

## Shapes

Controls use 8px corners, paper cards and panels 12px, chrome cards, sheets and dialogs 16px, and glyph badges 5px. Buttons and chips are full pills. Borders are 1px throughout.

## Components

### Buttons

Use `Button` with `variant="secondary"` for the soft blue fill. The older `.button-secondary` class uses the neutral default colors.

- **Shape:** full pill, 28px tall, 11px side padding, 13px semibold text. No border, shadow or lift; hover changes the fill only.
- **Primary:** Signal Blue fill, near-white label. The one main action in a view.
- **Secondary:** Action Soft fill with its blue label. Opens, creates, copies or edits something, or moves the work on, such as Open, Fork, Copy or Choose files.
- **Default:** Fill 2 with Ink. Utilities, such as Change, Retry, Reload or Show more.
- **Ghost:** no fill, Muted text, a fill on hover. Cancel, Keep and icon buttons.
- **Danger soft:** pale red fill with dark red text. Use it for the first click that opens a confirmation and for the reversible Unlink action on a workflow repository.
- **Danger:** Danger Red fill, near-white label. Use it to confirm a destructive action or perform one immediately, such as removing a member from a task org.
- **Focus:** a 2px Signal Blue outline, offset 1px.

### Chips
- **Style:** full pill, the tone's text on a soft fill, no border or shadow, 10.5px medium text.
- **Tones:** neutral, accent, ok, warn, err, model, cost, taxonomy and tool.

### Cards / Containers
- **Chrome card:** Card fill, the hairline, 16px corners, 20px padding. For controls, tables and lists. Its border is transparent, so a card that needs a tone can take a border color.
- **Paper card:** white fill, the hairline, Ink text, 12px corners, 20px padding, `data-theme="light"`. For charts, metrics and reports (The Paper Rule). In-card tabs select with a blue tint and Signal Blue Text, never gray.

### Tables
- **Fills:** Card rows under a Fill header. `web/src/app/globals.css` sets both for every `<table>` and `<thead>`, and insets a row's first cell by 8px unless the cell sets its own padding or spans columns. A leaderboard's header is Fill 2.
- **Nested:** graded runs and votes open on a Fill band under their row, and their headings are bold sans in Ink.

### Task QA conversation

The Task QA and Benchmark builder conversation is a terminal window on the chrome tokens, so it follows the theme, and it is the one surface where running text is monospace. The window sits 12px inside its pane with a 1px Border and 12px corners. Its screen is the page's own near-black in dark mode and white in light mode, and the border and title bar mark the window in both. A 32px title bar on Fill holds three neutral window lights in the Field Border gray and the plugin's name, then the conversation's title. The start view before a conversation exists is the same window. Each message is a bubble with a 1px border and its own fill, so the two speakers never share a color (principal, 2026-11-11: "we like the terminal look but we don't like the whole thing looking the same color"). The person's message is on the right, at most 85% wide, with a 22% Signal Blue fill and a half-strength Signal Blue border. Its text is bold after a Signal Blue Text `>` prompt. The agent's answer is on the left in a neutral bubble (Fill mixed into the screen, with a Divider edge), headed by the plugin's name in Model Violet. The answer stays at one type size, with Markdown headings marked by weight alone. Each bubble has 14px corners, except a 4px corner at the bottom on its speaker's side. The composer is a box with a 1px Border and 10px corners, and its border turns Signal Blue on focus. The status line under it names the model and the state. The evidence rail, header and export links stay in the surrounding chrome.

### Docs reader

The reader stays white paper in both app themes, so documentation reads as its own surface beside the app: white page, gray insets, Divider hairlines, Ink text and Signal Blue Text links. It is a nested light theme, and `docs-surface.module.css` only turns the page white. The guide title scales with the dock from 26px to 34px at weight 600, section headings are 22px, and body text is 15px at 1.7 line height with the article capped at 72ch. Navigation is a text list: labels share one left edge, the expand control follows the label, and the active row is a blue tint with no rule. Code is the one dark surface, a dark slate with 12px corners. A terminal has window lights and green prompts; a file has a title bar and syntax colors. Callouts are a 1px outline on a 7% tint of a state color, or of Signal Blue Text for a note, with an icon, never a left bar. Steps are numbered circles on a hairline rail, and diagrams use a white Mermaid theme.

### Inputs / Fields
- **Style:** Fill, a 1px Field Border, 8px corners.
- **Focus:** the 2px Signal Blue outline.

### Navigation
- **Tabs:** 13px bold (700) sans, Muted at rest and Ink on hover. The selected tab keeps the weight and takes Signal Blue Text on a faint blue tint.

### Charts (signature component)
Bars, distributions, scatters and stacked rows render inside paper cards: Fill tracks, categorical fills in palette order, Ink labels, and mono values. A chart with one series uses Aqua.

## Do's and Don'ts

### Do:
- **Do** put charts, metric cards and analysis reports on white paper with Ink text.
- **Do** use Signal Blue only for the main action, navigation, selection, links and focus.
- **Do** keep green, red and amber for pass, fail and warning.
- **Do** cap long lists to a scrolling height, as the run tables do.

### Don't:
- **Don't** render light-on-dark chrome text or near-black bars inside a paper card (fenced code and terminal blocks are the exceptions).
- **Don't** fill chart bars with Signal Blue or tint paper.
- **Don't** add shadows, gradients or glows for depth; step the fill instead.

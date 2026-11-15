---
name: Standard Environments public site
description: Coming soon landing, blog and contact page sharing one identity in a dark and a light theme
colors:
  dark:
    bg: "#061121"
    raised: "#0b1a2e"
    fg: "#eff4f4"
    muted: "#bdcbd4"
    blue: "#9cd8f2"
    lime: "#bfdb86"
    rule: "#284256"
    frame: "#52768b"
    draft: "#f2c46d"
    code-bg: "#0b1a2e"
    grid: "#1c3044"
    mark-muted: "#5c7487"
  light:
    bg: "#f5f8f7"
    raised: "#ffffff"
    fg: "#0a1a2c"
    muted: "#3e5061"
    blue: "#155f84"
    lime: "#4b6512"
    rule: "#cfd9dd"
    frame: "#6b8492"
    draft: "#8a5a00"
    code-bg: "#eaf0f1"
    grid: "#dde5e8"
    mark-muted: "#748894"
charts:
  dark: ["#3987e5", "#d95926", "#199e70"]
  light: ["#2a78d6", "#d4561f", "#14936a"]
typography:
  family: '"Avenir Next", Avenir, "Segoe UI", sans-serif'
  mono: 'ui-monospace, "SF Mono", Menlo, Consolas, monospace'
  display: "clamp(32px, 3.6vw, 52px) / 1.08, weight 650, -.035em"
  scale: ["12px", "13px", "14px", "15px", "16px", "17px", "18px", "20px", "21px", "22px", "28px"]
  body: "18px / 1.7 in articles, 16px / 1.5 elsewhere"
rounded:
  control: "6px"
  frame: "8px"
  chart: "10px"
  panel: "14px"
  pill: "999px"
---

# Public site design

## Overview

The public site is the landing page, the blog (index, topic pages, articles, lab notes) and the contact page, built by Astro from `src/`. Tokens live in [tokens.css](src/styles/tokens.css); the landing layout in [landing.css](src/styles/landing.css); blog, chart and contact styles in [blog.css](src/styles/blog.css). Application styles remain separate.

Values below were read from source and checked in Chrome on 2026-10-21 at 1440px and 390px wide in both themes. Contrast ratios were computed with the WCAG formula; the chart palette was checked with the dataviz validator.

## Themes

Light is the landing identity since 2026-10-28: navy text on a cool off-white, with darkened accents because the dark theme's lime fails 4.5:1 on a pale ground. Dark keeps the original pale-paper-on-navy set. Every text token clears 4.5:1 on `bg` in both themes (dark muted 11.4:1, light muted 7.8:1, light blue 6.6:1, light lime 6.2:1); `frame` clears 3:1 for control borders (3.9 and 3.7).

Light is the default for every visitor whatever the device setting. The header icon button (a moon in light, a sun in dark, named "Switch to dark mode" or "Switch to light mode") is the only way into dark; a dark choice is stored under `ge-theme` and applied by a head script before first paint, and switching back clears it. With JavaScript off the button is hidden and the page stays light.

In light mode the landscape artwork is shown inverted and hue-rotated (`--landscape-filter`) at 55% opacity, so its navy backdrop becomes a pale field instead of a grey block.

## Colors

Blue marks links, the community heading, line illustrations and connectors; lime marks keyboard focus, selected choices, Updated dates and the current table-of-contents section. `draft` is reserved for the Draft badge, the draft banner and form errors. Rules separate rows and sections; `frame` outlines panels, inputs and illustration tiles.

## Charts

Charts are drawn at build time from a post's CSV as HTML and CSS, so labels keep their size at any width and no script runs. Series take `--series-1`, `--series-2`, `--series-3` in fixed order, never cycled; each series also has its own marker shape (circle, square, triangle) and a direct label, so identity never rests on color alone. Unhighlighted bars use `mark-muted` (3.9:1 dark, 3.5:1 light). The three-slot palette passes the validator in both modes on all pairs: worst colorblind separation ΔE 9.4 dark and 10.5 light, normal-vision ΔE 20.9 and 20.5, all slots at least 3:1 against `bg`. More than three series fold into an "Other" row or a second chart. Every chart has a title used as its accessible name, a caption with its source, and a data table.

The one exception is the Analysis section on a benchmark's results page, whose figures arrive live from Zero after the build. It draws with ECharts 6.1.0, importing only the pie, bar, grid, tooltip and label-layout pieces, from a separate chunk that loads only when the section comes within 300px of the screen. That chunk is about 170 KB gzipped, and no other page carries it. Its pie and its bars take the app's eight sector hues (`SECTOR_HUES` in `web/src/components/analyze-board/board-theme.ts`) in the app's order for their first eight slices or rows. Slices and rows nine to sixteen are solid, each in a second lightness step of one of the eight hues (`SECOND_STEPS`, taken in `STEP_ORDER`), lighter or darker than that hue, at least ΔE 15 (OKLab ×100) from it by the dataviz validator, and at least 3:1 against the tile. `STEP_ORDER` keeps neighbouring slices on a ring of up to twelve, the domain taxonomy's count, at least ΔE 15 apart, and 8.4 under simulated colour blindness, in both themes. Unlike the app's pie, neither chart draws a stripe: there are sixteen solid colours, then they start over, so a seventeenth slice or row takes the first one's colour. Twelve domains never reach a seventeenth slice. A bar's colour belongs to its row (model, harness and reasoning): rows take their slots in the order of their names sorted, so a row keeps its colour when its rank, the picked domain or the picked capability changes. The hues pass the dataviz validator as neighbours in both themes; in light, three of them sit under 3:1 against the white tile (`FAINT_HUES`), so a bar in one of those hues takes a 2px outline in the hue's second step, and every bar's edge holds 3:1 in both themes. The ring keeps those three hues unoutlined, and its hover card names each slice. Since no eight of them stay apart when every pair is checked, the name, not the colour, identifies a bar. Two tables carry the same figures for a screen reader, the domains and the scores, unless the chart code cannot load or start, when they show in place of the ring and the bars. Both charts follow the theme's tokens and redraw when it switches, and they skip animation when the reader asks for less motion.

## Typography

Avenir and its system fallbacks carry all copy; no font files are loaded. Display headings step from the landing's 50px to 52px on articles. Article body text is 18px at 1.7 line height in a 46rem column (about 70 characters); headings within it are 28px and 21px, with more space above than below. Supporting text uses the 12–22px scale in the frontmatter. Monospace is for code only. Dates and table numbers use tabular figures.

## Layout

A centered container (maximum 1536px) has fluid side padding (24–80px). The blog index opens with a title and one-line promise, then the newest post in a framed panel over the landscape artwork, then an Articles column and a Lab notes log; a section with no posts is not rendered. Articles at 1180px and wider get a sticky table of contents in a right rail; narrower screens show it as a bordered list above the body. Wide tables scroll inside their own region, which is a keyboard stop only while it has rows or columns to scroll. A sortable heading is a borderless button with its direction arrow inside: the pointer, and a `rule` tint with a 6px radius on hover and keyboard focus (where the lime focus ring also shows), mark it pressable. This is a deliberate exception to the repo's rule that anything clickable carries visible button styling. A frame's host (`.tableFade`) draws a fade at the bottom while a capped frame hides rows below, and at the right edge while columns sit past it, until the frame is scrolled to that end. The contact page sets its introduction beside the form and stacks below 850px.

## Components

The header is shared by every page: brand, How it works (`/#how`), Benchmarks, About, Blog once any post is public, Contact, Developer sign in, the theme button and a filled Get early access button (`/#access`). Below 1000px its links wrap onto as many rows as they need. The landing runs the hero (text beside the fan-out diagram), live counts strip (hidden when the app cannot answer), the problem, how it works (the loop diagram beside four ruled steps, then the connect row beside a `se.toml` figure), and the early-access panel over the landscape artwork, a narrow (36rem) fold whose "Get early access." heading and chevron are its toggle; opened, it shows one line and the contact form, with its request type fixed to access, in one column. Every Get early access link opens that form. Topic chips are pills; topics with no published post show as plain text, not links. Code blocks carry a copy button that appears only when the clipboard is available. Every post ends with a framed next-step block: Get in touch (the one filled button style, blue in light and lime in dark), How it works and Developer sign in. The contact form uses a radio group of bordered choices, labeled inputs with inline errors, a Turnstile check and a live status line for sent, refused, try-again and cannot-send (which names the inbox to email).

The Benchmarks page (`/benchmarks/`) lists a card per listed benchmark under "Some examples from the lab", with the name, a community chip, the owner and the task count and no taxonomy. A card opens `/benchmarks/?listing=<id>`, a link back to the list, then that benchmark's leaderboard, then its task list, with graded runs opening under each task of the current page. Its tables use the blog's `.tableWrap` frame and scroll inside it, so the page never scrolls sideways. Its one script loads the Zero client, which no other page carries. An unfinished leaderboard row takes `muted`, and the page's status line takes `blue`. This page is part of the public site, not the app: the app's in-app guides (`services/api/src/ge_api/docs_seed/`) document the app's own Benchmarks page, so this page is described here and in the public-listing section of `okf/datasets/custom-benchmarks.md`.

The leaderboard shows its header and five rows, then scrolls the rest inside its frame under a sticky header, with the article tables' bottom fade while rows sit below; a sort keeps that height and returns to the top, and print shows every row. Model, harness and version, and reasoning share one cell: the model above, the rest in `muted` beneath, and its heading offers all three sorts. Numbers sit right in tabular figures. Tokens read compact at four significant digits on any scale (454.7M beside 1.477B), with the exact count in the cell's title and in text only a screen reader reads. The three per-round columns carry "per round" as a `muted` line under the heading. No cell carries a coverage note, shown, spoken or in its title: a row with no complete round shows its summed figures, and its Tasks count (184/330) is the coverage. A part that flags its cost as estimated changes nothing a visitor sees. From 1024px wide the leaderboard needs no sideways scroll; narrower, Rank and Model stay pinned while the rest scrolls, and the right-edge fade marks more columns. At 600px and below only Model stays pinned, its name on one line, Rank scrolls sideways with the data (its heading still sticks to the top), and number headings wrap, so two data columns show beside the model at 390px. In the task table the position and trial count hug their numbers, so the task takes the spare width; a task reads by its name and version (`finqa-530-fork v1`), with its org before them (`acme/finqa-530 v1`) only when another org in the listing uses the same name, as the app's Analyze board does, a name keeping its org through a reconnect's partial read until a complete read shows it unshared; an org never breaks inside itself, so a long name moves to its own line after the slash, and a long name wraps inside itself; a task's title shows beneath its name only when it differs from the name, and each task's graded runs scroll sideways in a keyboard-reachable frame of their own. Checked in Chrome on 2026-11-14 at 1440, 1024 and 390px wide against live results.

Between the leaderboard and the task list sits Analysis, a heading with no caption over one tile with no note in it. The tile opens with a chip for every domain and capability pair the part lists, reading "Domain · Capability" with its task count in `muted`, biggest first, and the first is picked; a picked chip has a lime border. Below them, one sizing rule (`analysisLayout`) lays out the row from its width and the number of bars. The bars frame sits against the tile's right edge, exactly as wide as its bars need, and the ring is centred in the space left of it, 40px away. Each bar's slot is the room the bars could take (the row less a 300px ring and the gap) split between the bars, held between 40 and 64px, and the bar takes three quarters of its slot. The names under the bars lean 20 degrees off upright, so the bars frame also keeps, on its left, the part of the longest name that leans past the first slot, taken from the ring's space and never from a slot. So 11 bars at 1440px get 64px slots beside a 460px ring, 20 bars get 43px slots beside a 302px ring with no sideways scroll, and past the 40px floor the bars scroll inside their frame. The ring is 300 to 460px across, the top keeping the tile from towering, and these sizes limit no data. A row narrower than two 300px rings and the gap (at 390px) stacks chips, ring and bars, the ring as wide as the row and the bars slotted against that width. The chips are the tile's only control. The ring has the count of labelled tasks in its centre and prints each slice's share inside the slice when it has room, with ECharts' own label fitting dropping the rest; each share takes whichever of the theme's darkest and lightest tokens (`--fg` and `--raised` in light, `--bg` and `--fg` in dark) reads better on its slice. It takes no click; hovering a slice, tapping it on touch, or reaching a chip by keyboard shows a card with the domain's name, definition, tasks and share; a keyboard focus first scrolls a ring that is off the screen into view. The picked pair's domain has an outlined slice. Tasks with no domain label stay out of the ring, and the page prints no line about them. The bars stand upright, one per model with a mean on the picked pair's tasks, best first from the left, each in its row's colour. Each bar's mean sits above it (below a negative one), and under it the model's name leans up and to the right, 20 degrees off upright and ending under its bar, both lines whole, with its harness, version and reasoning smaller and in `muted` beside it, so one model on two harnesses reads as two bars. Dotted gridlines mark every 0.25 of a 0 to 1 score, with no axis numbers. The bars column (means, plot and names, the names measured in the page's font) is as tall as the ring, its plot never under 240px; when that floor makes the column taller, the ring is centred against it. Stacked, the plot is 240px. When the row is narrower than the bars, they scroll sideways inside a keyboard-reachable frame, so at 390px the page itself never scrolls. A bar's hover card gives how many of the pair's tasks the model was scored on, and a model with no score has no bar. A pair no model has a score on says so in one line, given the room the bars would have had beside a 300px ring, and a part with no pair draws the ring alone in one column. A live update keeps the picked pair while it still exists, otherwise it falls back to the biggest. It redraws the charts in place and never rebuilds them. A part the section cannot draw hides the section and logs the error, and the leaderboard and task list still draw. A part with no labelled domain leaves the section hidden without an error, since the ring has nothing to show. Checked in Chrome on 2026-11-14 at 1440, 1024 and 390px wide, light and dark, against the live RandomBench listing, and at 1440px with 20 bars.

Under the tile sits one See more button, closed on load, reading "See less" while open; with no tile there is no See more. Opening it the first time loads its charts' code and puts two tiles of the same look under the tile, each with a title and no caption or note; if that code fails to load, See more closes again and the next opening tries again. A group takes the colour it has in the tile; a group the tile lacks takes a colour no tile group has. Per round draws each model group's cost per round as the tile's own bars, through the same bar builder and sizing rule in its stacked form, cheapest first from the left, each in the group's tile colour. With no ring beside them, the slots grow past the ring row's 64px, up to 96px, until the bars fill the tile, and a block that stops short sits centred. A Cost and Total tokens switch, styled as the tile's chips with Cost picked first, moves the same chart to total tokens per round. The axis is linear from 0, and each bar prints its value in three figures ("$13.6", "1.48B") so it fits the 40px least slot; its hover card and the hidden table give the exact value. Score against cost puts one dot per group at its cost per round across and its mean score up, in its tile colour, with no whiskers. The score axis runs from a tenth below the lowest score to a tenth above the highest, each rounded out to a tenth and held within 0 to 1, as the app's Score against cost card fits its own; the cost axis starts at 0. Each name (model, then harness, version and reasoning smaller in `muted`) sits right or left of its own dot, at most its own height up or down, cheapest dot first, clear of every name, every dot and every other name's `--rule` line, and its own line crosses no dot, name or line. When any name has no such spot, the dots lose their names and a list under the chart gives one row per group, cheapest first: its colour swatch, its name, its harness line, its mean score and its cost per round. The rows run across as many 232px columns as the tile holds: four at 1440, three at 1024, one on a phone. On the live RandomBench listing the list shows at every width up to 1440px, because its 11 scores sit between 0.59 and 0.73 and their two-line names cannot all clear one another. Cost ticks print in the same three figures and drop where they would collide. The scatter is 32px per group plus 64px tall, never under 360px, so the names fit in one column above the 28px band the cost ticks keep. Every group with the value is drawn, with no control to pick a lineup. A group with no value has no bar or dot, as a model with no mean has no bar on the tile, and a measure no group has says so in one line. Closed, the tiles draw nothing; a live update while closed shows when they open again, and while open they redraw in place. Checked in Chrome on 2026-11-15 at 1440, 1024 and 390px wide, light and dark, against the live RandomBench listing, with a sweep every 10px from 1440 down to 360px finding no width where every name fits.

## Usage

- Do keep the landing's one headline, live counts, artwork, and one filled button style.
- Do keep charts to three series, with direct labels, markers and a data table.
- Do use `draft` only for in-progress and error states.
- Don't carry meaning in color alone, or imply the artwork is a product screenshot.

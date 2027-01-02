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
  - "web/src/lib/docs-block-types.ts"
  - "web/src/lib/public-docs.ts"
  - "web/src/components/docs/docs-blocks.tsx"
  - "web/src/components/docs/docs-table-extension.tsx"
  - "web/src/components/docs/public-docs-block-scroll.tsx"
  - "web/src/app/docs/layout.tsx"
  - "web/src/app/docs/page.tsx"
  - "web/src/app/docs/[[]slug[]]/page.tsx"
  - "web/src/app/robots.ts"
  - "web/src/app/sitemap.ts"
  - "web/src/app/llms.txt/route.ts"
  - "web/src/instrumentation.ts"
  - "web/src/lib/robots-policy.ts"
  - "web/src/components/docs/docs-code.tsx"
  - "web/src/lib/code-languages.ts"
  - "web/src/lib/code-language-metadata.ts"
  - "web/src/components/docs/docs-diagram.tsx"
  - "web/src/components/docs/docs-editor-image.ts"
  - "web/src/components/docs/docs-reader.tsx"
  - "web/src/components/docs/docs-reader.test.tsx"
  - "web/src/components/docs/docs-default-guide.test.tsx"
  - "web/src/components/docs/docs-dock.tsx"
  - "web/src/lib/docs-context.tsx"
  - "web/src/lib/docs-context.test.tsx"
  - "web/src/lib/sandboxes-docs.test.tsx"
  - "web/src/lib/docs-context.tab-reveal.test.tsx"
  - "web/src/lib/docs-reveal.test-support.tsx"
  - "web/src/components/view-tab.tsx"
  - "web/src/lib/docs-targets.ts"
  - "web/src/lib/benchmark-views.ts"
  - "web/src/lib/router-transitions.ts"
  - "web/src/instrumentation-client.ts"
  - "web/src/components/account-scoped-shell.tsx"
  - "web/src/lib/viewer-cache.tsx"
---

# Documentation rendering

The typed client validates page, hierarchy and search responses before use. It
preserves cancellation while reading response bodies and reports validation
details through the shared API error policy. The block renderer preserves anchors, line breaks,
table headers, widths and merged cells; each block’s styles stay separate from
its nested children. Optional block-level discussion controls also reach nested, list and
toggle children; selected blocks remain identifiable by their persisted IDs. Empty table
cells default to empty content. Consecutive
bullet and numbered items use accessible lists, legacy toggleable headings provide
disclosures, and read-only checklist controls expose their checked state. Invalid preview spans are limited before table layout, and invalid
numbered-list starts continue the current sequence. An overlapping preview span
does not release a longer occupied rowspan early. Links with backslashes or ASCII
control characters are rejected and render as text; image URLs must name the
authenticated documentation image route. An image with its preview disabled has
a reveal button and is not fetched until opened. Both revealed and preview images
share at most two active loads, with three failure-only retries and an explicit retry control after exhaustion. Native editor image previews use the same admission and retry policy and release their slot when removed.
Video URLs must name the authenticated documentation video route. A video block renders the
browser's player with controls and inline playback above its caption, at its saved width and
alignment, and fetches only the video's metadata until it is played. A block that hides its
preview shows its name as a button that reveals the player, as images do. A video block naming
any other URL shows "Video unavailable". That notice, "Image unavailable" for a bad image URL,
and the image retry notice share one component in the error status color.

Code blocks render through `docs-code.tsx`; language names and window kinds come from
`web/src/lib/code-language-metadata.ts`, while `code-languages.ts` attaches grammars for the editor and `source-code.tsx`. An untitled `bash`, `sh`,
`shell`, `zsh` or `console` block is a terminal window whose `$ ` lines are commands, and Copy
takes those commands without their prompts. `docsCopyText` builds that paste, and
`docs-code.test.ts` runs every guide `docs_seed.json` lists through it: a block pastes every custom
`CODEX_HOME` command it shows, a repeated line included, each with a quoted home (an unquoted one fails) and running `codex` itself (ended by whitespace or a shell metacharacter, so `codex<&0` counts and `codex-login` does not) on that same line after a `mkdir -p` of that home, and a cross-machine command (`scp`, `rsync`,
`sftp`, `ssh`, each ended the same way, so a local `ssh-keygen` is not one) or a second `# on …` label gets a block of its own. Any other block is a file window that copies exactly,
titled by an optional first line `# file: name` that stays in the DOM, hidden, so comment offsets do not move.
Adjacent code blocks form one tabbed group, and a passage link into a hidden tab selects it.
Since 2027-01-02 (STA-2146) that group's strip moves and selects with Left, Right, Home and End.
A quote with a blue, green, yellow or red background is a Note, Tip, Warning or Danger callout,
and a numbered run with any nested children is drawn as steps. None of these needs a new
stored block type.

`DocsBlocks` accepts an optional `renderAfterTable?: (blockId: string) => ReactNode` callback for
top-level `table` blocks with non-array table content. Each such table renders inside a `Fragment`
keyed by its `block.id` with non-nullish, non-false output immediately after the table wrapper,
preserving block IDs, order, and discussion controls without synthetic sibling keys, and is not
forwarded into nested child blocks. Only the signed-in published `DocsReader`
supplies this callback, rendering `DocsTableExtension` (`web/src/components/docs/docs-table-extension.tsx`)
with `{ slug, blockId }`. The default `DocsTableExtension` returns `null` with no imports or requests
([ADR-0122](../adrs/adr-0122-in-app-docs-table-extensions.md)); public SSR, preview, history, and
suggestion renderers omit the callback.

Mermaid diagrams render locally into sanitized SVG images, in a white theme set at
initialization that a diagram's own directives cannot change. Mermaid 13 always draws
labels as SVG text, and the sanitizer drops any `foreignObject`. Configuration
directives, embedded resources and unsafe CSS are rejected; ordinary color rules
remain supported. Plain diagram labels, including round and diamond nodes, and
descriptions, sequence messages and notes, and supported state and pie labels may
contain web addresses and words such as data or file; resource
directives remain rejected before rendering. An attribute mixing local and external
URLs is removed whole; local-only markers remain. A failed runtime load can be
retried by a later diagram;
invalid diagrams retain their source as a readable fallback.

## Reader

The bottom-left account menu (`UserProfileMenu`) opens a resizable documentation pane on the right of the mounted workspace on `xl+` viewports (`>= 1280px`, `DOCS_MODAL_QUERY = "(max-width: 1279px)"`, `data-theme="light"`, [ADR-0132](../adrs/adr-0132-persistent-left-navigation.md)).
The dock's `aside`, workspace and wrapper use `overflow-clip`, not `overflow-hidden`, so a passage jump or an app reveal scrolls only the reader pane or the app's own pane, never the shell that holds the sidebar.
The authenticated shell and documentation render immediately; no benchmark
cache opens before routed app content. A cross-tab account change removes the private reader,
editor, recovery state and command palette, leaving role-neutral navigation and Reload.
It also unmounts Zero and live-event providers so their old-account connections close.
Since 2026-12-16 the same happens for a change another tab announces before the shell mounts, which the document's early token mint hears ([ADR-0057](../adrs/adr-0057-document-start-token-mint.md)).
An in-tab identity change, dev switch or verified sign-in alike, unmounts account-scoped content, replaces the tab's query cache with an empty one and remounts before the new identity renders; a same-identity rerender or token refresh keeps it.
Narrow screens (`<= 1279px`) use a modal reader, make the sidebar, mobile header and workspace inert,
suspend the command palette, and return focus to `[data-docs-trigger]`, `[data-user-menu-trigger]`, or `[data-mobile-nav-trigger]` on close. Focus wraps among visible modal controls,
including disclosure summaries.
Navigation starts open and its manual collapse state is saved locally. Search,
hierarchy, section links and ordinary inline guide links remain in the pane;
deeper headings nest under the preceding higher-level section heading in the tree
outline, selecting a hidden child guide or subsection expands its collapsed
ancestors, selecting a guide or section reveals its bound app target (preferring
a mounted target when multiple targets bind the same section, skipping
permission-gated targets unavailable to the viewer, and walking enclosing ancestor
headings from nearest parent outward for unbound subsections), modified link clicks
retain browser behavior and section links preserve the current workspace query. Fragment-only article links select their passage without overwriting
an app-owned fragment. A hierarchy error is shown as an error, not an empty catalog.
Historical guide URLs highlight the
current guide in the tree. Switching guides returns the reader
to the title unless a passage is selected; selecting a nested passage opens its
parent disclosures. Explicit missing guides show an
error and an unspecified entry selects an available guide, retaining it through
hierarchy reordering while it remains published. Definitive access errors hide
stale cached content. A passage link becomes a comment anchor only after its
block is found in the loaded guide revision; a missing block leaves a page-level
selection. Existing text selections still require the revision the reader saw.
Changing the selected guide or passage (`docs.selectedSlug` or `docs.blockId`), including via Follow, automatic context, or `popstate`, clears a stale passage anchor pointing elsewhere so the outline and article highlight move to the newly selected section (STA-1947).
Search accepts 2 to
200 characters, and Back restores the selection in its URL. Shared guide URLs
retain passage query parameters and inherited fragments; choosing a different
guide clears an inherited documentation fragment while preserving an app-owned
fragment; closing the reader clears a legacy documentation fragment too. A URL with
`docs` and a fragment but no `docsBlock` treats the fragment as a documentation
passage. Generated selections always carry `docsBlock`; an empty value means
a whole guide. Direct whole-guide URLs without a fragment gain that empty marker
before a later workspace fragment is written, so closing Docs preserves output links. App navigation retains a selected guide in the URL,
including same-route filter changes. Legacy fragment passages are carried into fallback URLs as docsBlock. The reader uses its
own white page in both app themes (a nested `data-theme="light"`, turned white by `docs-surface.module.css`) and receives published live updates. Page rows and section
rows keep one left edge, with the expand control after the label. A target's `audience` (`write`, `admin` or `owner`) matches the
settings section it opens, so a reader never gets a control for a section they cannot see.
`DOCS_TARGETS` omits links to Settings sections absent from the build, including links
to controls within those sections, and omits links to Hub sections absent from
`TASKS_SECTIONS`, so the 47 Agent Control Plane targets exist only in a build that
registers `sandboxes`. The nine sandbox-detail targets host `/tasks/sandboxes` and
its descendants; the tab and section targets host `/tasks` exactly. A direct URL to
an unknown section still opens Credentials.
When the build includes them, `settings-usage` and `settings-charges-balance` open the Usage section every account has and bind to the Usage and Balance and add credit passages in the Organizations guide that build adds. `settings-charges` opens the platform owner's Charges section and binds to its passage in that build's People and compute usage guide.
`tasks-agent-traces` has no `audience` restriction. Every signed-in user can
reveal the Workflows panel at `/tasks?section=workflows`.

## Following app context

Scroll to selection is opt-in. Registered targets connect controls and guide
passages in both directions through the tree and inline links without a separate
per-target button row at the bottom of the article. The reader ignores a page binding whose
key is not in `DOCS_TARGETS`. One example is the `registry` binding that an installation's
imported Registry guide keeps after the Registry page was removed (#1791). Another is
`tasks-skill2env`, removed with the Skill2Env tile on 2026-11-21, which a stored Tasks guide keeps
until a guide update brings its draft to the file. When revealing a target on
the current route whose `href` carries a different `section` or `tab` query
parameter (such as `/settings?section=...` or `/tasks?section=tasks`), the
provider pushes the target URL before focusing its control. On opening, a visible contextual control takes precedence
over its generic route; on Hub and Settings routes a visible target matching the active section and tab takes
precedence over unrelated controls, and a last focused or clicked control wins only
when it matches that active section and tab (or no active target matches). The task section named by
`?view=` or `?file=` still wins within candidates. A target that mounts later (for example a lazy panel)
refreshes the opening context until an explicit guide is chosen; an automatic opening-context selection
stays refreshable while the app route (pathname plus non-docs query) is unchanged, a manual or URL selection stops it, and navigating to another app route with Follow off pins the selected guide. The workspace's own modal `inert` state does not hide its controls.
The observer reacts to target changes and `hidden`, `inert` or `aria-hidden` updates, not class or style changes. With Follow enabled, reopening after focusing a different contextual control selects
its bound guide. Follow disabled preserves the selected guide; explicit guide links
and manual selections take precedence over captured context. Programmatic reveal
focus does not count as a new user context when the dock is reopened.
While an App Router navigation away from the current location is pending, whether a link
(such as a Settings tab), `router.push` or `router.replace` started it, the provider writes
no docs history and does not reread the guide from the old URL. Once the app moves, the last
docs change made meanwhile (a follow, a pick or closing the dock) is moved onto the URL it
reached, even when that URL copied the old `docs` parameters, as a drill-down that
writes the whole query does; Back or Forward keeps the traversed entry's own guide. A guide picked during the wait
lands in the navigation's own history entry instead of adding one. Next reports each start to `onRouterTransitionStart`,
which `web/src/instrumentation-client.ts` passes to `web/src/lib/router-transitions.ts`. Next
discards a pending navigation when history is pushed or replaced, which is what kept Settings
on its old tab when Follow was on.
Followed controls are retained until the reader resolves a published binding; an
unbound control leaves the selected guide alone. A renamed guide can resolve
its target after the page loads, and Task QA reveals are offered only to admins.
Incidental clicks on the workspace
wrapper do not select a target. A control that opens a guide itself carries `data-docs-opens-guide`,
and following skips its clicks and focus, so the guide it selects is not replaced by the target around it;
the Credentials row's "How to call models" button and the API keys "How to use a key" button carry it.
The API keys deletion control registers `settings-api-keys-call-records-deletion` on
`/settings?section=api-keys`; following selects its passage and revealing focuses the control region without submitting a deletion.
A reveal may open a safe list route and wait
for its visible control; hidden controls remain pending until they become visible. Run
setup falls back to Hub (`/tasks`), including from the benchmark builder.
My benchmarks, Create custom benchmark and Build with agent use the same fallback.
Revealing a missing control from another Hub section or tab returns to My benchmarks.
The two actions require write access. A pending Build with agent reveal explains
why the link may be absent. The reader ignores the retired `tasks-new-draft` target
in older guides. The Drafts heading keeps the `tasks-new-task` block ID for bookmarks.
One retired link is replaced on each arrival at its exact URL, including client navigation that brings an
already mounted reader onto it: on `/tasks?section=sandboxes&tab=triggers`, the `docs=tasks&docsBlock=tasks-new-task`
parameters become `docs=sandboxes&docsBlock=sandboxes-trig-head` only for an owner, in a build that
registers `sandboxes-triggers`, when the published `sandboxes` guide binds
`sandboxes-triggers` to `sandboxes-trig-head`. The replacement comes from a retired-link row in
`docs-targets.ts`, keeps any other query parameters, and leaves every other explicit link
including the same block ID on another route and a Drafts passage selected after the reader mounts on the same app route.
Task QA falls back to the benchmark library, remains pending through the Community list, and
appears on custom benchmark details. Other benchmark route families cancel it. Selecting its tab can follow that context.
The Analyze board's Sector section carries `analyze-sectors` (the `/benchmarks` route family, bound to the
Analyze guide's Sectors section). Where that section is not on screen, a reveal shows the target's notice, opens
the benchmark library when the viewer is outside the benchmark routes, clicks the page's Analyze tab when another tab
is selected, and stays pending until the section mounts.
Each of the board's other eight sections has its own row the same way (`analyze-cost`, `analyze-time`,
`analyze-outcome`, `analyze-reliability`, `analyze-significance`, `analyze-behaviour`, `analyze-judge` and
`analyze-tasks`). Those nine rows and `task-qa` carry a `view` (`analyze`, `qa`), the `?view=` tab that shows them.
`ViewTab` draws `data-docs-view` and `aria-selected` on every tab of the custom and catalog benchmark pages, and a
reveal whose anchor is not mounted clicks the unselected tab for the row's `view` once on each visit to a page, and
finding that tab already selected counts as the click, so a tab the user picks next stays selected on that page while the
section cannot mount, and a second benchmark or a benchmark reopened after the library still gets its Analyze tab;
following ignores that click. The nine Analyze rows are not hosted on an
analysis report (`/benchmarks/analyses/<id>`), which has no tab strip or board, so a reveal there opens `/benchmarks`. A
button carrying the target's own `data-docs-follow-target` and `aria-pressed` or `aria-selected`, as the Harnesses Library and My harnesses
tabs do, is clicked the same way. A trial page carries `trial-transcript` (its transcript pane), `trial-grades` (its grades pane)
and `trial-analyze` (the SE analyze control, drawn once the run has finished, on the control's own span, which
`empty:hidden` hides while it draws nothing, so a reveal shows the notice then) on `/trials`, which has no
guide of its own, so a reveal elsewhere opens `/tasks` with a notice. A custom benchmark's tab strip carries
`custom-benchmark-tabs` on `/benchmarks/custom/<id>` and not on the `/benchmarks/custom` list, where a reveal
opens `/tasks` with a notice. A catalog benchmark's strip carries `benchmark-tabs` on `/benchmarks/<id>` and not on
`/benchmarks`, the `/benchmarks/custom` routes or an analysis report, where a reveal opens `/benchmarks` with a notice.
The two tab hosts share `benchmarkDetailKind` with viewer-scope cleanup. It recognizes one benchmark
ID segment under the Library or Custom collection, excluding the collection routes, Task Search and analysis reports.
Guide lookup tries an exact page before the first matching route family.
On `/benchmarks/tasks`, the page owns the `benchmarks-tasks` target so a reveal waits for the Task Search container to mount.
`docs-context.test.tsx` checks that every row is bound in the guide its `slug`
names, as well as the hosts of the new rows (issue #1658, first slice). It and the check that every
binding a guide holds names a registered key read the checked-in guides through one `seededGuides` helper.
`mcp`, `mcp-library` (exact host `/mcp` only), and `mcp-source` (hosts under `/mcp`) map to `mcp-catalog` for the MCP server catalogue list and detail routes (STA-475).
Choosing another guide through selection or browser history, or leaving the
destination route family, cancels the pending reveal. The initial route transition, the target's
fallback page (`/tasks` for the trial rows, `/tasks` for the custom benchmark tabs and `/benchmarks` for the catalog benchmark tabs, none in its host family)
and navigation within that family keep it pending. On narrow screens an explicit reveal closes the reader, while automatic
following keeps it open. Pending guidance remains visible when the dock is closed,
including after the viewport widens. Manual selections
add browser history entries; automatic following replaces them. Disabling Follow
cancels its pending reveals but keeps explicitly requested reveals.

The operator client validates the private starter-guide import response, including
created pages and existing page IDs for the editor handoff. Integration tests in
`docs-default-guide.test.tsx` verify default landing selection, follow-mode
route and passage transitions, browser history restoration and fragment preservation.

## Public guides (SSR)

`/docs` and `/docs/<slug>` (`web/src/app/docs/layout.tsx`, `page.tsx`, `[slug]/page.tsx`) sit
outside `(app)` and render the 30 guides opted into `services/api/src/ge_api/docs_public.json`
directly from checked-in `docs_seed/*.json` files via the pure projection module
`web/src/lib/public-docs.ts` (cached once per process as a deeply frozen snapshot outside
`NODE_ENV === "development"`, with explicit `docsDir` loads uncached,
[ADR-0111](../adrs/adr-0111-public-guides-from-checked-in-files.md)).
`DocsBlocks` imports its block interfaces from `web/src/lib/docs-block-types.ts`, so public pages
import no identity, discussion, proposal, or API client modules and never mount `DocsReader`.
`projectPublicBlocks` unwraps links targeting unlisted `/docs/<slug>` or `/docs/<slug>/...` routes
(such as `credentials` linking to `/docs/settings-admin`) into plain inline text and omits `video`
and authenticated documentation `image` blocks (such as `benchmarks-start-a-campaign-video`).
`/docs` leads with the `quickstart` setup guide followed by all 30 public guides in hierarchy order;
`web/src/app/docs/layout.tsx` marks its outer wrapper with `data-public-guide` so Tag Manager loads
only on public guide documents and mounts `AnalyticsChoicesButton` in the public docs footer;
`/docs/<slug>` emits canonical URLs (`${origin}/docs/<slug>`), search titles, descriptions, and
Open Graph tags, preserves `?docsBlock=` selection and scroll targeting via `PublicDocsBlockScroll`,
and links into the app via plain `<a href="/benchmarks?docs=<slug>...">` full page loads. Any
unlisted, private, or unknown slug redirects identically to `/benchmarks?docs=<slug>` (preserving
`?docsBlock=`).

The public guide footer links to Terms and Privacy on the landing site.
The app sitemap lists the index and opted-in guides. For the indexing rules
on private pages, unlisted guides and redirects, see
[ADR-0117](../adrs/adr-0117-app-search-indexing.md).

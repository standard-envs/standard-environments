---
type: architecture
title: "In-app collaborative documentation"
description: "Private published guides beside the app, operator drafts and revision-bound contributions."
resource: "services/api/src/ge_api/services/docs.py"
status: draft
tags: [architecture, web, api, documentation]
sources:
  - resource: "okf/architectures/live-events.md"
  - resource: "okf/architectures/content-addressed-storage.md"
covers:
  - "services/api/src/ge_api/services/docs.py"
  - "services/api/src/ge_api/routers/docs.py"
  - "services/api/src/ge_api/db/tables/docs.py"
  - "services/api/src/ge_api/docs_seed.json"
  - "web/src/data/docs-client.ts"
  - "web/src/components/docs/**/*"
  - "services/api/migrations/versions/20261105_collaborative_docs.py"
  - "services/api/migrations/versions/20261105_doc_comment_visibility.py"
  - "web/src/lib/docs-context.tsx"
  - "web/src/lib/docs-targets.ts"
  - "web/src/app/(app)/docs/**/*.tsx"
---

# In-app collaborative documentation

Vetted, signed-in users read published guides and contribute comments or proposals.
Admin and Dev operators maintain private drafts and publish explicitly. The landing
site serves no documentation, and image reads require the same authenticated API.

## Reader and app navigation

The header's Docs control opens a left pane beside the mounted app. The existing
pane resizer saves its width; only narrow screens use a modal reader. Legacy
`/docs` links open this split view; search, hierarchy and outlines stay in the pane.
The reader has its own light gray paper palette in either app theme, including
navigation and feedback controls; its tokens do not reach the adjoining app.
Guide navigation starts visible at every pane width and has an arrow to collapse
or expand it; reducing the pane width does not hide it automatically.
Reader typography and spacing use a compact document scale shared with previews.

Scroll to selection is opt-in. Declared app target keys connect app interactions
to guides without cancelling the app's interaction. Choosing a bound guide or
section also reveals its app target while this toggle is on. Show in app reveals a mounted
target or opens its safe list route; it never activates a submit control. A target
that needs an item first returns the reader to the list where they can choose one.
On narrow screens, Show in app dismisses the modal so its destination is usable.
Those reveals remove reader-open URL parameters while retaining the passage for
reopening. Reader-driven focus does not trigger reverse following.
An unspecified docs entry chooses an available published guide; an explicit
missing guide remains an error. Back restores the previous guide selection.
Automatic context changes replace the current history entry; manual selections
add an entry. Follow-off navigation preserves the selected guide.

## Editing and publishing

Full-screen authoring uses BlockNote; structured blocks retain IDs across ordinary
edits and moves. Cloud SQL stores immutable revisions with draft and publication
pointers. Expected-revision guards refuse stale writes. Draft metadata, source
references and draft-only assets are not available through reader APIs.

Editing links use stable page IDs, so changing a draft slug leaves them usable.
Pending local edits survive in-app history navigation in memory for the current
operator. Role changes, sign-out and shell unmount clear recovery. A changed
server revision blocks automatic saving of a recovered draft.

Block proposals are applied to their immutable base and the combined document is
validated before admission. Conflicting IDs are refused, while IDs freed by a
replaced subtree remain usable.
Admission and acceptance validate the same snapshot, including contextual targets.

Accepting a proposal writes a draft revision. It does not publish that revision.
Revision history allows an operator to restore earlier content into a new draft.
Page creation, edits and proposals reserve the creation slug `new`; new-page
proposals require a nonblank title before admission. Proposal caches separate
reader and operator audiences, including changes to the same account's role.

The initial seven guides import as drafts only when their slugs do not exist,
including historical published aliases. Existing owners remain parent targets;
manual edits remain authoritative, with no automatic OKF synchronization.

## Discussion and assets

Comments retain their original revision, block text and optional selection quote.
A modified or deleted block leaves the comment under Earlier text rather than
attaching it to a guessed passage. Replies and decisions retain their authors.
Proposals are visible to vetted readers and operator decisions do not erase them.
Draft-created threads and their replies stay operator-only after publication.
Thread audiences are immutable; legacy root visibility follows publication time.
Discussion opens on demand; repeated Docs clicks preserve one discussion region.
Operator proposal queries also subscribe to private draft events.

Images use the existing CAS bucket and authenticated docs asset routes. Only
supported image formats are admitted; references are checked against visible
revisions before a reader receives an asset. No docs image is written to the
landing site's public assets or the Batch run bucket.
Image proposals require uploaded metadata before admission. PNG, JPEG, WebP and
GIF uploads stay under 8 MiB, 100 frames and 25 million total decoded pixels.

The editor offers image upload and Mermaid templates with preview. Mermaid code
renders locally as sanitized SVG images; resource embeds and configuration
directives are refused, and invalid diagrams retain a readable source fallback.
Table previews and published content retain declared headers, column widths,
cell formatting and spans, including accessible row and column header roles.

## Live updates

Committed publication and contribution changes wake the docs reader subject over
the existing Postgres NOTIFY and SSE connection. Private draft changes use an
operator-only subject. No docs query polls for changes.

## Verification boundary

The feature's focused checks cover draft privacy, conflicts, historical anchors,
proposal decisions and browser interaction. Real-provider admission, deployed
behavior and publication are reported separately from local checks.

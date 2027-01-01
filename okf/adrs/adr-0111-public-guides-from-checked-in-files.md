---
type: adr
title: "ADR-0111: Serve public documentation guides from checked-in files"
description: "Serve the 30 opt-in public guides as server-rendered HTML at /docs and /docs/<slug> directly from checked-in docs_seed files listed in docs_public.json, with zero new unauthenticated API surface and zero database migration."
resource: "services/api/src/ge_api/docs_public.json"
tags:
  - adr
  - documentation
  - web
  - seo
  - security
status: stable
timestamp: "2026-12-28"
sources:
  - "services/api/src/ge_api/docs_public.json"
  - "web/src/lib/docs-block-types.ts"
  - "web/src/lib/public-docs.ts"
  - "web/src/components/docs/public-docs-block-scroll.tsx"
  - "web/src/app/docs/layout.tsx"
  - "web/src/app/docs/page.tsx"
  - "web/src/app/docs/[slug]/page.tsx"
  - "web/src/lib/docs-editor-return.ts"
  - "web/src/components/docs/docs-feedback.tsx"
  - "images/web/Dockerfile"
  - "scripts/build_hosted_image.py"
  - "web/next.config.ts"
related:
  - "okf/adrs/adr-0010-invite-only-hosted-dev.md"
  - "okf/architectures/in-app-docs.md"
  - "okf/architectures/docs-rendering.md"
  - "okf/architectures/docs-authoring.md"
  - "okf/runbooks/workos-auth-foundation.md"
links:
  - "https://linear.app/standard-environments/issue/STA-1805"
  - "https://linear.app/standard-environments/issue/STA-1749"
---

# ADR-0111: Serve public documentation guides from checked-in files

## Status

Accepted on 2026-12-28 for [STA-1805](https://linear.app/standard-environments/issue/STA-1805) and [STA-1749](https://linear.app/standard-environments/issue/STA-1749).
It amends decision 3 of [ADR-0010](adr-0010-invite-only-hosted-dev.md).

## Context

The in-app documentation guides (`services/api/src/ge_api/docs_seed/*.json`) previously sat behind the authenticated `(app)` route group, where `/docs` and `/docs/<slug>` redirected signed-in users to `/benchmarks?docs=<slug>` and signed-out visitors to `/auth/sign-in`. Search engines and AI tools could not crawl the product guides at `https://dev.standardenvs.com/docs`.

Research (`STA-1787`) verified that production holds no unmerged edits beyond the checked-in core guides, `PageIn` rejects unknown keys inside guide JSON files, and the hosted proxy (`authkitProxy`) only attaches session headers while `(app)/layout.tsx` enforces sign-in redirects.

## Decision

1. **Opt-in public manifest.** `services/api/src/ge_api/docs_public.json` lists the 30 opt-in public guides (the 29 non-admin core guides plus `billing`) with search-friendly titles and descriptions. `settings-admin` and hosted-only guides (`settings-billing-organizations`, `settings-people-usage`) are excluded by default. Guide JSON schemas stay unchanged and no database migration is added.
2. **Pure shared projection module with process-lifetime snapshot caching.** `web/src/lib/public-docs.ts` (using pure types in `web/src/lib/docs-block-types.ts`, with zero Next.js, React, identity, or API client imports) loads only slugs opted into `docs_public.json` and projects their blocks for public rendering so both `web/` and `landing/` (`sitemap.ts`, `llms.txt`) share one source of truth. Because the checked-in JSON files are immutable assets baked into the web image (not mutable database rows), `loadPublicDocsEntries()` and `loadPublicDocsCatalog()` deeply freeze and cache the default bundled snapshot once per process outside `NODE_ENV === "development"` (keeping explicit `docsDir` loads uncached), so requests and unknown-slug redirects do O(1) lookups with zero per-request disk I/O while routes remain dynamic for runtime `GE_WEB_ORIGIN` and `GE_WEB_GTM_ID` settings (`ADR-0112`):
   - Links targeting unlisted `/docs/<slug>` or `/docs/<slug>/...` routes (such as `credentials` linking to `/docs/settings-admin`) unwrap into their plain inline text spans.
   - `video` blocks and authenticated documentation `image` blocks (`^(?:/api/ge)?/docs/(?:images|videos)/`) are omitted on public pages (such as `benchmarks-start-a-campaign-video` in `benchmarks`), preventing signed-out 401 media fetches.
3. **Public SSR routes outside `(app)`.** `web/src/app/docs/layout.tsx`, `page.tsx`, and `[slug]/page.tsx` sit outside `(app)` so signed-out visitors and crawlers receive full server-rendered HTML with canonical URLs (`${origin}/docs` and `${origin}/docs/<slug>`), titles, descriptions, and Open Graph tags.
   - `/docs` features the `quickstart` setup guide first followed by the grouped catalog of all 30 opted-in guides.
   - `web/src/app/docs/layout.tsx` sets `data-public-guide` on its outer wrapper (outside any Suspense boundary) so Tag Manager (`ADR-0112`) distinguishes public guide documents from signed-in recovery shells, and mounts `AnalyticsChoicesButton` in the public docs footer.
   - `/docs/[slug]` renders blocks through `DocsBlocks` (never `DocsReader`, which calls `useIdentity`), preserves `?docsBlock=` selection and scroll targeting, and links back into the app with plain `<a href="/tasks?docs=<slug>...">` anchors (via `DEFAULT_APP_PATH`, [ADR-0132](adr-0132-persistent-left-navigation.md), never Next.js `<Link>`) so Tag Manager never shares a browser document with a signed-in page.
   - Any unlisted, private, or unknown slug redirects identically to `/tasks?docs=<slug>` (preserving `?docsBlock=`), disclosing nothing about private or admin guide slugs.
   - `web/src/app/(app)/docs/[slug]/edit/page.tsx` remains inside `(app)` and stays strictly authenticated.
4. **In-app editor and feedback links stay in `(app)`.** `web/src/lib/docs-editor-return.ts` defaults fallback return paths to `/tasks?docs=` (`DEFAULT_DOCS_RETURN`, derived from `DEFAULT_APP_PATH`), and `web/src/components/docs/docs-feedback.tsx` links `Read published` to `/tasks?docs=<slug>&docsBlock=<block_id>` so operators stay inside the authenticated reader.
5. **Web image staging excludes `docs_seed/media/`.** `images/web/Dockerfile`, `scripts/build_hosted_image.py` (`_WEB_INPUTS` + `_web_docs_inputs`), and `web/next.config.ts` (`outputFileTracingIncludes`) stage only `docs_seed.json`, `docs_public.json`, and direct `docs_seed/*.json` files into both build and standalone runtime layers, excluding `docs_seed/media/`.

## Alternatives considered

- **Expose unauthenticated FastAPI docs read routes.** Rejected: widens the unauthenticated API and bridge surface and couples crawler availability to database reads.
- **Embed a `public` boolean inside each `docs_seed/<slug>.json`.** Rejected: `PageIn` forbids extra keys, and a single opt-in allowlist (`docs_public.json`) makes public exposure auditable in one file.
- **Serve 404 for unlisted slugs on `/docs/[slug]`.** Rejected: breaks existing signed-in links to hosted or admin guides and distinguishes private slugs from missing ones.

## Consequences

- Zero new unauthenticated API endpoints or database migrations are required.
- Adding a guide to `docs_public.json` automatically exposes it at `/docs/<slug>`, in `/docs` navigation, and to downstream `sitemap.xml` (`STA-1806`) and `llms.txt` (`STA-1811`) generators.
- Static boundary tests enforce that public `/docs` routes and `DocsBlocks` never import identity, discussion, proposal, or API client modules.

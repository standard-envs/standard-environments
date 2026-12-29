---
type: adr
title: "ADR-0113: Generate a Short llms.txt from Public Guides"
description: "Replace the hand-written landing/public/llms.txt with an Astro build-time endpoint that summarizes main features, billing, and the optional live benchmark count, and lists every opt-in guide from docs_public.json."
resource: "landing/src/pages/llms.txt.ts"
tags: [adr, landing, llms-txt, docs, seo]
timestamp: "2026-12-29"
status: stable
supersedes:
  - "okf/adrs/adr-0033-hand-written-llms-txt.md"
sources:
  - "landing/src/lib/llms.ts"
  - "landing/src/pages/llms.txt.ts"
  - "landing/tests/llms-txt.test.mjs"
  - "landing/tests/landing-build.test.mjs"
  - "services/api/src/ge_api/docs_public.json"
  - "web/src/lib/public-docs.ts"
  - ".github/workflows/deploy-landing.yml"
  - "CLAUDE.md"
related:
  - "okf/adrs/adr-0033-hand-written-llms-txt.md"
  - "okf/adrs/adr-0111-public-guides-from-checked-in-files.md"
  - "okf/runbooks/main-vm.md"
links:
  - "https://linear.app/standard-environments/issue/STA-1811"
  - "https://linear.app/standard-environments/issue/STA-1749"
  - "https://linear.app/standard-environments/issue/STA-1211"
---

# ADR-0113: Generate a Short llms.txt from Public Guides

## Status

Accepted on 2026-12-29 for [STA-1811](https://linear.app/standard-environments/issue/STA-1811) and [STA-1749](https://linear.app/standard-environments/issue/STA-1749).
It supersedes [ADR-0033](adr-0033-hand-written-llms-txt.md) and finishes the remaining `llms.txt` work from [STA-1211](https://linear.app/standard-environments/issue/STA-1211).

## Context

Under ADR-0033, `landing/public/llms.txt` grew to nearly 4,000 words of hand-maintained prose, including detailed CLI internals and admin-only tool notes, because the in-app guides required a sign-in. With [ADR-0111](adr-0111-public-guides-from-checked-in-files.md), the 30 opt-in public guides are now served publicly at `https://dev.standardenvs.com/docs/<slug>` from `services/api/src/ge_api/docs_public.json`, so AI tools no longer need a long duplicate file.

## Decision

1. **Build-time static endpoint.** `landing/src/pages/llms.txt.ts` calls `renderLlmsTxt` (`landing/src/lib/llms.ts`) to emit `/llms.txt` into `dist/llms.txt` as `text/plain; charset=utf-8`, replacing the deleted `landing/public/llms.txt`. Because `/llms.txt` is not in `run_worker_first`, the Worker does not run for it.
2. **Short summary, no `llms-full.txt`.** The file holds the product summary, access note, qualified Harbor portability sentence (`stock \`harbor run\`, unless it relies on a change the platform has made to Harbor.`), optional open-benchmark count, short **Main features** bullets, **Billing** summary linking to `/docs/billing`, **Setup**, **Public guides**, **Public pages** (Blog and RSS gated on `hasPublicBlog()`), and external Harbor docs. No `llms-full.txt` is generated.
3. **Driven by `docs_public.json`.** `loadPublicDocsEntries()` and `PUBLIC_SETUP_SLUG` from `web/src/lib/public-docs.ts` supply every public guide link and description. `quickstart` (`PUBLIC_SETUP_SLUG`) appears once under **Setup**, and the remaining entries appear under **Public guides**, so adding a guide to `docs_public.json` exposes it automatically while keeping `settings-admin` and hosted-only guides excluded.
4. **Live open-benchmark count with fail-open omission.** At build time, `fetchBenchmarkCount` reads `${SITE_ORIGIN}/` (5 s one-shot timeout, `AbortSignal.timeout(5000)`) and parses `<strong data-count="benchmarks">` (`site-counts`, all published open benchmarks). If the request fails, returns non-200 or non-HTML, times out, or lacks a valid integer slot, the count line is omitted rather than hardcoded or failing the build. When present, the sentence labels the value `(as of the latest site build)` because `/llms.txt` is served statically.
5. **Rebuild on public-guide list changes.** `.github/workflows/deploy-landing.yml` watches `landing/**`, `services/api/src/ge_api/docs_public.json`, and `web/src/lib/public-docs.ts`, and compares all three Git object IDs in its stale-run GraphQL guard so older runs step aside.
6. **Rule update.** In-app docs rule 1 in `CLAUDE.md` points to `landing/src/lib/llms.ts` (and `landing/src/pages/llms.txt.ts` for input loading or response behavior, plus `services/api/src/ge_api/docs_public.json` when guide visibility or metadata changes).

## Alternatives considered

- **Keep hand-written `landing/public/llms.txt`.** Rejected: duplicates the public guides, drifts from `docs_public.json`, and carries developer-only detail.
- **Count `/benchmarks/` cards instead of `/` `data-count="benchmarks"`.** Rejected: `/benchmarks/` reflects only the subset of featured public listings, while the homepage's `site-counts` figure is the full catalog count.
- **Read Cloudflare KV at build time.** Rejected: `deploy-landing.yml` keeps `CLOUDFLARE_API_TOKEN` scoped strictly to the deploy step.
- **Publish `llms-full.txt`.** Rejected: the guides themselves are crawlable public pages under `/docs/<slug>`.

## Consequences

- Adding or removing a guide in `docs_public.json` triggers `deploy-landing.yml` and updates `/llms.txt` automatically.
- `/llms.txt` omits developer-only CLI internals and admin-only guides; detailed CLI usage stays on `/docs/cli/` and in the public guides.
- When `SITE_ORIGIN` cannot be reached at build time, `/llms.txt` still builds cleanly without a benchmark-count line.

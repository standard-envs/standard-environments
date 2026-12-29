---
type: adr
title: "ADR-0117: Search indexing for public app guides"
description: "Use the public guide list for discovery and keep private app responses out of search."
resource: "web/src/lib/robots-policy.ts"
tags: [adr, web, documentation, seo]
timestamp: "2026-12-29T00:00:00Z"
status: stable
sources:
  - "images/web/Dockerfile"
  - "images/web/register.mjs"
  - "scripts/build_hosted_image.py"
  - "services/api/src/ge_api/docs_public.json"
  - "web/src/lib/public-docs.ts"
  - "web/src/lib/robots-policy.ts"
  - "web/src/instrumentation.ts"
  - "web/src/app/robots.ts"
  - "web/src/app/sitemap.ts"
  - "web/src/app/llms.txt/route.ts"
  - "web/src/app/(app)/layout.tsx"
  - "web/src/app/docs/layout.tsx"
  - "web/src/lib/site.ts"
  - "web/next.config.ts"
related:
  - "okf/adrs/adr-0111-public-guides-from-checked-in-files.md"
  - "okf/architectures/docs-rendering.md"
  - "okf/runbooks/workos-auth-foundation.md"
links:
  - "https://linear.app/standard-environments/issue/STA-1806"
---

# ADR-0117: Search indexing for public app guides

## Context

The [public guides](adr-0111-public-guides-from-checked-in-files.md) share a host with
account pages, trials and API routes. Crawlers need to reach a URL to read its indexing
directives. A broad crawl ban would hide those directives.

## Decision

Use the deployment origin for both discovery files. Allow crawling from `/` in
`/robots.txt` and point to `/sitemap.xml`. List `/docs` and the valid guide slugs
in `docs_public.json`. Redirect `/llms.txt` permanently to the landing site's copy.

In both web builds, subscribe once to Node's `http.server.request.start` event.
Set `X-Robots-Tag: noindex, nofollow` on the outgoing response by default.
This covers sign-in, private pages, trial data, APIs, health checks and redirects.
The app layout also declares `noindex, nofollow` in page metadata.

Match the path before the query, preserving case and slashes. Leave the header off
the sitemap's paths, both discovery files, `/favicon.ico`, `/icon`, `/opengraph-image`,
`/_next/image` and files under `/_next/static/` without repeated slashes or backslashes.
If the guide list cannot be read, keep the directive on guide slug requests.

## Consequences

Next.js 16.5.3 discards configured response headers on its trailing slash redirects.
Next also starts listening before it calls the instrumentation hook. The web image
preloads `register.mjs` to register the same hook before the first connection.
The Node hook runs before routing and also covers uploads that skip the proxy.
It leaves authentication and response bodies to the existing handlers.
When upgrading Node or Next.js, check the headers on a standalone server, including
the first request, redirects and streamed responses.

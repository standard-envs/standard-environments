---
type: adr
title: "ADR-0112: One analytics choice for both sites"
description: "One cookie holds the visitor's optional analytics choice across both sites. Google Tag Manager loads after Allow on eligible landing pages and on public guides in a document no signed-in app page shares."
resource: "web/src/lib/analytics-consent.ts"
tags: [adr, web, privacy, analytics]
timestamp: "2026-12-28T00:00:00Z"
status: stable
sources:
  - "web/src/lib/analytics-consent.ts"
  - "web/src/lib/analytics-settings.ts"
  - "web/src/lib/tag-manager.ts"
  - "web/src/components/analytics-consent.tsx"
  - "landing/src/components/AnalyticsConsent.astro"
  - "landing/src/components/SiteFooter.astro"
  - "landing/src/layouts/Base.astro"
  - "landing/src/lib/site-analytics.ts"
  - "landing/src/lib/site-config.ts"
  - "landing/worker/drafts.ts"
  - ".github/workflows/deploy-landing.yml"
related:
  - "okf/architectures/security-threat-model.md"
  - "okf/runbooks/main-vm.md"
  - "okf/runbooks/workos-auth-foundation.md"
  - "okf/adrs/adr-0116-account-moments.md"
links:
  - "https://linear.app/standard-environments/issue/STA-1749"
  - "https://linear.app/standard-environments/issue/STA-1808"
  - "https://linear.app/standard-environments/issue/STA-1809"
  - "https://linear.app/standard-environments/issue/STA-1816"
---

# ADR-0112: One analytics choice for both sites

## Status

Accepted on 2026-12-28 for [STA-1808](https://linear.app/standard-environments/issue/STA-1808).
The principal's decisions are in [STA-1749](https://linear.app/standard-environments/issue/STA-1749).

## Context

The principal wants Google Analytics to show where visitors to `standardenvs.com` and to the app's
public guides at `dev.standardenvs.com` come from. The app's other pages name private benchmarks, runs and traces in their addresses.

The container was tried on 2026-12-28 in a browser that recorded and blocked every request to
Google's collection hosts. With Google's own snippet it tried to send the page's full query string and, as
the referrer, the address of the private benchmark the visitor came from.

## Decision

1. **One cookie holds the choice.** `se_consent` is `1.allow` or `1.deny` for 180 days, on
   `.standardenvs.com` there and on the page's own host anywhere else. Any other value counts as
   no choice, so raising the version asks everyone again (`web/src/lib/analytics-consent.ts`).
2. **A tracker asks `trackingAllowed()` before it loads.** It is true after Allow, and false for
   `navigator.webdriver` or `HeadlessChrome`, which is how our own agents browse.
3. **No thanks undoes Allow.** It removes Google's and PostHog's cookies and our own `se_source`
   ([ADR-0116](adr-0116-account-moments.md)), sets Google's off switch
   (`ga-disable-<property>`) and reloads a page that already loaded the container. A page that
   opens with No thanks stored removes any such cookie again. A tag's click listener on the page does not
   get the No thanks click, unless it listens in the capture phase, which runs before the choice is made.
4. **App keys are runtime settings.** `GE_WEB_GTM_ID` names the container. `GE_WEB_POSTHOG_KEY` enables
   [signed-in analytics](adr-0114-signed-in-analytics.md). With neither key set,
   no bar and no "Analytics choices" link show, and nothing loads
   (`web/src/lib/analytics-settings.ts`).
5. **The app loads Tag Manager on the public guides.** It loads on `/docs` and `/docs/<slug>`, and only in a
   document that opened there on a page marked `data-public-guide`. The address alone is not enough: when
   account verification is unavailable, the signed-in app answers there with its own shell. While it is
   loaded, a plain click on a same-site link is a full page load. Any other move to a signed-in page in
   that document switches Google off and reloads.
6. **Our code sends the page view.** One per document, with the origin and path as its address and
   the origin alone as its referrer. The five `utm_` tags go in Google's `campaign_*` fields, so the
   ad source survives a clean address. Google's click ID (`gclid`) does not.
7. **Landing uses the same cookie and loader.** The Astro build takes `PUBLIC_GTM_ID` from the
   GitHub `landing` environment. An empty setting builds without the card or its footer control.
   A configured build renders both on pages with a canonical URL, excluding drafts and the 404 page.
   HeadlessChrome and browsers with `navigator.webdriver` set to true skip the prompt and the tag.
   Deploy landing rebuilds the site when either shared browser helper changes.
   Changing or rotating `PUBLIC_GTM_ID` in the GitHub `landing` environment does not trigger
   `deploy-landing.yml`, so the repository owner must manually dispatch **Deploy landing** on `main`
   to publish the change.

## Consequences

- A visitor who reaches a guide from the app without a page load is not counted.
- Moving between guides after Allow is a full page load.
- The bar floats in the bottom right corner, and across the bottom of a phone. What is on screen
  stays where it is, and every control can be reached: on a phone the app ends where the bar
  begins, and a scrolling pane that ends under the bar gets room at its end. The room is worked out again
  when the bar or window changes size, something scrolls, or elements are added or removed. On a computer
  the card still lies over what is behind it until that is scrolled clear or someone chooses.
  On landing, the mobile page reserves the card's height below the footer while it is visible.
- Our agents can answer the app's bar. Tag Manager stays off for them on both sites.
- Whoever can publish the container can run script on a page that loads it. The app loads it
  on public guides ([threat model](../architectures/security-threat-model.md), TM-34).
  Canonical landing pages with public forms remain eligible so Google can measure visits to them.
- On `standardenvs.com`, landing pages that load Tag Manager share an origin with sessions
  authenticated by the `ge_drafts` cookie. The container publisher is trusted with draft-session
  access. Keep `PUBLIC_GTM_ID` unset until STA-1816 restricts publishing to the owner, who already
  administers drafts.
- The container's own settings still matter: it also collects scrolls and form events.
- Both container settings stay empty in production until those settings are cleaned up
  ([STA-1816](https://linear.app/standard-environments/issue/STA-1816)). The privacy page's "Site
  analytics" section ([STA-1809](https://linear.app/standard-environments/issue/STA-1809)) has to be live
  first too, since the bar's Details opens it.
- The app's container stays off until
  [STA-1805](https://linear.app/standard-environments/issue/STA-1805) serves the guides and marks them.

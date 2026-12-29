---
type: adr
title: "ADR-0114: PostHog in the signed-in app"
description: "The app uses the shared analytics choice and a short list of routes to decide where PostHog may run."
resource: "web/src/lib/app-analytics.ts"
tags: [adr, web, privacy, analytics]
timestamp: "2026-12-28T00:00:00Z"
status: stable
sources:
  - "web/src/lib/app-analytics.ts"
  - "web/src/components/app-analytics.tsx"
  - "web/src/components/account-scoped-shell.tsx"
  - "web/src/lib/analytics-settings.ts"
  - "web/src/lib/analytics-consent.ts"
  - "web/src/app/(app)/tasks/organization-work.tsx"
related:
  - "okf/adrs/adr-0112-analytics-consent-choice.md"
  - "okf/architectures/security-threat-model.md"
  - "okf/runbooks/workos-auth-foundation.md"
links:
  - "https://linear.app/standard-environments/issue/STA-1749"
  - "https://linear.app/standard-environments/issue/STA-1814"
---

# ADR-0114: PostHog in the signed-in app

## Status

Accepted on 2026-12-28 for [STA-1814](https://linear.app/standard-environments/issue/STA-1814)
under [STA-1749](https://linear.app/standard-environments/issue/STA-1749).

## Context

Page views and clicks show where people leave a flow. A recording can explain why,
but a page address, link or text field can give away a private benchmark or trace.
Evaluations mixes private benchmarks and workflows on one route.

## Decision

- Use the [shared choice](adr-0112-analytics-consent-choice.md). Load the bundled client
  and recorder after Allow on a verified account with `GE_WEB_POSTHOG_KEY` set.
  Skip WebDriver and HeadlessChrome.
- Limit recording and events to the benchmark and community catalogs, published
  benchmark pages, campaigns, harnesses and MCP. Use the same route check for
  both. Leave out Evaluations, Settings, custom benchmark details, analyses,
  harness versions, trials, traces and private sources.
- Identify the person by account ID and send their email and shared organization ID.
  Use `useSharedOrganization` for membership. A missing ID becomes null.
  Include each nonempty [first sign-in answer](adr-0115-new-user-onboarding-questions.md)
  from the saved profile in the person properties.
- Send page views on path changes and classify clicks by control type. Rebuild the
  event fields before sending. Replace dynamic segments with `:id` and drop queries,
  fragments and referrers. Apply the same address template to replay metadata.
- Mask inputs, text and element attributes. Block embedded media and elements with
  the dialog role.
  Disable console recording, request bodies and headers.
- Keep SDK state in memory. Recheck the choice and browser path when the import
  finishes and before dispatch. Stop the recorder when the account changes,
  consent ends or the visitor leaves the permitted routes.

## Consequences

- Recordings lose labels and typed values. A trip through Settings splits a recording.
- Failed sends are lost. The pinned SDK can retry them at shutdown after consent
  ends, so the client disables its retry queue. Check that behavior on upgrades with
  `web/src/lib/app-analytics.test.ts`.
- The hosted project filters reports after collection using the company email
  domain and the internal account flag.

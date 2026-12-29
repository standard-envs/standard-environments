---
type: adr
title: "ADR-0115: Ask two optional questions at first sign-in"
description: "A new account can answer or skip two questions while saving its name."
resource: "web/src/components/profile-gate.tsx"
tags: [adr, web, identity, privacy]
timestamp: "2026-12-28T00:00:00Z"
status: stable
sources:
  - "services/api/src/ge_api/services/identity.py"
  - "services/api/src/ge_api/services/profile.py"
  - "services/api/src/ge_api/services/account_profile.py"
  - "services/api/src/ge_api/profile_schemas.py"
  - "web/src/components/profile-gate.tsx"
  - "web/src/data/profile-hooks.ts"
  - "web/src/components/app-analytics.tsx"
  - "web/src/lib/app-analytics.ts"
  - "services/zero/src/queries.ts"
related:
  - "okf/runbooks/workos-auth-foundation.md"
  - "okf/architectures/zero-display-sync.md"
  - "okf/adrs/adr-0112-analytics-consent-choice.md"
links:
  - "https://linear.app/standard-environments/issue/STA-1817"
  - "https://linear.app/standard-environments/issue/STA-1749"
---

# ADR-0115: Ask two optional questions at first sign-in

## Status

Accepted on 2026-12-28 for [STA-1817](https://linear.app/standard-environments/issue/STA-1817).

## Context

We want to know what new users are building and how they found us.
An identity provider can supply both names before a user opens Settings.
Those users would miss questions tied to an incomplete name.

## Decision

Ask in the signed-in app above the requested page. Mark a newly created sign-in
account with `onboarding_pending = true`. Leave existing accounts, imports and
development fixtures unmarked. Keep the contribution rule in `profile_complete`.

Save both names and the optional answers together through `PUT /settings/profile`.
When the request includes an `onboarding` object, the API marks the questions
as answered even if both answers are blank. The update matches the caller's
account while its prompt is pending. It saves any profile links supplied in
that request and preserves omitted links. An explicit null clears a link.
A second submission reads the stored result. Ordinary Profile edits omit that
object and preserve the answers.

When a PostHog key is configured, the welcome form tells users before they save
that allowing analytics adds their answers to their PostHog profile.
On pages permitted by [ADR-0114](adr-0114-signed-in-analytics.md), after Allow,
send nonempty saved answers to PostHog as `building` and `heard_about` on the
person profile. A save can update the profile without a page view. The form
keeps drafts local. Google receives neither answer.

## Consequences

The account and its owner-only profile row change in the same transaction.
The pending flag lets the browser distinguish a skipped form from an unanswered
one even when the saved names and both empty answers look identical.
The shared member name lookup keeps its existing fields.

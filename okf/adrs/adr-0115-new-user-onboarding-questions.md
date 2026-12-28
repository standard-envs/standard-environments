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
account while its prompt is pending.
A second submission reads the stored result. Ordinary Profile edits omit that
object and preserve the answers.

## Consequences

The account and its owner-only profile row change in the same transaction.
The pending flag lets the browser distinguish a skipped form from an unanswered
one even when the saved names and both empty answers look identical.
The shared member name lookup keeps its existing fields.

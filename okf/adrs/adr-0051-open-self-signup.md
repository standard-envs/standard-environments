---
type: adr
title: "ADR-0051: Open Self Sign-Up"
description: "Open WorkOS Production sign-up with contributor defaults and own credentials."
resource: "web/src/lib/auth-config.ts"
tags: [adr, identity, workos, security]
timestamp: "2026-12-15"
status: stable
sources:
  - "web/src/lib/auth-config.ts"
  - "services/api/src/ge_api/services/identity.py"
  - "services/api/src/ge_api/services/owner_key_spend.py"
related:
  - "okf/adrs/adr-0010-invite-only-hosted-dev.md"
  - "okf/architectures/organizations.md"
  - "okf/runbooks/workos-auth-foundation.md"
links:
  - "https://linear.app/standard-environments/issue/STA-64"
  - "https://linear.app/standard-environments/issue/STA-835"
  - "https://linear.app/standard-environments/issue/STA-838"
---

# ADR-0051: Open Self Sign-Up

## Status

Accepted for [STA-64](https://linear.app/standard-environments/issue/STA-64).
This supersedes decision 1 of [ADR-0010](adr-0010-invite-only-hosted-dev.md).
It records the cutover decision, not evidence that Production has opened.

## Context

WorkOS Staging has admitted accounts by invitation. The app creates a contributor
and a Personal organization on first sign-in, while the platform owner controls
People invitations and roles. Open sign-up needs the same permissions for a person
who signs up without an invitation, and verified email before invitation matching.

## Decision

- Production at `app.standardenvs.com` offers Google, GitHub, and email codes;
  WorkOS must require email verification. Staging remains invite-only for local work.
- Anyone may sign up without a waitlist. A new account starts as a contributor,
  with a Personal organization, and uses its own credentials for runs and plugins.
  A People invitation sends a sign-up link; it gives no additional platform role.
- The WorkOS `allowSignUp` setting is the switch for stopping new sign-ups.
  WorkOS Radar starts in Log mode; review sign-ups and compute after one week,
  then move it to Enforce. Record the actual launch and change dates when known.
- Release for open sign-up follows [STA-830](https://linear.app/standard-environments/issue/STA-830)
  (organization invitations wait for acceptance) and
  [STA-838](https://linear.app/standard-environments/issue/STA-838)
  (stored emails are verified). Configure WorkOS Production and Staging JWT
  templates for the verified-email contract before opening Production.

## Alternatives considered

Continue invitation-only access: rejected for the Production launch. A waitlist
was also rejected. WorkOS Staging retains invitations for local development.

## Consequences

Since STA-1061 slice 1.13 the sign-in pages are in the build that signs people in, not in
this repository, which keeps the `GE_WEB_OPEN_SIGN_UP` switch and the sign-in links in
`web/src/lib/auth-config.ts`.

The app reads `GE_WEB_OPEN_SIGN_UP` (defaulting to `false` until cutover). When
`GE_WEB_OPEN_SIGN_UP=true`, `/auth/sign-in` shows a Create account link,
`/auth/start?screen=sign-up` asks AuthKit for its sign-up screen, and People says
anyone can sign up; otherwise sign-in and People stay invite-only and
`/auth/start?screen=sign-up` falls back to sign-in. WorkOS `allowSignUp` remains
the enforcement switch for account creation. Reauthentication always uses fresh
sign-in. People invitations and organization invitations remain separate: an
organization invitation does not grant membership until accepted. The public
landing site's copy changes in the later cutover PR, because merging `landing/`
deploys it immediately. Real Production sign-up, provider methods, verified-email
handling, access restrictions and Radar state need cutover evidence. Neither
prerequisite above covers TM-27, the GCP Batch cross-job secret read (STA-325,
`okf/architectures/security-threat-model.md`).

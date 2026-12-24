---
type: adr
title: "ADR-0051: Open Self Sign-Up"
description: "Sign-up may be open: a new account starts as a contributor with its own Personal organization and credentials, behind a switch that is off by default."
resource: "web/src/lib/auth-config.ts"
tags: [adr, identity, workos, security]
timestamp: "2026-12-24T00:00:00Z"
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
On 2026-12-24 (STA-1062) how sign-up is opened, limited and watched, and the options not
taken moved out of this repository, to the build that signs people in and owns that code.
This note keeps the part that code here follows.

## Decision

1. **A new account starts with the least.** A first sign-in creates a contributor with no
   capabilities and a Personal organization (`services/identity.py`). It joins no other
   organization, whatever invitations wait for its email
   ([STA-830](https://linear.app/standard-environments/issue/STA-830)).
2. **It spends its own credentials.** Runs and plugins use what the account saved.
   `services/owner_key_spend.py` keeps the owner's keys for the owner.
3. **Its stored email is a verified one**
   ([STA-838](https://linear.app/standard-environments/issue/STA-838),
   [profiles](../runbooks/workos-auth-foundation.md#profiles-and-names-2026-10-07)).
4. **One switch, off by default.** The web reads `GE_WEB_OPEN_SIGN_UP`, and only `true`
   turns it on (`openSignUpEnabled`, `web/src/lib/auth-config.ts`). It changes what pages
   say and offer. Who may create an account is decided where people sign in.

## Consequences

Since STA-1061 slice 1.13 this repository has no sign-in or sign-up page. Settings passes the
switch to the section on screen, and no section here uses it. The sign-up link (`signUpHref`)
stays in `web/src/lib/auth-config.ts` for a build that signs people in.

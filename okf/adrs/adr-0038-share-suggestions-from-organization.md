---
type: adr
title: "ADR-0038: Share suggestions come from the caller's organization"
description: "The benchmark Share dialog suggests only members of the caller's shared organization; anyone else is shared with by exact email."
resource: "services/api/src/ge_api/services/benchmark_sharing.py"
tags: [adr, sharing, privacy, organizations]
timestamp: "2026-12-12"
status: stable
sources:
  - "services/api/src/ge_api/services/benchmark_sharing.py"
  - "services/api/src/ge_api/services/share_accounts.py"
  - "services/api/src/ge_api/services/organization_access.py"
  - "services/api/src/ge_api/routers/custom_benchmarks.py"
  - "web/src/components/benchmark-sharing.tsx"
related:
  - "okf/datasets/custom-benchmarks.md"
  - "okf/architectures/organizations.md"
  - "okf/architectures/security-threat-model.md"
links:
  - "https://linear.app/standard-environments/issue/STA-847"
  - "https://linear.app/standard-environments/issue/STA-1244"
---

# ADR-0038: Share suggestions come from the caller's organization

## Status

Accepted for [STA-847](https://linear.app/standard-environments/issue/STA-847),
before sign-up opens (STA-835, STA-836). It replaces the 2026-10-18 decision,
recorded only in a code note and `okf/datasets/custom-benchmarks.md`, to list
every grantable account to anyone who manages a benchmark's recipients.

## Context

`GET /custom-benchmarks/{id}/share-candidates` fed the Share dialog's email
suggestions. It returned every account that can sign in with a unique email,
its name and email, to the benchmark's owner or an operator. Any contributor
can make an empty benchmark (`create_benchmark`), so every contributor could
read every account's email, and open sign-up would widen who that is. On
2026-12-12 it offered 8 production accounts; production had no shared
organization.

## Decision

1. The suggestions are the accounts a grant by email would accept that are
   members of a shared organization the caller is in (`own_organizations`).
   The caller is whoever opens Share: an operator sharing another account's
   benchmark sees its own organization's members. A personal organization has
   no other member, and the internal one opens nothing to its members, so
   neither adds anyone.
2. Anyone else is shared with by typing their exact email, as before. The
   dialog never required a suggestion.
3. The grant keeps its answers. An email no single active account holds gets
   the 422 "Use the exact email of one active GE account", and a matching one
   is granted. A share manager can therefore test one typed email at a time,
   and each email that matches creates a real grant its recipient sees.
4. A workflow is shared by exact email too, through the same lookup and with the same
   422 ([STA-1244](https://linear.app/standard-environments/issue/STA-1244),
   2026-12-23). Only its owner can share it or read who it is shared with; an operator
   cannot. No route suggests accounts. An admin's or dev's account is refused with 409,
   because operators read no other user's traces (STA-1136). A typed email can therefore
   tell an owner that an account is an operator's, which benchmark sharing does not.

## Options not taken

- Suggest the benchmark owner's organization instead of the caller's. An
  operator would then read the members of an organization it is not in.
- Answer every typed email the same and keep pending grants by email until an
  account claims them, as STA-830 does for organization invitations. That needs
  its own table and claim path, and it is not needed to stop the directory.

## Consequences

- Production suggests nobody until a shared organization exists; sharing by
  typed email works as before.
- `POST /orgs/{org}/members` (task organizations) still names whether one typed
  email has signed in. It is outside this decision and lists no one.

---
id: 020
title: Scrub credentials at ingest — stored artifacts currently carry raw tokens
spec: "§8.4j, D14, R32"
depends_on: [101]
estimate: M
---

## Context
Confirmed, not suspected: the served `/trials/<id>.json` carries a raw credential. A task that
`curl`s an API with an inline key puts it into `tool_calls.arguments`, `extract-trials.mjs`
writes the trajectory verbatim, and it is stored that way.

The UI masks it at render time and now says so honestly — the badge reads **"credential in
artifact"**, not "credential redacted", with a tooltip stating the masking is view-only and the
stored artifact is unchanged. That is the correct behaviour for a viewer and the wrong place to
fix the problem.

A scrubber already exists at `packages/ge-core/src/ge_core/scrubber.py`. The independent review
found it is **dead code**: `live_secrets`, `scrub`, and `Scrubber` have no production caller,
`ingest_job_result`/`ingest_trial_result` never scrub, `live_secrets` is missing from `__all__`,
and `refusal_reason` has no caller either.

## Scope
In:
- Call the scrubber on the ingest path, before an artifact is stored or a trial row is written.
- Fix the ordering defect the review found (`scrubber.py:188`): shape masking runs before
  exact-value masking and mutates the text, so a registered composite secret (a codex
  `auth.json`) no longer matches — the JWTs get masked and the opaque refresh token,
  `account_id`, and vendor fields survive verbatim. `test_oauth_jwts_inside_an_auth_blob_are_masked`
  asserts only the JWTs, which is why it is green.
- Prefer **shape-based** redaction over substring replacement of a known value. The UI learned
  this the hard way: substring replacement corrupts every artifact when a secret is `"1"`.
- Decide and document what happens to artifacts already stored unscrubbed.

Not in:
- The viewer's render-time masking, which stays as defence in depth.

## Acceptance
An ingest of a trajectory containing a known token stores an artifact that does not contain it,
verified by reading the stored bytes rather than the API response. The composite-blob case is
covered: register a codex `auth.json` as one secret and assert the refresh token and
`account_id` are masked, not just the JWTs.

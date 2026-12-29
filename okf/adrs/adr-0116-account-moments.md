---
type: adr
title: "ADR-0116: Four account moments sent by the server"
description: "The server tells PostHog and Google Analytics when an account signs up, connects the CLI, finishes a first run and first pays. Each is sent at most once, and only for someone who chose Allow before signing up."
resource: "services/api/src/ge_api/services/account_moments.py"
tags: [adr, api, worker, web, privacy, analytics]
timestamp: "2026-12-29T00:00:00Z"
status: stable
sources:
  - "services/api/src/ge_api/services/account_moments.py"
  - "services/api/src/ge_api/routers/identity.py"
  - "services/api/src/ge_api/db/session.py"
  - "services/api/src/ge_api/db/tables/identity.py"
  - "services/api/migrations/versions/20261229_account_moments.py"
  - "services/worker/src/ge_worker/service.py"
  - "packages/ge-core/src/ge_core/config.py"
  - "web/src/lib/account-source.ts"
  - "web/src/lib/analytics-consent.ts"
related:
  - "okf/adrs/adr-0112-analytics-consent-choice.md"
  - "okf/adrs/adr-0114-signed-in-analytics.md"
  - "okf/architectures/security-threat-model.md"
  - "okf/runbooks/workos-auth-foundation.md"
links:
  - "https://linear.app/standard-environments/issue/STA-1749"
  - "https://linear.app/standard-environments/issue/STA-1815"
---

# ADR-0116: Four account moments sent by the server

## Status

Accepted on 2026-12-29 for [STA-1815](https://linear.app/standard-environments/issue/STA-1815)
under [STA-1749](https://linear.app/standard-environments/issue/STA-1749).

## Context

The principal wants to know which ads and links bring people who go on to use and pay for the app.
Three of the four moments happen where no page of ours is open: in the CLI, in a worker and in a
payment webhook. Tag Manager stays off signed-in pages ([ADR-0112](adr-0112-analytics-consent-choice.md)).

## Decision

1. **The browser remembers the source after Allow.** Cookie `se_source` holds the five `utm_` tags,
   Google's click ID (`gclid`) and the referring site's origin. It has the choice cookie's domain and 180 days.
   A tagged link replaces an older source. A referring site alone fills an empty one, so the trip
   through the sign-in provider does not count as a source. No thanks removes the cookie, and our own
   agents never get one (`web/src/lib/analytics-consent.ts`).
2. **The web server passes the choice on.** A build that signs people in adds the `X-GE-Analytics` header from
   `web/src/lib/account-source.ts` to its `/identity/current` call: No thanks, or Allow with Google's visitor
   ID and the source. This repository signs nobody in, so nothing here sends the header.
3. **The account row is the record.** `users` has one time per moment, the time of the saved Allow, the
   visitor ID and the source, all nullable. There is no event table.
4. **One `UPDATE` claims a moment.** It matches only while that moment's time is empty, and the caller that gets the
   row back sends. Two processes at once give one send.
5. **Only an Allow given before sign-up counts.** The first web call for an account stamps `signed_up_at` and
   saves what the header holds. A later Allow saves nothing. A later No thanks clears the saved Allow,
   visitor ID and source, and the other three moments need the saved Allow and an active account.

   | Moment | Asked for by |
   | --- | --- |
   | `signed_up` | the first `/identity/current` call without an API key, which the web server makes as a page opens |
   | `cli_connected` | an `/identity/current` call with an API key, which the CLI makes as it signs in |
   | `first_run_finished` | the worker, once the transaction that acknowledges a submitted `harbor_run` job as succeeded commits |
   | `paid` | the build that takes payments, through `note_moment_on_commit` |

6. **Sending never holds up the caller.** The claim and the send run beside the request or job, in their own
   transaction. A failure is logged and not retried, because a retry could count an account twice.
7. **Google gets the event name, its visitor ID and the source,** without the click ID, which ADR-0112 keeps back. PostHog
   gets the event name, the account ID that ADR-0114 already identifies people by, and the source with the click ID.
   Neither gets an email, a benchmark or run name, or a page address.
8. **Keys are runtime settings** of the API and the worker: `GE_ANALYTICS__POSTHOG_KEY`, `GE_ANALYTICS__GOOGLE_MEASUREMENT_ID`
   and `GE_ANALYTICS__GOOGLE_API_SECRET`. Google needs both of its two. With none set nothing is sent.
   `signed_up_at` is stamped either way, so setting the keys later does not announce accounts that already exist.
9. **The PostHog funnel starts at `signed_up`,** split by source. Ad visits stay in Google Analytics
   (the principal, 2026-12-29). The funnel is made in PostHog after release; nothing here creates it.

## Consequences

- The migration stamps every existing account as signed up, so those accounts send none of the four.
- No thanks reaches the server at the next full page load in the signed-in app. Someone who refuses on
  the public site and does not open the app again can still cause a CLI, run or payment event.
- A process that dies between the commit and the claim loses that ask, and the account's next page, CLI sign-in,
  successful run or payment asks again.
- Imported runs and outcome repairs set a succeeded status without the worker's acknowledgement, so they do not count.
- The visitor ID comes from Google's own cookie, so there is none until Tag Manager is on
  ([STA-1816](https://linear.app/standard-environments/issue/STA-1816)). PostHog still gets the events; Google does not.
- Google's collection address answers 204 to a malformed event too, so the log shows refused requests and not lost events.
- Google's API secret travels in the address, which `httpx` logs. A filter in `account_moments.py` drops those lines.
- Each `/identity/current` call starts one `UPDATE` on the caller's own account. An API-key call does so only
  while PostHog's key or both of Google's are set.

---
type: adr
title: "ADR-0057: The verified document starts the first replica token mint"
description: "A static inline script in the verified (app) layout posts the first /sync/token request while the document parses and hands its answer once to ZeroReadProvider, which checks the scope the API now returns; another account announced before mount blocks the page with the reload notice instead of minting again."
resource: "web/src/lib/early-mint.ts"
tags: [adr, zero, web, authentication, performance]
status: stable
timestamp: "2026-12-16"
sources:
  - "web/src/lib/early-mint.ts"
  - "web/src/lib/zero-reads.tsx"
  - "web/src/lib/benchmark-session.tsx"
  - "web/src/app/(app)/layout.tsx"
  - "services/api/src/ge_api/routers/sync_reads.py"
related:
  - "okf/architectures/zero-display-sync.md"
  - "okf/adrs/adr-0027-harness-catalog-through-zero.md"
links:
  - "https://linear.app/standard-environments/issue/STA-463"
---

# ADR-0057: The verified document starts the first replica token mint

## Context

`ZeroReadProvider` asked for its first sync token only after hydration reached its effect, so a page's
first Zero socket waited on the whole client bundle and then on one more round trip (STA-463). The
token request needs only the session cookie, which the server has already checked when it renders the
verified `(app)` layout.

## Decision

- **Start.** When `authenticatedIdentity` succeeds and `NEXT_PUBLIC_GE_ZERO_URL` is set, the layout
  renders `EARLY_MINT_SCRIPT` as the first child of `ViewerQueryClient`. It is a static classic script
  with no `src`, so no CSP or nonce change is needed and no token, id or email is in the HTML. Its only
  per-viewer input is the React-escaped `data-scope` attribute, the viewer triple
  `[userId, role, canReview]` (`viewerScope`). The development header branch renders no script.
- **One request, one consumer.** The script reserves `document.__geEarlyMint` before it posts the
  existing same-origin `/api/ge/sync/token`. The provider takes it once, one microtask after its effect
  starts. A take that finds no script leaves the slot spent, so no later script posts. The answer lives
  only in the script's closure until that take.
- **Scope.** `/sync/token` also answers `user_id`, `role` and `can_review` (the stored capability, not
  admin's implicit one). The provider refuses a token whose triple names another viewer, early or
  ordinary, and refuses a partial triple. Development identity skips the comparison, because the
  bridge sends only `X-Dev-User` and the API's fixture need not match the page's switched role or
  review toggle. An early answer with no triple (an older API), or one whose
  request started 240 s or more before the provider reads it, gets one ordinary mint. A hosted page
  holds an ordinary answer with no triple to its token's `sub`, read but not verified (`tokenSubject`):
  a `sub` naming another user id blocks as a triple would, and a token with no readable `sub` is
  refused as `mint-failed` without blocking.
- **Another account first.** The script listens on `ge-benchmark-cache-v1` from before it posts. A
  different scope, sign-out's empty one included, aborts the mint and leaves a `changed` mark naming the
  viewer the document was rendered for. `BenchmarkSession` adopts the script's channel and, on a mark
  for its own viewer, blocks with "Your account changed in another tab." and Reload, as it does for the
  same message after mount. No fallback mint runs for the old document.
- **Time.** The script and provider apply Zero's 10 s connect deadline for headers and JSON. An unclaimed
  answer is erased 240 s after its request started. The provider renews a token 240 s after its request
  started, by the page's monotonic clock. These are one-shot timers, not polling.
- **Lifecycle.** The script starts nothing in a prerendering document, and the provider mints at
  `prerenderingchange`. `pagehide` cancels an unclaimed mint and drops a claimed one still in flight;
  a persisted `pageshow` mints again. `clearBenchmarkSession` cancels the mint at any stage. The
  generation watch is unchanged.

## Alternatives considered

- **`next/script` `beforeInteractive`.** It belongs in the root layout, which renders before the
  account is verified. A nested segment cannot rely on its queue running in time.
- **Recover a different-scope message with a fallback mint.** Rejected on 2026-12-16: the page that
  heard another account would keep minting for its old shell. It blocks with the reload notice, as a
  mounted tab does.
- **Renew at the earlier of `expires_at` less 60 s and 240 s after the request.** This was the research
  verdict's rule. Review dropped it on 2026-12-16: it compares the server's `expires_at` with the page's
  `Date.now()`, so a page clock about four minutes ahead of the server's would fail every mint.
- **Mint during server render and put the token in the RSC payload.** Ruled out by the STA-463
  spec: no token in HTML, RSC, storage, the channel or logs.

## Measurement

The experiment ran on 2026-12-16 on a local production build with AuthKit stubbed and the Zero port
refused, so content arrived through the REST fallback. It recorded 3 cold and 3 warm loads of
`/harnesses` per arm in Chromium 160 at 40 ms latency and 1.5 MB/s down. Compared with control, the
mint request started a median 411.9 ms earlier cold and 75.9 ms earlier warm. The first Zero socket
came 82.8 ms and 72.0 ms earlier and content 79 ms and 72 ms earlier, and the shell was no later. Cold,
the `@rocicorp/zero` import that starts at provider setup (STA-463-IMPORT) now bounds the socket.

Not measured: AuthKit's cost in the bridge, an edge CSP, a real Next prefetch, bfcache, prerender and
a connected Zero socket.

## Consequences

- The first token request overlaps the bundle download instead of following hydration when the Zero
  URL is set; nothing changes without it.
- A second source of the first token, which carries its own expiry rule and cancellation paths.
- The `/sync/token` response gains three fields that an older web ignores.

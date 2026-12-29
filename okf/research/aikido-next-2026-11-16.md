---
type: research
title: "Next.js 16.4.5 security release, 2026-11-16"
description: "The seven advisories fixed in Next.js 16.4.5, which ones reach our two Next apps, and the release-age exception that lands the fix a day early."
tags: [security, dependencies, nextjs]
status: draft
sources:
  - id: nextjs-16-4-5-release
    resource: "https://github.com/vercel/next.js/releases/tag/v16.4.5"
  - id: nextjs-security-release
    resource: "https://nextjs.org/blog/november-2026-security-release"
  - id: github-advisory-mfr8
    resource: "https://github.com/advisories/GHSA-mfr8-8qww-v76h"
  - id: npm-metadata
    resource: "https://registry.npmjs.org/next"
  - id: web-lock
    resource: "web/pnpm-lock.yaml"
  - id: ramp-up-lock
    resource: "https://github.com/standard-envs/standard-environments/blob/21ddd3dce58bdcac4c8a9cff6aa734ce62253094/ramp-up/pnpm-lock.yaml"
  - id: web-workspace
    resource: "web/pnpm-workspace.yaml"
  - id: ramp-up-workspace
    resource: "https://github.com/standard-envs/standard-environments/blob/21ddd3dce58bdcac4c8a9cff6aa734ce62253094/ramp-up/pnpm-workspace.yaml"
  - id: security-floors
    resource: "cli/tests/test_aikido_dependency_floors.py"
generated:
  by: "claude-code/aikido-next-16.4.5"
  at: "2026-11-16T22:50:00Z"
---

# Next.js 16.4.5 security release, 2026-11-16

Next.js 16.4.5 (published 2026-11-03) fixes seven moderate advisories.
Every advisory covers 16.4.4 and earlier, so `web` (16.4.4) and `ramp-up` (16.4.1) were both inside the affected range.
There is no Aikido issue behind this change; the facts come from the release notes and from each advisory's GitHub record.
`GHSA-mfr8-8qww-v76h` entered GitHub's global advisory database today, 2026-11-16, and the other six on 2026-11-03.

## Advisories and exposure

Exposure is read from the code in `web/` and `ramp-up/`, not from the advisory text alone.

| Advisory | Affected | What it is | Reaches us? |
| --- | --- | --- | --- |
| GHSA-mfr8-8qww-v76h (CVE-2026-119790) | 16.3.0 to 16.4.4 | `'use cache'` read through `unstable_cache()` leaks across root params | No: neither app uses `'use cache'`, `unstable_cache` or `cacheComponents`. |
| GHSA-vc7v-qv4w-wrv8 (CVE-2026-119351) | 16.2.0 to 16.4.4 | Nested `'use cache'` keyed without a root param | No: same reason. |
| GHSA-vvgp-ww4w-46vf (CVE-2026-119350) | 16.4.0 to 16.4.4 | Request-supplied placeholder poisons the shared fallback shell | No: it needs `cacheComponents: true`, which neither config sets. |
| GHSA-rhh4-g77r-r9qj (CVE-2026-119349) | 16.0.0 to 16.4.4 | `'use cache'` with binary arguments shares cache keys | No: no `'use cache'`. |
| GHSA-f3mh-rxg3-f5g2 (CVE-2026-119346) | 16.0.0 to 16.4.4 | Edge-runtime routes expose `HttpOnly` cookies through an internal header | No: no route sets `runtime = "edge"`, and `src/proxy.ts` runs on Node. |
| GHSA-7qx7-33qx-rqx2 (CVE-2026-119347) | 16.0.0 to 16.4.4 | `/_next/image` processes an attacker-supplied SVG even with `dangerouslyAllowSVG: false` | Yes, in part: the endpoint exists on every self-hosted Next app and `web/src/proxy.ts` leaves `_next/image` unauthenticated. Our own `<Image>` uses are `unoptimized`, which does not remove the endpoint. |
| GHSA-pc58-hwjq-p385 (CVE-2026-119348) | 16.0.0 to 16.4.4 | A route handler that returns a fetched upstream response unchanged can declare framing that does not match its body; behind an HTTP/1.1 reverse proxy that queues pipelined responses, one client can receive another's response | Mostly no: `web/src/lib/api-transport.ts`, which serves `api/ge`, passes only the upstream body through. It builds new headers from an allowlist with no `content-length` or `transfer-encoding`, and handles redirects itself. `api/zero/authorize` also sets its own headers. The attack would also need a crafted upstream response, and the upstream is our own API. |

So one of the seven, the image endpoint, describes a surface the apps clearly have; the response-framing advisory matches only in shape.
The image advisory adds exposure to denial of service and SVG decoder flaws; the response-framing one, if it applied, would disclose other clients' responses.
Neither was shown to be exploitable here, and nothing was probed against a running server.

## Versions

| Path | Package | Before | After |
| --- | --- | --- | --- |
| `web` | `next`, `eslint-config-next` | 16.4.4 | 16.4.5 |
| `ramp-up` | `next` | 16.4.1 | 16.4.5 |

Both lockfiles move the matching `@next/env`, `@next/eslint-plugin-next` (web only) and eight `@next/swc-*` builds to 16.4.5.
No other package changed in either lock.
`next` 16.4.5 keeps `sharp` `^0.35.5` as its optional dependency, so the `sharp` floor rows are unaffected.
`ramp-up` jumps four patch releases at once because it was last bumped for the 2026-10-20 findings.

## Release-age exception

Dependencies rule 2 asks for 14 days.
The npm registry dates `next` 16.4.5 to 2026-11-03 18:01Z, and the other eleven packages the locks add to between 17:49Z and 17:56Z.
On 2026-11-16 each is 13.2 days old, so all twelve are about a day short; the 14-day mark is 2026-11-17 at roughly 18:01Z.
The principal asked for the bump on 2026-11-16 after being told it was a day under the floor, and confirmed the same day that this is their approval of the exception, although no Aikido issue sits behind it.

`web/pnpm-workspace.yaml` gains a `minimumReleaseAgeExclude` list of exactly those twelve versions, and `ramp-up/pnpm-workspace.yaml` replaces its 16.4.1 entries with the same twelve.
`minimumReleaseAge` stays `20160`.
The exceptions can be deleted once 2026-11-17 18:01Z has passed, because pnpm then accepts every one of them on age alone.
`web/pnpm-workspace.yaml` dropped its list on 2026-11-30, when `web` moved to `next` 16.4.6 and no longer resolves any of the twelve; `ramp-up/pnpm-workspace.yaml` keeps its list while `ramp-up` stays on 16.4.5.

## Floor test

`next` rows in `test_node_security_floor` rise from 16.4.1 to 16.4.5 for both `web/pnpm-lock.yaml` and `ramp-up/pnpm-lock.yaml`.
Run against the old lockfiles, the two raised rows fail (`['16.4.1']` is below the 16.4.5 floor); after regeneration all 63 tests in the file pass.

## Runtime and deployment boundary

`.nvmrc` and the Dockerfiles need no change.
The source change affects future installs and builds only.
It does not change a running web container or an existing `ramp-up` deployment, and an image rebuild, a deploy and an Aikido rescan each need their own evidence.

## Local verification

Both roots were regenerated with `pnpm install --ignore-scripts` and then installed again with `--frozen-lockfile --ignore-scripts`; both ran clean and read back `next` 16.4.5.

| Check | Result |
| --- | --- |
| `web` type-check | clean |
| `web` ESLint | 0 errors, 2 warnings that existed before this change |
| `web` Vitest | 362 files and 6,356 tests passed |
| `web` `next build` | completed |
| `ramp-up` `next build` | completed, 14 static pages |
| Floor test file | 63 passed |

Not run: a browser walk of either app, an image build, a deployment, a probe of the image endpoint or the `api/ge` route, and an Aikido rescan.

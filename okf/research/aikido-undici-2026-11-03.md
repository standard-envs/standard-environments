---
type: research
title: "Aikido Undici finding 52083655, 2026-11-03"
description: "Affected transitive Undici copies, fixed versions, and the boundary between source remediation and deployment."
tags: [security, dependencies, aikido]
status: draft
sources:
  - id: aikido-issue
    resource: "https://app.aikido.dev/issues/52083655/detail"
  - id: undici-release
    resource: "https://github.com/nodejs/undici/releases/tag/v7.30.1"
  - id: cache-advisory
    resource: "https://github.com/nodejs/undici/security/advisories/GHSA-4w7w-5xrc-9h26"
  - id: tls-advisory
    resource: "https://github.com/nodejs/undici/security/advisories/GHSA-2m5v-pch6-74hx"
  - id: node-release
    resource: "https://nodejs.org/en/blog/release/v24.22.1"
  - id: npm-metadata
    resource: "https://registry.npmjs.org/undici"
  - id: web-lock
    resource: "web/pnpm-lock.yaml"
  - id: zero-lock
    resource: "services/zero/package-lock.json"
  - id: landing-lock
    resource: "landing/pnpm-lock.yaml"
  - id: security-floors
    resource: "cli/tests/test_aikido_dependency_floors.py"
generated:
  by: "codex/aikido-52083655"
  at: "2026-11-03T15:00:00Z"
---

# Aikido Undici finding 52083655, 2026-11-03

The vulnerable package versions are present in the repository.
Aikido groups 17 Undici advisories under issue 52083655 and recommends 7.30.1.
The maintainer fixes the affected 7.x line in 7.30.1 and the 8.x line in 8.12.2.

| Dependency path | Before | After |
| --- | --- | --- |
| Web: `@rocicorp/zero` → `@dotenvx/dotenvx` → `undici` | 7.30.0 | 7.30.1 |
| Zero service: `@rocicorp/zero` → `@dotenvx/dotenvx` → `undici` | 7.30.0 | 7.30.1 |
| Landing: `wrangler` → `miniflare` → `undici` | 7.29.1 | 7.30.1 |
| Landing: `astro` → `unifont` → `undici` | 8.11.2 | 8.12.3 |
| Web test tooling: `jsdom` → `undici` | 8.12.3 | 8.12.3 |

Exact overrides preserve the existing major versions.
All three lockfiles are regenerated through their package managers.
The security regression checks every locked copy against its major's fixed version, so an affected 8.x copy cannot pass a 7.x minimum.

## Advisory scope

The maintainer's 7.30.1 release documents these fixes:

| Advisory | Impact |
| --- | --- |
| CVE-2026-109829 / GHSA-4w7w-5xrc-9h26 | Shared-cache poisoning or cross-user disclosure with redirect and cache interceptors |
| CVE-2026-109383 / GHSA-2m5v-pch6-74hx | Custom TLS verification callback dropped by `Agent` |
| CVE-2026-87018 / GHSA-qrxm-fqhp-jwvm | Process crash after TLS 1.2 certificate-changing renegotiation |
| CVE-2026-109869 / GHSA-xjj6-f33q-929c | Process crash from excessive content codings and an early connection close |
| CVE-2026-87029 / GHSA-55wc-3pg8-jfw6 | Uncaught exception from a decompression handler |
| CVE-2026-109841 / GHSA-f72v-6w45-q472 | Integrity verification bypass with non-lowercase algorithm tokens |
| CVE-2026-109924 / GHSA-4qv8-2p9j-2685 | Unbounded EventSource parser state |
| CVE-2026-109932 / GHSA-9fm3-97px-rjf6 | Unbounded WebSocket PONG buffering |

The release also replaces recursive Set-Cookie attribute parsing, which Aikido lists as AIKIDO-2026-54683.
No first-party Undici imports or custom Undici dispatcher, interceptor or cookie-parser configuration were found in the tracked application source search.
That search does not establish which advisory paths a transitive dependency can reach.
The finding confirms vulnerable installed packages and does not establish an active compromise.

## Cooldown and runtime

The npm registry dates 7.30.1 to 2026-10-15 and 8.12.3 to 2026-10-19.
Both satisfy the 14-day cooldown on 2026-11-03, so no release-age exception is needed.
The repository pins Node 24.22.1 in `.nvmrc`; its release already includes Undici 7.30.1 for built-in `fetch` and WebSocket.
The web and Zero Dockerfiles install that Node release and install their npm dependencies from these lockfiles.
No runtime or Dockerfile pin changes are needed for this finding.

## Deployment boundary

The source change updates future installs and builds.
It does not change an already running web or Zero container or an existing landing deployment.
Image rebuilds, deployment and an Aikido rescan require separate evidence.

## Local verification

The regression fails on all four vulnerable copies in the original lockfiles; web's existing 8.12.3 passes.
After the update, all 54 tests in `cli/tests/test_aikido_dependency_floors.py` pass.
Frozen installs with lifecycle scripts disabled succeed for all three package roots under Node 24.22.1.
The installed versions are web 7.30.1 and 8.12.3, Zero 7.30.1, and landing 7.30.1 and 8.12.3.
Dependency policy, strict OKF validation and OKF impact checks pass.

A local parser probe independently reproduces AIKIDO-2026-54683 on the official npm artifacts, each checked against its registry SHA512.
On Node 24.22.1, parsing `a=b` followed by 20,000 empty cookie attributes raises `RangeError: Maximum call stack size exceeded` on Undici 7.30.0.
The same input on 7.30.1 returns the cookie `a=b`.
The probe and results are retained under `/Users/djb/.cache/ge-security-evidence/52083655/`.
This demonstrates the library flaw and its fix; it does not demonstrate a reachable application attack.
Application suites, production builds, image rebuilds, deployment and an Aikido rescan were not run for this local dependency change.

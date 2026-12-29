---
type: research
title: "Dependabot alerts, 2026-12-22"
description: "All 262 open Dependabot alerts: 250 fixed by lock moves, exact overrides and gateway image rebuilds, 12 left open on orjson, pillow and diskcache because no release that fixes them can be taken yet."
tags: [security, dependencies, dependabot]
status: draft
sources:
  - id: dependabot-alerts
    resource: "https://github.com/standard-envs/standard-environments/security/dependabot"
  - id: osv
    resource: "https://api.osv.dev/v1/query"
  - id: security-floors
    resource: "cli/tests/test_aikido_dependency_floors.py"
  - id: python-lock
    resource: "uv.lock"
  - id: litellm-lock
    resource: "infra/litellm/uv.lock"
  - id: web-lock
    resource: "web/pnpm-lock.yaml"
  - id: landing-lock
    resource: "landing/pnpm-lock.yaml"
  - id: motion-lock
    resource: "https://github.com/standard-envs/standard-environments/blob/21ddd3dce58bdcac4c8a9cff6aa734ce62253094/motion/pnpm-lock.yaml"
  - id: ramp-up-lock
    resource: "https://github.com/standard-envs/standard-environments/blob/21ddd3dce58bdcac4c8a9cff6aa734ce62253094/ramp-up/pnpm-lock.yaml"
  - id: parser-lock
    resource: "https://github.com/standard-envs/standard-environments/blob/21ddd3dce58bdcac4c8a9cff6aa734ce62253094/scripts/polling_guard/parser/pnpm-lock.yaml"
  - id: zero-lock
    resource: "services/zero/package-lock.json"
  - id: verifier-image
    resource: "images/verifier/Dockerfile"
  - id: litellm-overlay
    resource: "scripts/build_litellm_proxy_image.py"
generated:
  by: "claude/dependabot-2026-12-22"
  at: "2026-12-22T20:00:00Z"
---

# Dependabot alerts, 2026-12-22

GitHub listed 262 open alerts on 2026-12-22, across eight lockfiles; nine of them appeared during the work.
This change fixes 250 of them; 12 stay open on three packages (see [Left open](#left-open)).

## Python

| Package | Lock | Before | After |
| --- | --- | --- | --- |
| aiohttp | `infra/litellm/uv.lock` | 3.14.3 | 3.14.5 |
| aiohttp | `uv.lock` | 3.14.3 | 3.14.5 |
| bracex | `uv.lock` | 3.2 | 3.2.4 |
| dnspython | `infra/litellm/uv.lock` | 2.8.0 | 2.9.2 |
| dnspython | `uv.lock` | 2.8.0 | 2.9.2 |
| filelock | `infra/litellm/uv.lock` | 3.32.4 | 4.3.3 |
| filelock | `uv.lock` | 3.32.3 | 4.3.3 |
| mako | `uv.lock` | 1.4.1 | 1.4.3 |
| multidict | `infra/litellm/uv.lock` | 6.7.1 | 6.9.1 |
| multidict | `uv.lock` | 6.7.1 | 6.9.1 |
| oauthlib | `infra/litellm/uv.lock` | 4.0.0 | 4.0.1 |
| opentelemetry-api | `uv.lock` | 1.45.1 | 1.45.3 |
| opentelemetry-sdk | `uv.lock` | 1.45.1 | 1.45.3 |
| opentelemetry-semantic-conventions | `uv.lock` | 0.66b1 | 0.66b3 |
| pyasn1 | `uv.lock` | 0.6.4 | 0.6.5 |
| pyjwt | `infra/litellm/uv.lock` | 2.14.0 | 2.15.1 |
| pypdf | `uv.lock` | 6.19.0 | 7.3.1 |
| semver | `uv.lock` | 3.1.0 | 3.2.1 |
| soupsieve | `uv.lock` | 2.9.2 | 4.1.2 |
| wcmatch | `uv.lock` | 11.2 | 13.0 |
| yarl | `infra/litellm/uv.lock` | 1.24.5 | 1.25.1 |
| yarl | `uv.lock` | 1.24.5 | 1.25.1 |

`pypdf` is a direct pin in `packages/ge-criteria/pyproject.toml` and the verifier Dockerfile; every other package is transitive and moved in the lock only.
`bracex`, `yarl`, `opentelemetry-sdk` and `opentelemetry-semantic-conventions` moved with their parents.
`infra/litellm/pyproject.toml` moves its `exclude-newer-package` cutoffs for `oauthlib` and `filelock` to admit the fixed releases.

## Node

| Package | Root | Fix |
| --- | --- | --- |
| vite 8.3.8, systeminformation 5.33.32, brace-expansion 1.1.22 and 5.1.4 | `web` | lock move |
| systeminformation 5.33.32 | `services/zero` | lock move |
| ws 8.23.x | `web`, `landing`, `motion`, `services/zero` | lock move; landing's comes with wrangler 4.171.1 |
| fast-uri 3.1.9 and 4.2.4 | `web`, `landing` | lock move |
| glob, minimatch 9 | `web`, `landing`, `services/zero` | gone: override `gaxios@^7` 7.1.4, which drops the `rimraf` that locked them |
| minimatch 11 | `web`, `ramp-up`, parser | typescript-eslint 8.75.0 (web, parser); override 11.0.11 (ramp-up, for ts-morph) |
| uuid | `web`, `landing`, `services/zero` | override 11.1.1 |
| css-what | `landing` | override 8.1.0 |
| domutils | `landing` | override 4.1.2; linkedom's parents ask for 3.x, which has no fix, and its queries return the same on both |
| es-toolkit 1.53.2 | `web`, `ramp-up` | lock move |
| postcss-selector-parser 7.2.1 | `motion` | lock move |
| semver 6.3.2 and 7.8.6 | `web`, `landing`, `motion`, `ramp-up`, parser | lock move; `motion` also needs the override `semver@^7`, because Remotion pins an older 7.x |
| terser 5.51.4 | `motion` | lock move, with Remotion 4.0.549 |
| zod 4.6.7 | `ramp-up` | pin and override, for Nextra |
| @xmldom/xmldom 0.9.12, dompurify 3.5.0, katex 0.18.6 | `ramp-up` | overrides, for MathJax and Mermaid |
| parse5 8.1.1, seroval 1.6.12 | `ramp-up` | lock move |

zod 4.6.7 rejects a missing `children` key that Nextra 4.6.1's `Layout` validates before it adds the children, which stops the `ramp-up` build.
Nextra has no fixed release (its issues 4989 and 5036, pull request 5037), so `ramp-up/patches/nextra-theme-docs@4.6.1.patch` marks that key optional; drop it with the Nextra release that carries the fix.
`ramp-up/pnpm-workspace.yaml` loses its age exemption for `dompurify@3.4.17`, which is no longer locked.

## Release age

Every version the eight locks add was at least 14 days old on 2026-12-22 (the youngest, 14.1 days), so Dependencies rule 2 needs no exception.

## Gateway images

Production LiteLLM runs upstream's image with an overlay of packages from `infra/litellm/uv.lock`, so moving the lock alone patches only what the overlay names.
Upstream's own lock at v1.109.0 already carries fixed aiohttp 3.14.5, multidict 6.9.1 and PyJWT 2.15.0, but dnspython 2.9.0, filelock 3.32.7 and oauthlib 4.0.0.
`OVERLAY_SPECS` therefore gains those three, and `check_overlay.py` finds each package's module from its installed files, because `dnspython` installs `dns`.
The facade image exports its requirements from the root `uv.lock`, so its opentelemetry-api and pyasn1 move with it.

| Image | Before | After |
| --- | --- | --- |
| `litellm_image` | `litellm-proxy@sha256:bead697e…` | `litellm-proxy@sha256:561bdd1c…` (source sha256 `9de20130…`) |
| `runtime_proxy_image` | `gateway-runtime@sha256:3ca891af…` | `gateway-runtime@sha256:74f01eb9…` (source sha256 `e280d995…`) |

Both were built and pushed on beast from a clean checkout; the "Before" digests are the rollback targets.

### orjson in the LiteLLM image

No orjson release fixes its four advisories, and LiteLLM uses orjson on the JSON its callers send.
So the image uninstalls orjson and puts `images/litellm-proxy/orjson_stand_in.py` in its place, built on `pydantic_core`, which the image already carries, with key caching off.
It covers the names LiteLLM and FastAPI use (`loads`, `dumps`, `JSONDecodeError`, two option flags); no other package in the image imports orjson.
The build fails if orjson is still installed.
Remove the stand-in once orjson ships a fixed release that is 14 days old.

## Left open

| Package | Alerts | Why |
| --- | --- | --- |
| orjson 3.12.0, both `uv.lock` files (not the production LiteLLM image) | 8 (GHSA-x24x-6cph-g679 critical, GHSA-8w9h-qcf8-jg86 and GHSA-gxwc-9pfr-x84p high, GHSA-xx49-6mph-j9xm moderate) | No fixed release: 3.13.0, the newest on 2026-12-22, is affected. |
| pillow 13.0.0 | 3 (GHSA-rr9w-vmjp-9cg9, moderate) | No fixed release. The advisory is about `ImageMath`, which nothing in this repo calls. |
| diskcache 5.6.3 | 1 (GHSA-w8v5-vhqr-4h9v, moderate) | 5.6.4 was published 2026-12-15 and reaches 14 days on 2026-12-29. |

Both locks dropped orjson on 2026-12-28 ([dependabot-2026-12-28](dependabot-2026-12-28.md)).
Until then the orjson alerts stayed open because GitHub reads the locks: `infra/litellm/uv.lock` still installs orjson for a development proxy, and in the root `uv.lock` langsmith, dspy and langgraph-sdk import it.

## Deployment boundary

- A merged fix changes future installs and builds, not running containers.
- The two gateway images change when the merge's `deploy.yml` run rolls `variables.tf` to Cloud Run.
- `ge-verifier:0.4.8`, with pypdf 7.3.1, was built on 2026-12-23 from `4d9ea6fc22` with `--image-version 0.4.8` (the Dockerfile has since changed only its header comment and default `IMAGE_VERSION`), pushed as `sha256:f8e90d789cd7…` and recorded in `environment_images`. `DEFAULT_VERIFIER_IMAGE` names it, so new tasks are graded on it. A task whose `tests/Dockerfile` says `FROM ge-verifier:0.4.7` keeps that image and pypdf 6.19.0 until the line changes and its verifier is rebuilt. Rollback target: `ge-verifier@sha256:aaf98eb220f7…` (0.4.7).
- `landing` deploys through `deploy-landing.yml` on merge.
- No `.nvmrc` change.

## Verified

- On the old locks the floor test failed 56 rows, one or more for each fixed package; on the new locks the file passes. The pypdf 7.2.0, wcmatch 13.0, domutils, es-toolkit and postcss-selector-parser rows were added later and also failed before their moves.
- OSV on the final Python locks returns only orjson, pillow and diskcache. `pnpm audit` in the five pnpm roots and `npm audit` in `services/zero` return 0.
- Frozen installs of all six Node roots and both uv projects exit 0, and `check_dependency_policy.py` reports `dependency policy ok`.
- `web`: `tsc`, lint, a production build and 9,864 vitest tests pass.
- `landing`: `astro check`, the build and 624 tests pass.
- `motion`: typecheck and tests pass, and frame 60 of `how-it-starts` renders.
- `ramp-up`: the production build passes. On the running build, five pages answer 200 and the API request page draws its Mermaid diagram in Chrome.
- `services/zero`: `tsc` passes. The test run had 526 passes and 3 failures, all spawn deadlines in `release-helpers.test.ts` while five other checks ran; that file alone then passed 9 of 9 three times.
- `ge-criteria`: 447 tests pass on pypdf 7.3.1.
- LiteLLM 1.109.0 builds its FastAPI app in an environment synced from the new `infra/litellm/uv.lock`.
- The LiteLLM image's build ran both `check_overlay.py` checks in the real base and built 729 API paths.
- The pushed LiteLLM image started against `postgres:15-alpine` listening only on a unix socket, with the service's `?host=` URL and `USE_V2_MIGRATION_RESOLVER=false`, and issued a key. An earlier local build of the overlay, started without that variable, still exited 2 (P1001), so `main.tf` keeps it.
- The same 19 requests went to that image and to one that differs only in keeping orjson, on mock models: chat, streaming, Anthropic messages, router and key aliases, a 1.7 MB body, and malformed bodies. 17 answers matched after ids and times were masked; the other two are the same 400 with different parser wording.
- The stand-in is slower on large bodies. Over four runs the median latency for a 1.7 MB body averaged 24.5 ms, against 20.1 with orjson; parsing 1.58 MB alone took 6.5 ms against 1.3. Small bodies showed no clear difference (medians 7.3 to 16.8 ms against 7.4 to 18.2). The host was busy, so read these as rough.
- A local build of the facade from the same sources imports its app with opentelemetry-api 1.45.3 and pyasn1 0.6.5.
- A local 0.4.8 verifier build passes its judge parity and criteria checks, reads a two-page PDF's text on pypdf 7.3.1, and grades `images/verifier/example` with no network: two numeric scores, and the judged dimension recorded as errored for its missing key.
- The manifests of the published 0.4.7 and 0.4.8 differ in four entries: the image version, pypdf, the RewardKit commit (`463b2365a3` to `5dc6e1290a`, the ge-core pin) and the added `standardenvs-core` 0.2.0.
- Harbor trials on 0.4.8: `demo-sheet` scores 0.0 for `nop` and 1.0 for `oracle`, and `composed-two-mcp` 0.25 and 1.0. A two-page PDF task, checked through pypdf and by a `claude-code` judge on `claude-haiku-5-5`, scores 0.0 for `nop`, 1.0 for `oracle` and 1.0 for a real `claude-code` agent.
- The same PDF task scores the same on 0.4.7 and 0.4.8: 1.0 for a correct report and 0.375 for one with a wrong total and region, with the `claude-code` judge and with a LiteLLM judge. A LiteLLM judge gets the PDF as text with no page markers, so a criterion that named "page 2" failed a correct report on both images.

## Not run

- A `codex` or `agy` judge on `ge-verifier:0.4.8`; both CLIs are the versions 0.4.7 carries.
- `wrangler deploy` for `landing` on wrangler 4.171.1, which first runs on the merge.
- A full-length video render on Remotion 4.0.549.
- The Cloud Run revisions on the two new images, which start only after the merge.

## Advisories

| Package | Alerts | Fixed in | Advisories |
| --- | --- | --- | --- |
| @xmldom/xmldom | 13 | 0.9.11, 0.9.12 | GHSA-27p8-2357-5qqv GHSA-3px3-54cx-rmw9 GHSA-4w3w-2rp5-g8jm GHSA-6gmq-8vp8-gcm6 GHSA-6h8r-xr42-gp59 GHSA-6mj3-qw4j-hgrw GHSA-8344-3jmq-59r6 GHSA-93r5-fhx6-vmg9 GHSA-965w-775f-mr7g GHSA-c7q8-3ch8-vqpv GHSA-g53g-w8rj-fmg7 GHSA-vr34-hp96-76pp GHSA-w2rr-34g9-rvrj |
| aiohttp | 34 | 3.14.4 | GHSA-24c4-3p7v-29cm GHSA-28qf-cpwq-vmc2 GHSA-2g87-pp6c-29x5 GHSA-3rp8-rxj8-mvjw GHSA-494j-54xm-rwp3 GHSA-5pv8-vvhc-h7jv GHSA-5rmc-48h2-hvcm GHSA-5wr8-gcqf-gqf3 GHSA-6cjc-53gc-5rqm GHSA-9xw5-w5jj-pvcg GHSA-f9xw-jh8m-3mwq GHSA-gx76-c99x-2c96 GHSA-h4cc-hm5h-fmm9 GHSA-jm3w-gw2p-xjfj GHSA-pqxq-w44r-73xw GHSA-pw86-h8fm-j323 GHSA-xgw8-8ccx-rmqh |
| brace-expansion | 2 | 1.1.21, 5.0.12 | GHSA-q2hr-2g5m-vwhr |
| css-what | 1 | 8.1.0 | GHSA-4x64-245j-54h4 |
| diskcache | 1 | none | GHSA-w8v5-vhqr-4h9v |
| dnspython | 4 | 2.9.0, 2.9.2 | GHSA-45c3-73f7-pv4m GHSA-vvf4-9x63-8xvv |
| dompurify | 2 | 3.4.18, 3.5.0 | GHSA-hrxw-jjj6-2g2j GHSA-qm7q-q8h9-jg8q |
| domutils | 3 | 4.1.0 | GHSA-42h4-gpjh-8xhf GHSA-pvqx-4ghw-x6gp GHSA-qx47-vpjg-465w |
| es-toolkit | 2 | 1.53.1 | GHSA-mc5p-3gj7-h877 |
| fast-uri | 12 | 3.1.9, 4.2.3 | GHSA-333x-w4r6-6crp GHSA-w74x-v6f9-j3xg GHSA-wjr9-j795-jxcr GHSA-xhq7-xmqj-769h |
| filelock | 78 | 4.0.9, 4.2.1, 4.2.12, 4.3.0 | GHSA-22wc-j8c9-7gxg GHSA-386w-3w6q-9c53 GHSA-567q-5qvw-pf92 GHSA-57mc-wxv7-332q GHSA-5qxg-3g64-7g62 GHSA-6627-m3xw-93mp GHSA-69hj-f68j-2879 GHSA-6hxh-7x44-pwfg GHSA-6w8w-m5rc-xhvp GHSA-7mx6-8qvh-pvc4 GHSA-8f2v-28m2-26xx GHSA-8gxc-gmm5-cjc4 GHSA-8mx5-7m5m-r77g GHSA-9c4x-gm8v-wgc4 GHSA-9vhv-jxww-xfm5 GHSA-c7vg-7rqj-fjhq GHSA-cwqr-hh33-gh44 GHSA-cx2x-xp53-fq3w GHSA-f37p-fqrx-f498 GHSA-f65c-c2qh-wf3m GHSA-fff3-xpx8-wvvv GHSA-fmp2-7mgr-gp5h GHSA-fq56-3cx3-fjxp GHSA-gqj6-5294-r46r GHSA-h4mc-mqxc-5vrm GHSA-hjx8-83j4-9x3q GHSA-j77v-qg7h-37qr GHSA-j8f7-rjxc-mr56 GHSA-jcqr-c9r9-vgjh GHSA-jw9g-h6rh-jp8v GHSA-m462-7rxw-wvpg GHSA-q5j8-xrw5-8mhf GHSA-qg3h-xpfc-449f GHSA-qhq2-c99f-cqjv GHSA-rfpc-qcw5-3pc4 GHSA-v4x8-3wr5-3wq8 GHSA-v72p-9mx4-gh3c GHSA-vggp-mrgc-7g8j GHSA-x3f4-g3q6-f985 |
| glob | 3 | 13.0.7 | GHSA-3g3m-2fjr-6pw4 |
| katex | 1 | 0.18.2 | GHSA-238p-pmpm-9mq7 |
| mako | 1 | 1.4.2 | GHSA-5639-2j2p-m4mx |
| minimatch | 10 | 11.0.1, 11.0.8 | GHSA-c859-jr93-m5j4 GHSA-g3hv-75wg-m249 |
| multidict | 2 | 6.9.1 | GHSA-54p9-h82j-f925 |
| oauthlib | 1 | 4.0.1 | GHSA-3jp2-3mrg-2vxc |
| opentelemetry-api | 1 | 1.45.2 | GHSA-mf5v-w3w3-f6cg |
| orjson | 8 | none | GHSA-8w9h-qcf8-jg86 GHSA-gxwc-9pfr-x84p GHSA-x24x-6cph-g679 GHSA-xx49-6mph-j9xm |
| parse5 | 1 | 8.1.1 | GHSA-wp8c-jm64-5g84 |
| pillow | 3 | none | GHSA-rr9w-vmjp-9cg9 |
| postcss-selector-parser | 1 | 7.1.8 | GHSA-67xj-gfww-g738 |
| pyasn1 | 4 | 0.6.5 | GHSA-2qm8-x737-gmw5 GHSA-9m75-vc3g-4x39 GHSA-fm9c-5rcf-2q5p GHSA-mm57-4v3p-rchx |
| pyjwt | 2 | 2.15.0 | GHSA-42vr-xj54-vc7v GHSA-x33g-cr3x-6449 |
| pypdf | 38 | 6.20.0, 6.20.1, 6.21.0, 6.21.1, 6.21.2, 6.21.3, 6.21.4, 7.2.0 | GHSA-39mj-jf6j-2qj3 GHSA-42gh-23hr-vphw GHSA-4vqv-7265-gm2w GHSA-5849-834g-hvw5 GHSA-5hx5-vpf9-5wcv GHSA-62m5-6wh8-28x7 GHSA-6c7f-9265-g8fw GHSA-6vvc-x485-93v7 GHSA-7mh2-4gg2-979f GHSA-9mx8-4j7g-633p GHSA-cgf9-327m-v77c GHSA-cggf-277g-3q54 GHSA-f54x-cmq8-qg57 GHSA-gmh7-3g9r-mjh5 GHSA-jr96-gvgh-j3r4 GHSA-mfr5-77xh-9j7h GHSA-qfv9-64jg-mh7p GHSA-x3rh-gjgm-fmqc GHSA-vxwm-8m4v-3m2w |
| semver | 8 | 3.1.3, 6.3.2, 7.8.6 | GHSA-3qgw-g8j9-rcg4 GHSA-rfgr-cjwv-66j6 |
| seroval | 2 | 1.6.10, 1.6.11 | GHSA-9wx9-5pv9-3349 GHSA-f86p-h4j2-7qgj |
| soupsieve | 4 | 2.10.0, 3.0.2, 4.0.0 | GHSA-4j63-6c4x-wfg4 GHSA-6655-6qjp-jx7x GHSA-7g44-g9rc-x53w GHSA-mmhr-3c5m-f64f |
| systeminformation | 2 | 5.33.16 | GHSA-3f7j-7jwc-fxfj |
| terser | 1 | 5.51.3 | GHSA-6jpm-p5cq-9q44 |
| uuid | 3 | 11.1.1 | GHSA-w5hq-g745-h8pq |
| vite | 7 | 8.2.4, 8.2.5 | GHSA-587h-7wmj-h5pm GHSA-698v-4r3x-3vcv GHSA-9jrq-w75r-8gcw GHSA-p4f5-76q4-ffq7 GHSA-r825-w8mm-5pxw GHSA-rq7h-c2jc-7f22 GHSA-vfpm-58rq-9qcg |
| wcmatch | 1 | 13.0 | GHSA-5fhc-4v76-7q52 |
| ws | 4 | 8.23.0 | GHSA-37g9-w4hg-h9qr |
| zod | 2 | 4.6.6 | GHSA-mrhx-c7xc-m3w5 |

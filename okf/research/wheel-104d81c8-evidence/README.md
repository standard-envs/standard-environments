---
type: research
title: "Reviewed Harbor wheel acceptance at 104d81c8"
description: "Exact-pin local image receipts, gateway canary evidence, review scope, and production release boundaries."
resource: "packages/ge-core/src/ge_core/harbor/provider_support.py"
tags: [research, harbor, wheels, acceptance]
timestamp: "2026-09-23T00:02:39Z"
status: stable
sources:
  - "okf/research/wheel-104d81c8-evidence/manifest.json"
  - "okf/research/wheel-104d81c8-evidence/trace-review.json"
verified:
  by: "codex/harbor-agents-16-registry"
  at: "2026-09-23T00:02:39Z"
  method: "Reconciled the exact 51dfb02b installer-hardening child against this historical 104d81c8 receipt; the retained Docker evidence remains historical and no route semantics changed."
  status: pass
stale_after: "2027-03-09"
related:
  - "okf/research/harbor-gateway-route-matrix.md"
depends_on: []
implements: []
supersedes: []
---

# Reviewed Harbor wheel acceptance at 104d81c8

## Exact-child revalidation on 2026-09-22

GE's current dependency pin is
`51dfb02b33672c7b4411c5697a6b7539b17519d9`, an exact child of the historical
`104d81c8e098c5604a10f609503c6536d19f7516` commit documented here. The child
only hardens the Antigravity CLI installer download and adds its regression; it
does not modify route admission, model transformation, credential delivery, or
the canary artifacts in this receipt. GE refreshed the source attestation for
the changed adapter and passed its full local pre-push gate (8,169 passed, 2
skipped). No new Docker image, deployment, or live benchmark acceptance is
claimed, and the evidence below remains bound to the historical 104d81c8 build.

This receipt accompanies the GE dependency/registry update after PR280. Harbor
and RewardKit come from private fork commit
`104d81c8e098c5604a10f609503c6536d19f7516`. The GE candidate was built on
`425f866f` with only the dependency/source-evidence changes in this PR.

## Scope and review

The private integration includes scoped credential and endpoint repairs, cloud
credential redaction, native Computer1 client selection, and Copilot BYOK. It
contains no further public RewardKit or Antigravity contribution changes under
review in davidbzyk/harbor PR1/PR2; those remain separate release candidates.

Actual Claude Code Compound Engineering reviews completed on the private stack:

- Private PR6: seven-persona repair review at `cf6197d0` found two mixed scoped
  alias bugs. Both were repaired in `ed5e3bd2`; the same Claude CE session then
  completed bounded repair verification with no actionable findings. This was
  a continuation of the full review, not a second full reviewer battery.
- Private PR7: five-persona review at `e7814f2a` found no actionable findings.
  Final `104d81c8` only merges the independently checked shared alias repair;
  its Copilot adapter diff is unchanged.
- The separate upstream Codex PR8 at `6bc0356d` completed a five-persona review
  with no actionable findings. That isolated upstream branch was not merged
  wholesale into the integration stack.

The final private stack passed 2,397 Harbor agent tests (one skipped). Full
`ty check` still reports three baseline optional imports, so full type checking
is not green. GE registry/scaffold checks passed 87 tests; packaging/runtime
checks passed 65 tests before the final alias-only pin advance. The normal GE
pre-push gate is recorded in the accompanying PR validation.

Deferred review advice remains explicit: consolidate CLI alias selection and
Terminus/Computer1 kwargs reshaping in separate small changes. These reviews
are evidence of the inspected scope, not a guarantee that the fork has no bugs.

## What was built

Existing repository builders produced local `linux/amd64` images for GCP Batch,
AWS Batch, and the verifier. Both runner targets contain Harbor/RewardKit wheels
built from the exact commit; the verifier uses the matching RewardKit wheel.
`wheel-hashes-104d81c8.json` records staged artifact hashes.

The local candidate helper used a shared local clone as the builder's source
clone transport, then retained its normal exact-commit fetch/checkout and SHA
verification. This avoided a repeated remote clone failure without changing
product build code. Temporary Docker contexts contained staged wheels and the
required package sources, without the developer environment files.

`images-104d81c8.json` records **local image IDs**, architecture, entrypoints and
labels. They are not pushed registry digests. Network-disabled runtime probes
verified the imported Harbor revision and credential-module source hash, the
rederived registry, the AWS runner import, and the verifier's RewardKit pin,
package roster and AGY1.1.21 label. These are packaging/import checks; they do not
prove a live cloud job or authenticated grader invocation.

## Route acceptance and limits

`manifest.json` binds each fresh successful trial to its result digest and
retained artifacts. Each `result.json` remains directly readable. Raw traces,
reward details and output artifacts are retained byte-for-byte in
[traces-and-artifacts.tar.gz](traces-and-artifacts.tar.gz), with the same relative
paths used by the manifest and trace-review receipt. The manifest records the
archive hash; every member was verified against its original file hash. Extract
the archive beside the manifest to inspect those files. The two browser check
screenshots also remain directly readable. `trace-review.json` describes the manually inspected tool
or browser evidence, including OpenClaw's raw-transcript gap. Aider, Deerflow,
and Trae have CSV editing proofs, not MCP support claims. The browser check
uses screenshots and a click-revealed code. None of these narrow canaries is a
general benchmark-quality claim.

The committed proof seed has only fresh source-matching successes. The old
72b1ef55 ledger and evidence remain historical. The initial Hermes installer
timeout and stopped SWE-agent Ling loop are excluded. Each attempt used an
exact-model, expiring scoped gateway key, revoked in cleanup. All models were
free OpenRouter routes.

## Production rollout

No image was published, service restarted, database migrated or cloud job run
as part of this receipt. No schema migration is needed for this change.

After the GE PR is merged, release API/worker dependencies, accepted proof seed,
runner images and task verifier images together through the existing deployment
workflows. Publish the correct GCP and AWS targets and record immutable registry
digests. The configured GCP `batch-runner:main` tag is cached for 300 seconds;
advancing it affects later launches. AWS region mappings and verifier-image
mappings must be updated through their existing configuration owners. Refresh
preloaded/boot images where the deployment uses them. Preserve the prior image
and matching code/proof references for rollback, then run cloud acceptance.

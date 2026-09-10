# general-environments

> Working name. An open market for verifiable agent tasks.
> Vision: `../studio/.notes/NEXT-GEN/VISION_RFC.md` · Spec: `../studio/.notes/NEXT-GEN/SPEC.md`

**Harbor is the first-class citizen of this project** (SPEC D11). Harbor v0.22.0 owns
execution, grading (rewardkit), adapters, metrics, pass@k, and container providers.
We own the marketplace, the calibration loop, the app catalog, and the authoring UX.

The test for whether that boundary is holding: delete our domain tables and a plain
Harbor installation should remain.

## Development gates

Install the repository hooks once per clone:

```bash
make install-hooks
```

The pre-push hook runs static/contract checks and the PR's touched test surfaces,
using the diff from the remote default branch's merge base. API-only changes run
API tests; worker-only changes run worker tests; core-only changes run core tests.
Mixed changes combine those surfaces in one Python invocation. Web changes run
Vitest. Test-only changes use the exact tests. Shared Python dependencies or root
fixtures select all Python surfaces; unmapped paths get static checks with CI
providing complete behavioral coverage. An unavailable base stops scoped selection.

The complete local suite is optional:

```bash
make check                        # full Python + Vitest + static checks + Next build
GE_PRE_PUSH_FULL=1 git push        # full contracts/check gate before this push
```

`make check-full` aliases `make check`. Python gates are serialized and use a
unique PostgreSQL test database per worktree. Vitest runs without a browser server.

GitHub PR CI selects only the touched surfaces across the full PR diff. An API
change runs the two API shards; a web change runs Vitest; mixed changes run their
union. Static checks follow those surfaces, and OKF integrity checks always run.
Main pushes and manually dispatched CI runs cover all five Python partitions
and Vitest. Unmapped source paths fall back to full coverage. Required repository checks have a
ten-minute budget from runner startup, excluding queue time and external review
bots. Selected tests that fail, time out, or unexpectedly skip keep the aggregate red,
with logs retained as artifacts.
Playwright is retired; see [the audit](docs/testing/test-suite-audit.md) for
coverage decisions and measured results. Docker/cloud/live acceptance suites remain
explicit opt-in commands and are outside the required CI budget.

## Layout

```
packages/
  ge-core/          shared contracts — ports, domain models, config, local adapters
  ge-criteria/      our rewardkit criteria package (the ported grading logic)
  ge-adapter-apex/  Harbor adapter for the 480-task apex-agents corpus → first benchmark
services/
  api/              FastAPI: bundles, trials, review, catalog, market
  worker/           durable job service around `harbor run`
web/                Next.js app — module system, workbench, explorer
cli/                thin wrapper over `harbor`
images/verifier/    platform verifier image: rewardkit + ge-criteria + heavy deps
catalog/            app catalog definitions (open-source apps + their MCP servers)
```

## Local-first, cloud-seamed

Everything runs locally with Docker. Infrastructure sits behind ports in `ge_core.ports`, so the
move to GCP has defined replacement seams rather than requiring application-wide rewrites. The
cloud adapters are not implemented yet: identity, storage, queue, secrets, metering, distributed
runner durability, cancellation, and tenant isolation remain P4 engineering work, not config-only
switches.

| Port | Local (now) | Cloud (later) |
|---|---|---|
| `ObjectStorage` | filesystem, sha256-addressed | GCS |
| `IdentityProvider` | dev header stub (no auth per D2) | OIDC |
| `JobRunner` | `harbor run --env docker` | GKE-aware runner lifecycle |
| `CostMeter` | noop | LiteLLM virtual keys |
| `JobQueue` | in-memory | Cloud Tasks |
| `SecretStore` | mode-0600 files | Secret Manager / KMS |

**Rule:** application code imports protocols from `ge_core.ports`, never a concrete
adapter. `ge_core.adapters.factory` is the single wiring point. Violating this is
what turns a config change back into a rewrite.

## Container topology (D9)

```
┌─ agent container ──────────────┐   artifacts   ┌─ verifier container ─┐
│  agent harness (Harbor's)      │  ──────────▶  │  platform image      │
│  MCP servers (stdio/localhost) │               │  rewardkit + criteria│
│  the applications + state      │               │  network: none       │
└────────────────────────────────┘               └──────────────────────┘
```

Apps live *inside* the agent container, never as sidecars — a sidecar puts app state
behind HTTP and cuts the harness's own tools off from it. The verifier is separate for
isolation and pre-baked dependencies, and therefore sees only declared artifacts.

## Status

POC. Nothing here is production. See the spec's phasing section.

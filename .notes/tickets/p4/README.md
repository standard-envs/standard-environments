# P4 tickets — cloud and scale

One wave. Scope: **everything behind a port flips from local to cloud**, plus the platform
concerns that only exist once someone other than us is running a job — auth, isolation,
observability, deployment. Carved from `../../../../studio/.notes/NEXT-GEN/SPEC.md`; every
ticket cites the sections it implements.

The wave was commissioned on a specific claim: *the POC was built so this is a config change
rather than a rewrite.* Each ticket was written by reading the port, the adapter, and the
upstream it swaps to, and every one says plainly whether that held. The short answer is in
[Port readiness](#port-readiness). It held for one port of five.

## Tickets

| id | title | depends on | est |
|----|-------|-----------|-----|
| [401](401-oidc-identity.md) | OIDC identity provider — verify a real token, keep routes ignorant | — | M |
| [402](402-principal-store-and-provisioning.md) | Principals come from Postgres — provisioning, capabilities, API keys | 401 | L |
| [403](403-dev-header-out-of-the-contract.md) | Get the dev header out of the API contract and the browser | 401, 402 | M |
| [404](404-gcs-object-storage.md) | GCS object storage — one switch, signed URLs, the S3 adapter moved home | 005 | M |
| [405](405-gke-runner.md) | Run on GKE — `--env gke` is five required kwargs, a registry, and Cloud Build | 012, 017, 018 | L |
| [406](406-runner-durability-across-replicas.md) | Runner durability across replicas — kill the PID and the local handle file | 405, 014 | L |
| [407](407-one-queue.md) | One queue — settle the port against the Postgres job table before adding Cloud Tasks | 014 | M |
| [408](408-litellm-virtual-keys.md) | LiteLLM virtual keys — metering stops being stubbed | 402, 013 | L |
| [409](409-credential-source-and-byo.md) | `credential_source` — BYO tiers, and the eligibility check that has no home | 408 | M |
| [410](410-observability.md) | Observability — what a run failure looks like at 3am on someone else's cluster | 405, 406 | L |
| [411](411-tenant-isolation-and-blast-radius.md) | Tenant isolation and blast radius — what one job can reach and how much it can take | 405, 406, 402 | L |
| [412](412-deploy-migrate-rollback.md) | Deploy, migrate against a live database, and roll back | 019, 404 | L |
| [413](413-community-surface.md) | Community surface — a Discord, and the eleven words the spec gives it | — | S |

Three can start with no P4 predecessor: **401, 413**, and **407** (needs only P0 014).
404 needs only P0 005.

## Port readiness

The assessment this wave exists to produce. "Really just config?" means: does setting the
documented environment variable produce a working cloud path, or did the local adapter make an
assumption the cloud one cannot honour?

| Port | Local | Cloud | Really just config? | Leaks found |
|---|---|---|---|---|
| **Storage** | `LocalFileStorage` | GCS | **Nearly.** The digest, the deterministic packer, and the content model all survive untouched | Two switches, not one: `factory.py:48` raises on `GCS` while `ApiSettings.s3_endpoint_url` silently selects a *different* adapter living in the wrong package (`ge_api/storage.py`, whose own docstring says so). The worker reads `ge_core` settings and none of the API's, so it gets local storage regardless of what the API is configured with. `url_for` returns `file://` locally (`local_storage.py:293`) |
| **Queue** | `InMemoryQueue` | Cloud Tasks | **Moot — the question is wrong.** The durable queue already exists in Postgres with `FOR UPDATE SKIP LOCKED`, lease tokens, and explicit ack/nack | `JobQueue` and `InMemoryQueue` are unused by the job path — `JobService` calls `ge_worker.store` directly (`service.py:100,118,137`). Adding Cloud Tasks would be a third implementation and would trade a transactional enqueue for an HTTP push. The port docstring still advertises `CloudTasksQueue` as the P1 answer (`ports/queue.py:13-14`) |
| **Runner** | `LocalHarborRunner --env docker` | same class `--env gke` | **No.** The factory returns one adapter for both on the reasoning that "only `--env` differs" (`factory.py:62-74`). That is true for launching and false for everything after it | `GKEEnvironment` requires five mandatory kwargs — `cluster_name`, `region`, `namespace`, `registry_location`, `registry_name` (`harbor gke.py:316-320`) — and `_render_config` has no channel for them (`local_runner.py:79-85`); `RunnerSettings` has no field (`config.py:97`). `external_ref` is a PID (`:127`) cast back with `int()` (`:171`); `cancel` is `os.killpg` (`:197`), which on GKE kills the client and orphans the pods; handle and result state are local files. Images build through Cloud Build, so a `tests/` edit is a cloud round trip, not a `docker build` |
| **Meter** | `NoopCostMeter` | LiteLLM virtual keys | **No.** The port and the refusal arithmetic are right; everything behind them is unbuilt | Spend and ceilings live in process-local dicts (`noop_meter.py:41,53`), so a restart zeroes every user's spend while `cost_attribution` — written by ingest, read by nobody — holds the real numbers. Nothing mints a virtual key. `_child_env` sets the key as `OPENAI_API_KEY` with **no base URL** (`local_runner.py:90-95`), so it would route to OpenAI rather than the proxy, and Anthropic's variable is never set at all |
| **Identity** | `DevHeaderIdentity` | OIDC | **No, and this is the largest gap in the wave** | Principals are four literals in a module dict (`dev_identity.py:32-44,63`); `users` rows are written only by `testing.py:131`. `tasks.contributor_id` is `FK … ON DELETE RESTRICT` (`tasks.py:107`) and six more tables repeat it, so the first real login that authors anything fails on a foreign key. `X-Dev-User` is declared on `get_current_user` for the generated client (`deps.py:111`) and appears on **20 of 22 operations** in `openapi.json`. `dev_default_user_id` authenticates anonymous requests as a contributor (`dev_identity.py:89`). The web app has its own localStorage identity with ids that do not match the backend's, and never sends one, because `web/src/data/client.ts` issues no HTTP at all |

**What the seam did buy.** This is not a story about a bad design. `user_id` is opaque with no
CHECK constraint, `identities(provider, subject)` is modelled correctly from day one, routes
never branch on how a caller authenticated, `Principal` carries no provider detail, the digest
is a real sha256 over a deterministic archive, and `JobSpec.harbor_job_config` passes Harbor's
model through untouched. Every one of those decisions removes work this wave would otherwise be
doing, and rl-studio's Clerk autopsy (§1.3) is the counterfactual. The seam saved the
**refactor**. It did not build the **implementation**, and the spec's phrasing — "a swap rather
than a refactor" — has been read as though it did.

## Dependency graph

```
401 ──▶ 402 ──▶ 403
          │
          └──▶ 408 ──▶ 409          (013 ──▶ 408)
          │
          └────────────────────┐
                               ▼
012 ──▶ 017 ──▶ 018 ──▶ 405 ──▶ 406 ──▶ 411
                          ▲       │
                 014 ─────┘       └───▶ 410

005 ──▶ 404 ──▶ 412 ◀── 019
014 ──▶ 407
413 (standalone)
```

## Critical path

**012 → 017 → 018 → 405 → 406 → 411** (M + S + L + L + L + L), three of the four P4 links being
L. 405 is the schedule risk: it cannot start until P0's image work lands, and 406, 410, and 411
all sit behind it. Everything cloud-shaped about this wave is downstream of one ticket.

The identity chain **401 → 402 → 403** (M + L + M) is independent and should run in parallel
from day one. It has no dependency on the cluster and is the longest thing that is *not* on the
critical path — which makes it the one most likely to be started late and then block P3's auth
deadline (§9: "Auth decision lands here at the latest").

407 and 413 are small and unblocked. 404 needs only P0 005.

## What we found while carving these

**The runner's "one adapter, both environments" claim is the wave's single biggest correction.**
`factory.build_job_runner` returns `LocalHarborRunner` for `gke` on an explicit rationale
(`factory.py:63-68`), and `config.py:10-13` calls the flag "the entire promised cost of the
cloud migration". Reading Harbor 0.21.0's provider disproves it three ways at once — required
kwargs with no carrier, PID-based status, and a local-filesystem handle — and each failure is in
a different method, which is why it reads as a working abstraction until you deploy a second
replica. 405 and 406 split the fix along that line: 405 makes a GKE job *start*, 406 makes it
*survivable*.

**The queue swap named in the brief is a swap that should not happen.** The durable queue is
already built, in Postgres, with a better transactional property than any external broker can
offer — `store.enqueue` takes the caller's session, so the job row commits with the domain rows.
The port that describes it is good and the in-memory adapter that implements it is honest about
being non-durable. What is stale is the signpost: `ports/queue.py:13-14` and `config.py:64` both
still promise `CloudTasksQueue`, written before the table existed. 407 settles it and redirects
Cloud Tasks at the work it actually suits — post-run `atif2otel` conversion, diagnostics
recomputation, orphan sweeps.

**`_child_env` copies the whole environment.** `env = dict(os.environ)` at `local_runner.py:88`
hands every platform secret in the worker's environment to `harbor run`, and from there to
containers running contributor-authored task code. §8.4j states the opposite requirement in as
many words for the authoring container — "no platform API key, no DB credential, no
object-storage access" — and nothing enforces it for trial containers, which are the ones
running today. Three tickets touch this line (408 for proxy routing, 409 for BYO injection, 411
for the allowlist); **411 owns the rewrite** and the other two build on it. Do not land three
competing versions.

**Metering is not stubbed the way the spec says it is.** §9 says "metering stubbed" in P0, which
reads as *turned off*. What is actually true is that the enforcement path is wired to a
different data source than the billing path: `check_ceiling` sums an in-process dict while
ingest writes `cost_attribution` rows nobody reads. Left alone, that becomes a system that
believes it is enforcing budgets while enforcing nothing across a restart.

**Observability has never been specified.** No `opentelemetry`, `structlog`, `sentry`, or
`prometheus` dependency exists anywhere in the workspace; logging is nine `logging.getLogger`
calls and one `basicConfig`. §8.7 lists six things we still build and observability is not among
them, while §5.3a has already identified the failure that will page someone first — a transient
judge 429 voiding whole trials at 480-task scale.

**Nothing exists to deploy with.** No Dockerfile outside `docs/spike/` and `images/`, no
`.github/`, no `Makefile`, no `mise.toml`, empty `scripts/`. The migrations are healthy and
young — four revisions, all from one day — which makes now the cheapest moment this project will
ever have to adopt an expand-migrate-contract policy.

## Gaps found in the spec

1. **No user-provisioning path is specified anywhere** (402). §7 specifies the identity seam,
   §7.1 specifies the tables, and neither says who creates a `users` row, on what trigger, with
   what default role, or whether signup is open. The FKs are `RESTRICT`, so this is not a
   detail.
2. **`api_keys` has no table** (402). §7 says API-key auth is "ported… since it's already
   provider-independent"; §7.1 lists no storage for it, and the implementation derives keys as
   `prefix + user_id`.
3. **`--env gke` is not one flag** (405). §8.7 says "a batch is a `job.yaml` plus `--env gke`".
   The `job.yaml` must also carry cluster identity, namespace, and an Artifact Registry
   location, and image builds go through Cloud Build — which turns §5.3a's "changing any
   criterion requires a docker build" from annoying into a cloud round trip on the authoring
   loop §6.4 is designed around.
4. **`credential_source` is specified but still unplaced** (409). Inherited from P0's gap list
   and not yet closed: §5.3c says a `byo_*` trial is ineligible for delivery "checked at
   submission", and no submission path is specified to check it. §7.1 does not enumerate
   `cost_attribution`'s columns, which is how a prose requirement never reached the schema.
5. **There is no observability section** (410). §8.4i covers the user-facing live trajectory
   view and scopes OTel to "querying across runs" without saying who queries or why. The
   failure taxonomy of §8.4d should be the shared vocabulary between diagnostics and operations
   rather than two parallel ones.
6. **Multi-tenancy is one sentence** (411). §8.7 item 5 asks for isolation, fair scheduling, and
   quotas in a single line, while §8.4j specifies ringfencing in detail for a P2+ feature.
   Unstated: whether tenants share nodes, and what the answer is to a container escape from task
   code we accept without review (§5.4 stage 1 is explicitly review-free).
7. **No phase owns infrastructure** (412). §9 phases the product; P3 implies a publicly
   reachable system with no phase owning deployment, upgrade, or the migration event that §7.1's
   "regenerate promoted columns" makes of every Harbor release.
8. **Community is eleven words in a parenthetical** (413). §7 says a Discord "sits outside the
   platform — worth having, deliberately not something we build." That is a decision not to
   build software, which is much narrower than a decision about contributor onboarding and
   support — and VISION_RFC §6 makes contributor supply the business.

## Definition of done — applies to every ticket

Unchanged from P0. Reproduced so nobody has to open two files:

1. **Acceptance passes** as written in the ticket, with command output as evidence.
2. **Tests exist and run** under the repo entry point (019). A ticket that adds behaviour and no
   test is not done, whatever its acceptance block says.
3. **A review has been run at `xhigh`** on the ticket's diff, using `/code-review` or
   `/pr-review-toolkit:review-pr`. Findings recorded in the ticket under `## Review`, including
   the ones not fixed. **Model policy: Opus only** — never Haiku, never Sonnet, at any step,
   including cheap ones. `review-pr` inherits the session model and satisfies this by default;
   `/code-review` hardcodes Haiku at five steps and Sonnet at one and must be overridden.
4. **Reasonable findings are fixed** before the ticket closes — the P0 README's definition of
   "reasonable" applies verbatim.

Two additions specific to this wave:

5. **Cloud acceptance runs against a real cluster or bucket, once, by hand, with the output
   pasted into the ticket.** Several tickets here can be made to pass with a mock and prove
   nothing. Where a ticket asks for `kubectl` or `curl` output, that output is the evidence.
6. **The three tickets touching `_child_env` (408, 409, 411) coordinate.** 411 owns the
   allowlist rewrite; the others build on it.

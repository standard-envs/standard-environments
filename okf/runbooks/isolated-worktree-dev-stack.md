---
type: runbook
title: "Runbook: Isolated Worktree Dev Stack for Real Trials"
description: "Bring up a second API, web, and worker from a git worktree against a database of its own or the shared Cloud SQL one without colliding with the main checkout's stack, and clear the four runtime gaps that make the launcher look broken."
resource: "web/next.config.ts"
tags:
  - runbook
  - dev-stack
  - worktree
  - cors
  - dev-identity
  - litellm-gateway
  - worker-lanes
covers:
  - "mise.toml"
  - "services/api/src/ge_api/settings.py"
timestamp: "2026-10-07T17:08:00Z"
verified:
  by: "claude/dev-identity-per-port"
  at: "2026-10-07T17:08:00Z"
  details: "Dev identity per port (2026-10-07): section 3 says the bridge cookie is named ge-dev-user-<port>, that the old shared cookie is ignored, and what a port with no cookie acts as. Earlier: Developer onboarding recovered from PR 604 (2026-10-06): the mode list gains Developer mode and calls the isolated block one for experiments, as the template now does; the authentication section names the two registered web ports. PR 604's shortening of this runbook to four sections was not taken. Earlier: OKF sweep (2026-10-02): The description, section 1 database paragraph, the mise task names, the Temporal endpoint note and the browser-check sentence now match the repo. The unsupported worker-refuses-without-secret-store clause is replaced by where the file and KMS vaults live. Review fix (2026-10-03): the port table names mise run dev, mise run web and mise run worker as three tasks."
  method: "Dev identity per port (2026-10-07): read section 3 against devUserCookieName and writeDevUserCookie in web/src/lib/identity-store.ts and the dev branch of web/src/app/api/ge/[...path]/route.ts; the rest of the note was not re-read. Earlier: Developer onboarding recovered from PR 604 (2026-10-06): read the mode list and the authentication section against .env.local.example's three blocks, CONTRIBUTING.md and local-workos-setup.md (callbacks registered for ports 3000 and 3028). Sections 1 to 13 were not re-read. Earlier: OKF sweep (2026-10-02): Read the note's description, authentication, port, database, Temporal and port-squatter passages against .env.local.example, mise.toml, services/api/src/ge_api/settings.py, packages/ge-core/src/ge_core/adapters/factory.py and local_secrets.py, services/worker/src/ge_worker/main.py and the Settings secrets block in packages/ge-core/src/ge_core/config.py. Review fix (2026-10-03): read it against the dev, web and worker tasks in mise.toml. Earlier: Main VM layer 3 (2026-09-28): added the shared/isolated mode section, read against .env.local.example, mise.toml dev:db and Settings.local_temporal_is_loopback (test_config_factory D6 tests red then green). Earlier: Invite friends (2026-09-25): read against next.config.ts and src/next-config.test.ts (2 green). Earlier: Next.js configuration inspection and synthetic built-app auth regressions"
  status: pass
---

# Runbook: Isolated Worktree Dev Stack for Real Trials

Use this when a branch needs real trials (not fakes) while the main checkout's
stack keeps running. Everything below was learned on ticket 164 (PR #210) on
2026-09-02, where each gap in turn made the launcher look like a code
regression when it was runtime wiring.

## After the main VM cutover: developer, shared or isolated mode

Production runs on the main VM ([runbook](main-vm.md)); a local stack is never
production. `.env.local.example` has one block per mode, copied into the root `.env`:

- **Developer** (new contributors): the same Cloud SQL database, GCS store and KMS vault,
  signed in through WorkOS as yourself and reached through a developer identity the owner
  provisions; [Contributing](../../CONTRIBUTING.md) is the setup guide. Pages read REST
  here by design (section 2a).
- **Shared** (the owner): production's Cloud SQL database, GCS store and KMS vault, with
  `GE_DEPLOYMENT_NAME=local-<user>`. Job rows are scoped by deployment, so the local
  dispatcher and sweeps touch only this machine's rows; every machine or worktree that
  runs a worker needs its own name. Pages read REST here by design (section 2a).
  The main VM consumes the shared compute usage view asks so it can send spend alerts.
- **Isolated** (experiments, and branches that add a migration): `mise run dev:db` creates
  and migrates `ge_test_dev_<user>` on the local Postgres, adds the five dev identities
  of `DEFAULT_FIXTURES` as `users` rows and one accepted benchmark task
  (`dev-seed/hello-world`, listed by the launcher's corpus query), and, when
  `GE_METER__LITELLM_BASE_URL` and `GE_METER__LITELLM_MASTER_KEY` are both in `.env`,
  one fake `dev-seed-model` per gateway provider under that base URL, so a gateway-only
  harness has a model to pick (`scripts/dev_db.py`, loopback `ge_test*` only; it never
  writes `.env`), and prints its URL; storage is local and the vault is the file vault.
  A reseed leaves the identities, the task and any model list already stored as they
  are. The app's gateway sync replaces a seeded list once the gateway lists models for
  that provider; a provider it lists none for keeps its seeded model.
  The task has no bundle in storage, so this stack covers run setup and not a submitted
  run. It runs its own
  listing consumer for the loopback `ge_test_dev_<user>` database and its own Zero
  (section 2a). Shared and developer databases do not enable the local consumer.
  An isolated control worker also rebuilds its own compute usage views.
  Zero's authorize step reads the signed-in identity from `users`, so
  on 2026-11-16 a database without those rows answered 401 and pages read REST.

Every mode uses the local Temporal dev server (`mise run temporal`, `localhost:7233`).
With `GE_ENVIRONMENT_NAME=local`, settings refuse any non-loopback Temporal endpoint at
startup (`Settings.local_temporal_is_loopback`), so a local stack can never start
workflows in production's namespace.

Unit checks of default settings must also avoid checkout configuration. For example,
`test_config_factory.py` constructs `Settings(_env_file=None)` for its file-vault
check; otherwise a live checkout `.env` can select KMS and write synthetic test
credentials outside the temporary data directory. Keep the test's temporary
`GE_DATA_DIR` fixture and its assertions that files stay outside the checkout.

## Authentication mode

Dev-header authentication requires an explicit `GE_ENVIRONMENT_NAME=local`.
Keep it in the copied `.env` block or supply it to direct launch commands. This
repository serves only that identity: under `oidc` its web answers 503 (STA-1061 slice
1.13) and its API and worker refuse to start (slice 1.17). The rest of this section is
for a build that signs people in. With
`GE_IDENTITY__BACKEND=oidc`, `next.config.ts` embeds the auth mode at build time
and browser clients use the authenticated `/api/ge` bridge. Rebuild after changing
the mode; a browser dev-identity switch cannot select a WorkOS account. Follow the
[WorkOS foundation runbook](workos-auth-foundation.md) with explicit web/API origins,
and register the port's callback as that build's development guide says
([Contributing](../../CONTRIBUTING.md#4-configure-local-workos-sign-in)). Its route, return-path and proxy checks run in Vitest
(Playwright was retired on 2026-09-10); a real
WorkOS login and production run authorization remain separate release gates.

The optional Zero client shares query sources with `services/zero`. Next's Turbopack
and webpack aliases resolve those imports through the web package's Zero installation,
so separate service and web dependency installs cannot create two client runtimes.
Each `mise run web` start installs web's packages and then runs
`make services/zero/node_modules`; the team's `lane-ready` tool (outside this repo) runs
`web/setup.sh` in each new worktree, which runs `make -C .. -B web/node_modules services/zero/node_modules`. That links each package those sources import and
`services/zero/node_modules` lacks (`zod`, and `@rocicorp/zero` unless Zero is
installed there) to web's copy, so a fresh worktree's web needs no `npm ci` in
`services/zero`; `mise run dev:zero` runs one the first time it starts the service.
Isolated mode and every worktree stack point `NEXT_PUBLIC_GE_ZERO_URL` at their own
zero-cache (section 2a). Shared and Developer mode leave it unset and read REST by design.

When registry access is unavailable and the `uv` and `pnpm` caches are already
populated, set up a new worktree from those caches. From the worktree root, run
`uv sync --all-packages --frozen --offline` for the Python workspace only. For web,
run `pnpm install --offline --frozen-lockfile` in `web/`, then
`make services/zero/node_modules` from the root as in the Zero instructions above.
Last, run `UV_OFFLINE=1 lane-ready --check` when `lane-ready` is available; it
installs nothing, checks the remaining setup items including the pnpm dependencies,
and reports each missing item.

## 1. Pick ports that do not collide

| Stack | API | Web | Worker | Zero | Change streamer | Query server |
| --- | --- | --- | --- | --- | --- | --- |
| main checkout (`mise run dev`, `mise run web`, `mise run worker`, `mise run dev:zero`) | 8001 | 3000 | one | 4848 | 4849 | 4850 |
| ticket-152 worktree | 8010 | 3010 | one | 4858 | 4859 | 4860 |
| ticket-164 worktree | 8020 | 3020 | one | 4868 | 4869 | 4870 |

`mise run dev:zero` takes its three ports from the web's `PORT`: Zero on
`4848 + (PORT - 3000)`, its change streamer one above and the query server two above,
so two stacks need web ports at least 3 apart. Production's query server keeps 4870
(`services/zero/src/config.ts`); the root stack is told 4850.

Two servers can share one port number on macOS when they bind different addresses
(`127.0.0.1`, `::1`, `0.0.0.0`, `::`), and neither start fails. A tab on
`localhost:<port>` then loads from one and opens its HMR socket to the other, and Next
reloads the page each time the socket meets a different server session; that was the
reload loop of 2026-10-20 and 21. `scripts/web_dev.py`, which `mise run web` runs,
refuses to start when anything already listens on `PORT` (3000 when unset) at any
address and names the process. A server that arrives later is named once in the log
("also serves port").

Start a worktree's web in its own session, so it survives the shell that launched
it, and stop it through that session; a worktree session never stops or restarts
the main checkout's servers:

```
PORT=3090 GE_WEB_ORIGIN=http://localhost:3090 GE_API_INTERNAL_URL=http://localhost:8020 \
  nohup perl -MPOSIX -e 'fork and exit; setsid() > 0 or die "setsid: $!"; exec @ARGV' \
  mise run web >/dev/null 2>&1 &
# from the worktree root: stops this worktree's web_dev.py, tee and Next server
kill -TERM -"$(ps -o pgid= -p "$(pgrep -f "$PWD/.venv/bin/python ../scripts/web_dev.py")" | tr -d ' ')"
```

The two `GE_` values point the `/api/ge` bridge at the worktree's API (section 2);
without them it reads the main checkout's API on :8001. Perl forks before
`setsid()` because an interactive shell makes a background job its own process-group
leader, and `setsid()` refuses a leader; Perl returns -1 then, which `or die` would
not catch, so the check is `> 0`.

`scripts/web_dev.py` starts the Next server in a process group of its own under a
`--guard` process that relays the server's output. The guard ends the whole group
as soon as `web_dev.py` dies (its pipe to the guard closes), and at the server's next
log line after the log `tee` exits (the relay's write fails). Before the guard, killing the shell that ran a plain
`mise run web` left the server writing into a dead pipe at 100% CPU, timing out
every request (2026-10-21). A killed launcher now stops the server, so the
own-session launch above is still how a server outlives its shell.

There is no default database: `GE_API_DATABASE_URL` must be set. Sharing the
Cloud SQL database (shared mode) is a deliberate trade, not isolation: it is what
makes real benchmarks, credentials, and harness registry rows available to the
branch. The cost is schema coupling. The worker's
`assert_database_schema_current` raises `DatabaseSchemaMismatch` before polling
when `alembic_version` differs from the head of its own migration scripts, so the moment a
branch applies its migration, every other worktree's worker refuses that
database until it carries the same head. Either accept that only one branch's
worker runs at a time, or give a schema-changing branch isolated mode
(`mise run dev:db` creates `ge_test_dev_<user>` on the local Postgres) and
import any rows it needs beyond the seed above. Shared mode needs `GE_API_CLOUD_SQL_INSTANCE` and
`GE_API_CLOUD_SQL_IMPERSONATE` in the worktree's `.env`; the app opens Cloud SQL
in-process, with no proxy or socket. In isolated mode the file vault lives under
`GE_DATA_DIR` (`.ge-data`), so a worktree starts with an empty vault unless
`.ge-data` is symlinked to the main checkout's copy. Shared mode reads the KMS
vault named in `.env` instead.

## 2. CORS: the API allowlist names each web origin

`ge_api.settings.cors_origins` defaults to `http://localhost:3000` only. A web
dev server on any other port gets a 400 preflight with no allow-origin header,
and every browser fetch is dropped silently. The page renders with empty lists
and no error. Start the isolated API with:

```
GE_API_CORS_ORIGINS='["http://localhost:3020","http://127.0.0.1:3020"]'
```

Start that web with `GE_API_INTERNAL_URL=http://localhost:<api port>` and
`GE_WEB_ORIGIN=http://localhost:<web port>`. The `/api/ge` bridge
(`web/src/lib/auth-config.ts`) defaults to `http://localhost:8001`, so a worktree web
without it reads from the main checkout's API and its database, with no error
(learned 2026-10-18, when an isolated check first rendered shared-database rows).

Open the web at `localhost`, not `127.0.0.1`: Next 16 blocks its own dev
chunks from an origin it was not started on, which also leaves the page
unhydrated. The `/__ge_api` rewrite in `next.config.ts` would make reads
same-origin, but no client code uses it today.

## 2a. Zero for the stack's own database

Isolated mode and every worktree stack run their own zero-cache, so a page that reads
over Zero is built and checked here before production. Shared and Developer mode read
REST by design (decided 2026-11-16). A zero-cache against Cloud SQL would hold a
replication slot on production's database, and a sleeping laptop would make it keep
WAL. The deployed zero-cache accepts only tokens signed with production's secret, which
no machine holds.

**Once per machine**, as a Postgres superuser (Homebrew's is your own account) and with
no test connection open on any `ge_test*` database:

```
psql -d postgres -c "ALTER SYSTEM SET wal_level = 'logical'"
psql -d postgres -c "ALTER ROLE ge WITH REPLICATION"
psql -d postgres -c 'CREATE ROLE "ge-dev-zero@general-envs-poc-20260824.iam" NOLOGIN'
brew services restart postgresql@18
psql postgresql://ge:ge@localhost:5432/postgres -tAc "show wal_level"   # logical
```

`wal_level = logical` lets zero-cache read the database's changes. zero-cache connects
as `ge`, which needs REPLICATION to hold its slot (a superuser stack user needs none,
and is not asked for it). `ge` cannot grant itself either,
because it may not run `ALTER SYSTEM` or alter a role. The third role has production's
login name (`zero_server_db_login` in `services/zero/publication.json`) because every
`migrate.py` run's `converge` grants that login the published columns and fails without
it; locally it never logs in. `mise run dev:zero` checks all three and prints what is
missing.

**Start** from the checkout, after `mise run dev:db` and with the API and web started
as in sections 1 and 2 plus the Zero values below (ports for web 3090 and API 8020).
A new worktree runs `mise trust` once first; mise refuses an untrusted checkout's tasks.
On a database with no publication, `dev:zero` creates it through
`infra/zero/bootstrap.py`'s rendering, without its `ALTER ROLE` line; later
`migrate.py` runs keep it current.

```
# one signing secret for this shell, never written down: the API signs sync tokens with it and
# Zero's query server checks them with it
export GE_API_ZERO_SIGNING_SECRET="$(openssl rand -hex 32)"
# the API, with the Isolated block in .env: Zero on
mkdir -p logs
GE_ENVIRONMENT_NAME=local GE_API_ZERO_ENABLED=true \
  GE_API_CORS_ORIGINS='["http://localhost:3090","http://127.0.0.1:3090"]' \
  nohup perl -MPOSIX -e 'fork and exit; setsid() > 0 or die "setsid: $!"; exec @ARGV' \
  uv run uvicorn ge_api.main:app --host 127.0.0.1 --port 8020 \
  >"logs/api-8020-$(date +%F).log" 2>&1 &
# Zero, in its own session like the web
PORT=3090 \
  nohup perl -MPOSIX -e 'fork and exit; setsid() > 0 or die "setsid: $!"; exec @ARGV' \
  mise run dev:zero >/dev/null 2>&1 &
# optional: populate harness_catalog for Zero reads (API startup does not write it;
# without this step, harness pages fall back to GET /agents/catalog)
GE_ENVIRONMENT_NAME=local GE_API_ZERO_ENABLED=true \
  uv run python -m ge_api.services.harness_catalog
# the web: section 1's command with NEXT_PUBLIC_GE_ZERO_URL=http://localhost:4938 added
```

The API mints a sync token and Zero's query server checks it, so both commands read the
exported secret, which never leaves that shell; `dev:zero` stops when it is unset or under 32
bytes. Zero calls no API route, so `dev:zero` reads no API address.
Its replica lives in `.ge-data/zero/<checkout folder name>-<12 hex of its path>/`, so a
worktree whose `.ge-data` links to another checkout's, even one with the same folder
name, still keeps its own. Its log is
`logs/zero-<date>.log`. Each start takes one logical slot (`ge_display_0_a` on the first
start, 2026-11-16) and gets an admin password made for that start, which zero-cache
requires.

A migration that takes away or alters a published column stops Zero on purpose, and so can one
that adds to the published tables before Zero has started a second time on that database
([ADR-0123](../adrs/adr-0123-add-to-live-sync-in-place.md)): the launcher logs
`published tables changed: restarting to resync` and exits, so that the next start
re-copies the replica. Locally nothing restarts it, so run `mise run dev:zero` again;
until then pages read REST.

zero-cache listens on every interface, so other hosts on the machine's network can reach
its Zero and change-streamer ports. Zero 1.11.5 binds `host: "::"` in `HttpService`
(`out/zero-cache/src/services/http-service.js`), and its configuration has no setting
that changes it (read 2026-11-16). The query server binds loopback only.
On 1.11.5 the change-streamer refuses a connection that lacks its secret; `dev:zero` sets
none, so zero-cache generates one at start (GHSA-5mv3-647j-j599; #2107 shows an
unauthenticated WebSocket closed with `1002 unauthorized`). What a host on the network
could do with the Zero port itself was not tested; keep Zero stopped on a network you do
not trust.

**Stop** it with one TERM to the script, from the checkout root, never its process group:

```
kill -TERM "$(pgrep -f "$PWD/.venv/bin/python scripts/dev_zero.py start")"
```

The script runs `services/zero`'s start script under `.nvmrc`'s Node itself, with no
`npm` or `/bin/sh` between them. Production's image does the same, and a `/bin/sh` that
keeps its child would take the TERM and leave the launcher running. On a checkout's
first start the script runs `npm ci` in `services/zero` before it, without the Zero
values or a `GE_API_DATABASE_URL` the shell exported (in any letter case): only the
start script gets the database URL and the admin password, so a package's install
script never sees them. Install scripts still run, as they do in
production's image. A TERM during the
install stops the install, and Zero does not start; a failed install also stops the
start, with its exit code. The script passes the TERM to whichever is running, waits,
and exits with its code. `tee` then
reaches the end of its input, so the log keeps zero-cache's shutdown. zero-cache starts
its workers detached, each in a process group of its own, so a group kill never reaches
them. A group kill also ends `tee` first. On 2026-11-16 that left the
`replicator.js serving` worker running at 108% CPU and 2.3 GB until it got a TERM of its
own. One TERM to the script stopped every Zero process within 2 seconds and left the
slot inactive.

**Retire** a stack with `mise run dev:zero:drop` before dropping its database: it drops
the database's logical replication slots, refusing while one is in use, and deletes
the checkout's own folder under `.ge-data/zero/`. A slot left behind makes the local Postgres keep WAL for it, and
Postgres refuses `DROP DATABASE` while it exists.

A start holds a lock file beside that folder, `.ge-data/zero/<folder>.lock`, for as long
as it runs, and a drop takes the same lock. The file stays when a drop removes the folder,
so a start that opened it just before the drop still keeps a later start out. Neither
waits for the lock: a drop during a start, or a second start in the same checkout, stops
at once and prints the lock's path with the holder's action and pid. A holder empties the
file as it lets go, so a refusal in the instant before the next holder writes its line
prints only the path; a run killed with `kill -9` leaves its line until then. Without the lock, a drop
between a start's publication bootstrap and zero-cache's slot found no slot, removed the
replica and reported success, and zero-cache then made both again. The lock ends with
the process that holds it, so nothing cleans it up.

## 3. Dev identity is per browser origin

The web stores the chosen dev identity in `localStorage` under
`ge.dev-identity`, keyed by origin. A fresh origin starts as `dev-contributor`.
The `/api/ge` bridge reads it from a cookie, and a browser shares cookies across
the ports of one host, so the cookie is named by port: `ge-dev-user-<port>`
(`devUserCookieName` in `web/src/lib/identity-store.ts`). A worktree web on
`localhost:3030` therefore no longer changes who the main stack on
`localhost:3000` acts as. The bridge ignores the old shared `ge-dev-user` cookie;
a port with no cookie of its own acts as `dev-contributor` until the switcher is used.
Credentials in `user_credentials` belong to a `user_id`, normally `dev-admin`,
and the API filters `/settings/credentials` by the `X-Dev-User` header. So a
new port shows zero credentials until the header identity switcher is flipped
to admin. Verify from the shell:

```
curl -s -H 'X-Dev-User: dev-admin' http://127.0.0.1:8020/settings/credentials
```

## 4. Gateway harnesses need the meter settings on the API and the worker

Harnesses whose only credential channel is the platform gateway (opencode is
one) report `unavailable` with "the platform LiteLLM gateway is not
configured" unless the API process carries:

```
GE_METER__LITELLM_BASE_URL=http://127.0.0.1:4000
GE_METER__LITELLM_MASTER_KEY=<the key the litellm task was started with>
GE_METER__LITELLM_RUNTIME_BASE_URL=http://host.docker.internal:4000
```

The worker needs the same three so it can build gateway routes for the jobs it
claims. `mise run litellm` reads the key from `LITELLM_MASTER_KEY`; the value
lives in the shell that started it, not in `.env`. Copy it from a running
process's environment rather than retyping it. Never log or commit it.

`host.docker.internal:4000` is reachable from local Docker only, so a
gateway-only harness on the `gcpbatch` lane cannot reach a laptop gateway. Both
submit and the worker now refuse a gcpbatch gateway job whose address is
`host.docker.internal`, `localhost` or a loopback IP (ticket 166) instead of
letting the VM run an agent that makes zero model calls. Give the lane its own
address with the per-lane map, for example through an `ngrok http 4000`
tunnel while developing:

```
GE_METER__LITELLM_RUNTIME_BASE_URLS='{"gcpbatch":"https://<tunnel-host>"}'
```

Put it in the environment file both the API and the worker load, or export it
in each shell before starting them: the value is read at process start, and a
worker without it keeps the Docker-only runtime URL and refuses the lane's
gateway jobs. The durable answer is the Cloud Run gateway in
`infra/litellm/gcp`: an IAM-private management origin plus a public inference
facade from the `runtime_gateway_url` output. Set the management identity-token
audience and shared runtime URL as documented there; the per-lane map is then
not needed.

For a private CLI API proxy, run `mise run dev:tailnet` in the worktree to build
the userspace helper in its virtual environment. Set `GE_GATEWAY_API_URL` to
the web origin plus `/api` when starting LiteLLM, for example
`http://localhost:3090/api`. Use matching `GE_GATEWAY_API_TOKEN` on LiteLLM
and `GE_METER__GATEWAY_HOOK_TOKEN` on the API and worker. Save the network key
in Settings and select it on the proxy credential. The helper needs no host
Tailscale login. The hosted control-plane image builds the same helper.

## 5. Every worker serves every registered lane

`_served_environments()` returns the worker's own lane plus every runner the
factory registered. The factory registers the gcpbatch runner whenever the
shared `.env` names the estate, so every worker on the machine competes to
claim gcpbatch jobs, including workers running older runner code from other
worktrees. Before a lifecycle test, stop the workers you do not want claiming,
and confirm with:

```
pgrep -f 'bin/python3 -m ge_worker.main' | while read p; do lsof -p $p | awk '$4=="cwd"{print $9}'; done
```

The job row does not name its worker; the workflow history does:
`temporal workflow show -w job-<id>` lists the worker identity on each activity.

## 6. Contract drift shows up as a spinning launcher

The web validates `/agents` with a zod enum for `credential_channel`. When the
API gains a new enum member (main's `41f885e5` added `scoped_env`) and the web
contract is not widened, the whole list fails to parse and the launcher sits
on "loading harnesses…" with the zod error above it. Check
`web/src/data/client.ts` and `web/src/contracts/index.ts` together whenever
`KeyResolution` changes.

## 7. Three gcpbatch gaps that read as "the launcher is broken"

**Task runtime metadata not indexed.** Only when the worker runs with
`GE_GCPBATCH__REQUIRE_TASK_RUNTIME_METADATA=true` (default `false`) does the
gcpbatch submit path refuse a task whose runtime requirements were never
indexed (`gcpbatch refused at submit: task runtime metadata is not indexed`).
With the default, a task with a stored archive is admitted and nothing needs
to run. In strict mode, index the dataset from an artifact-capable
environment with `uv run ge-ingest task-runtime-backfill --dataset-id <uuid>`;
480 tasks took about 20 s. The index covers task.toml `docker_image`,
Dockerfile `FROM` lines, and `services.*.image` in the bundle's compose files;
a task whose compose stack names an image the index missed fails on the VM
with `No such image` and surfaces as `environment_image_unavailable`. When the
indexer learns a new source, re-index with `--force` (default runs skip
already-indexed tasks).

**Worker service account cannot read capacity.** Placement eligibility reads
regional quotas, machine types, and project quotas, so the reserver role
needs `compute.regions.get/list`, `compute.machineTypes.get/list`, `compute.acceleratorTypes.get/list` (GPU shapes), and
`compute.projects.get` (committed in `infra/gcpbatch/main.tf`). A 403 on
that read is now a `PlacementConfigError`: the job fails as
`environment_configuration` instead of queueing unbound. Apply the role
change live only when it matches the committed Terraform. Without
`compute.zoneOperations.list` in the same role, runs work and are metered from
when Batch reports them RUNNING, and the worker logs `machine start unreadable`.

**Home-region-only placement.** With `GE_GCPBATCH__PLACEMENTS` unset the only
candidate is the home region. A zone pool exhaustion then has nowhere to
advance to; the runner logs "no candidate left; waiting on budget" once and
fails the job as `capacity_unavailable` when `placement_total_seconds`
(1800 s) expires. Five n2-standard-4 jobs in us-east1 did exactly that on
2026-09-03. Declare remote candidates, each naming its own subnetwork when
the home one is set, before a multi-region trial. The poc estate now declares
all nine US regions (28 zones) in `poc.auto.tfvars` and the shared `.env`
carries the matching `GE_GCPBATCH__PLACEMENTS`; two more n2-standard-4 jobs
stalled across us-east1-b, -c and -d that evening before the list existed.

## 8. Disk quota, not CPU quota, was the first wall

`SSD_TOTAL_GB` is 500 GB per region on this project and pd-balanced boot
disks count against it, so 100 GB boot disks cap a region at five concurrent
VMs while every CPU row still shows headroom. Batch reports it as a quota
check; the runner's quota-recreate keeps the hold and the job clears once a
VM releases. Eligibility now reads that row alongside the CPU family and
`INSTANCES` rows. Any quota request should list `SSD_TOTAL_GB` and
`INSTANCES` per region next to `CPUS_ALL_REGIONS` and the CPU family.

## 9. Batch runner code ships per phase; the image carries its toolchain

The Batch image carries the pinned Harbor toolchain, Docker CLI plugins, Deno
and the bootstrap. It does not carry ge-core runtime code for Batch phases. The
deployed control-plane image supplies prebuilt ge-core and workspace wheels; a
worker in a local checkout falls back to building them once per process when
`GE_RUNNER__CODE_WHEELS_DIR` is unset. For each new phase, the worker puts missing wheel
digests in the shared CAS and names the selected wheel filenames and digests in
the Batch job. The VM bootstrap verifies and installs those exact bytes. A
worker-bound phase keeps its selected image and wheel inputs; launch uses the
stored runner-image digest without a new registry probe. A direct adapter
launch without a prepared digest may pass the configured tag to Batch on an
ordinary lookup error such as registry access denial. Reported missing images
and failed fresh inspections use their refusal or preparation paths.

The toolchain contract covers the Harbor commit, exported requirements,
bootstrap bytes and image recipe. Launch preparation checks that contract and
prepares a compatible image automatically when needed. Changes confined to
ge-core/workspace runtime wheels need no image rebuild if the Harbor pin,
toolchain requirements, bootstrap bytes and image recipe stay unchanged. The
configured `GE_GCPBATCH__RUNNER_IMAGE` may be a tag, such as
`…/ge/batch-runner:main`, or an explicit digest, such as
`…/ge/batch-runner@sha256:<digest>`. Worker preparation resolves tags or
confirms explicit digests, then stores the selected digest for worker-bound
launches. See
[runner code ships per job](worker-loop.md#runner-code-ships-per-job-2026-09-23)
and [automatic runner image preparation](worker-loop.md#automatic-runner-image-preparation-2026-10-01).

Manual image publication on beast remains an operator option. Use our own
registry base:

```
DOCKER_HOST=ssh://beast uv run python scripts/build_batch_runner_image.py \
  --registry us-east1-docker.pkg.dev/<project>/ge --image-version main
```

The Dockerfile's base is `…/ge/python@sha256:…`, published from beast's own
image store; Docker Hub is never contacted (§12). From a worktree, `.ge-data`
is a symlink and Docker refuses to follow it out of the build context; the
script builds from a scratch context holding only the staged wheels.

## 10. A subscription judge dies when the laptop refreshes it

An imported Codex `auth.json` shares a login with the laptop CLI, and Codex
rotates the refresh token on every refresh. The vault copy is dead the next
time the CLI refreshes, and the symptom is a graded run voided with
`401 Unauthorized: Provided authentication token is expired` from the judge.
The platform now rotates vault tokens itself (ADR-0008): a submit preflight and a
launch refresh for the credentials a run names (`refresh_due_sign_ins`), with no
clock-driven sweep over idle sign-ins. For that to
hold, give the platform its own Codex login and import that file; keep using
the laptop CLI under a different login. A provider refusal is logged as
"re-login required" and the run is refused by name at submit.

An earlier clock-driven sweep ran on every worker tick and treated a
credential registered without `expires_at` as due, so one dead token sent a
refresh to `auth.openai.com` every two seconds (428 refusals in an hour). That
sweep is gone: a sign-in is refreshed only when something is about to use it.
A job's submit preflight (`preflight_refresh`) and launch, a plugin run's order
and launch, and a Task QA chat's launch read the expiry out of the stored token
and refresh within its lead (`SubscriptionRefresh.preflight_lead`, one hour for
Codex, five for Grok). A Codex job's submit and launch add the run's declared
duration to that hour (`run_lead`, on because the Codex row sets `covers_run`),
so a token due to expire before the run ends plus that hour is refreshed first.
Nothing then checks that the new token lasts that long. Plugin runs and Task QA
use the lead alone.
Two reads that launch nothing refresh as well: a CLI
model listing refreshes a sign-in due within an hour (`REFRESH_LEAD` in
`cli_model_listing.py`), and a credential usage read refreshes one only once it
has expired (`_secret_for_read` in `credential_usage.py`). A dedicated login for
the platform:

```
mkdir -p -m 700 "$HOME/.codex-platform"
CODEX_HOME="$HOME/.codex-platform" codex -c 'cli_auth_credentials_store="file"' login
```

then import `~/.codex-platform/auth.json` on the credentials page, or with
`ge-ingest credentials import`, which takes a sign-in only from that file and from
`~/.codex/auth.json` only an API key. The command also imports Claude Code's
short-lived sign-in, described below, and has no flag to leave it out, so once a
`claude setup-token` token is saved, import the Codex file on the credentials page
instead. It prints a line for each credential it finds, with the reason beneath any it
refused, already holds, or could not read from a file or the keychain, and exits 2 when
one was refused or could not be read. The command saves to `dev-contributor` (`GE_SECRETS__DEFAULT_USER_ID`), so
pass `--as-user <user id>` when you sign in to the app as anyone else, such as
through WorkOS. The laptop CLI keeps `~/.codex` and never rotates the platform's
token. Delete `~/.codex-platform` once its `auth.json` is imported, since a Codex
run in that home would refresh and sign the imported copy out. To sign in again,
delete the folder if it is still there, run the two commands above again, and
replace the saved secret with Edit on the credentials page, choosing the new
`auth.json`. Importing it again instead saves a second copy, and Edit on the first one
then refuses the same secret as a duplicate.

An imported Claude Code token has the same failure with no refresh path at
all: `ge-ingest credentials import` takes `claudeAiOauth.accessToken`, which
Claude Code rotates within hours, and Anthropic then answers `401 OAuth access
token has been revoked` on the VM. The row shows `unknown` health because no
expiry is recorded. Submit now asks the provider first (`GE_SECRETS__LIVE_PROBE`,
default on): a 401/403 marks the credential revoked and refuses the run by
name before any VM is spent. Register a long-lived token instead:
`claude setup-token`, pasted into Settings → Credentials.

Three edges the Codex review of PR 224 closed: the probe (and the refresh)
run on the credential auto-selection picked, not only on ids the request
named; the revocation is committed on its own connection, so the 409 that
rolls the request back does not undo it; and a refresh the provider refuses
outright for a named, due credential refuses the run instead of letting a
token with thirty minutes left start a multi-hour job. A sign-in with an unknown
expiry is due for refresh at submit or launch; idle sign-ins have no sweep.

## 11. A dataset nobody indexed launches VMs that cannot pull their image

`resolve_run_group_sandboxes` used to admit a task with no runtime metadata
and no image mapping; the VM then pulled a bare `…-env:0.1.0` and failed.
Submit now indexes such a task from its bundle on the spot. To index a
whole dataset ahead of time:

```
uv run ge-ingest task-runtime-backfill --dataset-id <uuid>
```

## 11a. A `no-network` verifier needs Harbor's egress sidecar on the VM

Harbor builds `harbor-prebuilt:harbor-docker-egress-control-sidecar--<hash>`
with `docker buildx` from a Docker Hub image whenever a task's network policy
is not `public` (hil-bench graders declare `no-network`). We never contact
Docker Hub, so the VM stages our build under that exact name and Harbor's
build step finds it present. Set `GE_GCPBATCH__EGRESS_SIDECAR_IMAGE` to the
`harbor-egress-sidecar:main` tag; publish it after every Harbor pin bump with

```
DOCKER_HOST=ssh://beast uv run python scripts/build_egress_sidecar_image.py \
  --registry us-east1-docker.pkg.dev/<project>/ge --image-version main
```

The script prints the local name Harbor expects; `ge_core.gcp_batch.egress`
computes the same name at launch. That name comes from the pinned Harbor, not from the
image, so a skipped publish runs the older sidecar under the newer name, and nothing reports
it. Harbor would also probe the kernel for
nftables by running an alpine image from Docker Hub; on Batch VMs the runner
sets `GE_HARBOR_EGRESS_KERNEL_SUPPORT=assumed` and the plugin shim declares
support instead (the VM is ours). Laptops keep Harbor's probe.

## 12. `127.0.0.1:5432` can belong to someone else

Postgres binds `*:5432`, but a more specific listener on `127.0.0.1:5432`
wins for IPv4 loopback. On 2026-09-03 the Devin desktop app held that
address, so `psql -h 127.0.0.1` and `pg_isready -h 127.0.0.1` hung with "no
response" while `localhost` (which macOS resolves to `::1` first) and every
service using the default `localhost:5432` URL kept working. Check with:

```
lsof -nP -iTCP:5432 -sTCP:LISTEN
```

Use `localhost` in scripts, and treat a hanging loopback connection as a port
squatter before treating it as a Postgres outage.

The same app held `127.0.0.1:7233`, Temporal's default port, and it answers
gRPC well enough that the API's health check passed and `DatasetImagesWorkflow`
was "started" on a Temporal that was not ours, so a submit refusal promised a
publish nobody here would run. On 2026-09-03 the shared `.env` pinned
`GE_TEMPORAL__ENDPOINT=127.0.0.1:7234` and ran `temporal server start-dev` on
7234 to avoid it. Today `.env.local.example` names `localhost:7233` and
`mise run temporal` serves it (UI on 8233); if another app holds 7233, free the
port first. The Temporal server and the orchestrator (`mise run orchestrator`)
must both be running for "publishing images now" to be true.

## 13. Two backfills and one ceiling worth knowing

- `uv run ge-ingest task-runtime-backfill [--dataset-id <uuid>] [--force]`
  indexes runtime facts (verifier mode, image references including compose
  services) for stored tasks; `--force` re-inspects indexed tasks after the
  indexer learns a new source.
- `uv run ge-ingest attempt-outcome-backfill [--dry-run] [--limit N] [--after
  <trial-id>]` applies the 166 attempt classification to trials ingested
  before it existed; a bounded run prints the `--after` cursor for the next
  page (see `okf/architectures/run-outcome-classification.md`).
- `GE_GCPBATCH__QUOTA_HOLD_TOTAL_SECONDS` (default 14400): an attempt held by
  the project's own quota does not spend the 1800 s placement budget; this is
  its own ceiling before it fails as `capacity_unavailable`.

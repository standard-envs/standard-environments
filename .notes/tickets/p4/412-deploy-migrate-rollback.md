---
id: 412
title: Deploy, migrate against a live database, and roll back
spec: "§2, §7, §9 P3, D12"
depends_on: [019, 404]
estimate: L
---

## Context
There is nothing to deploy with. The repo has no Dockerfile for the API, the worker, or the
web app; no Kubernetes manifests, no Helm chart, no Terraform; no `.github/` directory at all;
and no `Makefile` or `mise.toml` (P0 019 writes the test entry point and is why this depends
on it). The only compose file in the tree belongs to a spike probe
(`docs/spike/a2-pg/environment/docker-compose.yaml`). `ApiSettings` defaults point at a
natively-installed Postgres on localhost and say so deliberately (`settings.py:13-17`) — the
right call for a laptop, and a starting point with nothing after it.

Migrations exist and are healthy: four Alembic revisions under `services/api/migrations/`, and
019 notes the round-trip test that catches a bad downgrade. What does not exist is a policy for
running them against a database that has a lab's job history in it while the previous version
of the code is still serving traffic.

That policy matters more here than in most services, for a specific reason: §7.1's category A
tables store Harbor's models as `jsonb` with promoted columns, and "when Harbor's models
change, we regenerate promoted columns". A Harbor upgrade is therefore a migration event over
potentially millions of `trials` rows, and §3.1 says a format-schema bump is "a migration event
for the bundle index" too. Those are the migrations that will hurt, and they are the ones the
repo has never rehearsed.

## Scope
In:
- **Images.** Multi-stage Dockerfiles for `services/api`, `services/worker`, and `web`, built
  reproducibly and tagged by commit digest. The worker image needs `gcloud` and a kubeconfig
  path per 405's preflight — state how the cluster credential reaches it (workload identity,
  not a mounted key file).
- **Manifests.** Deployment, Service, and probe wiring using the health endpoints that already
  exist (`routers/health.py` — liveness dependency-free, readiness exercising Postgres and
  storage; that split is exactly what a rollout needs). Separate worker Deployment with its own
  replica count and graceful-shutdown handling: a worker killed mid-poll must nack rather than
  strand a lease (407, 406).
- **A migration policy, written down and enforced by CI.** Expand-migrate-contract: additive
  changes deploy ahead of the code that uses them; destructive changes wait a release. A CI
  check that fails any revision containing a `DROP COLUMN`, a `NOT NULL` added without a
  default, or a `RENAME` unless the PR carries an explicit override label. This is the cheapest
  guardrail in the ticket and the one most likely to save a Saturday.
- **Rehearse against volume.** Run the full migration chain against a database seeded with the
  480-task corpus and its trials, and record the timing. A migration that locks `trials` for
  ten minutes is a finding, not a surprise. Include the lock analysis in the ticket.
- **Rollback, defined precisely.** Code rollback is an image tag. Schema rollback is usually
  *not* a downgrade — say so, and define the actual procedure: roll code back to the last
  version compatible with the current schema, which is what expand-migrate-contract buys. The
  downgrade path stays tested (019) because it is the escape hatch, not the plan.
- **A staging environment** that runs the same manifests. `Settings.environment_name` already
  anticipates `local | staging | prod` (`config.py:146`) and nothing consumes it.
- **The startup assertion.** `Settings.is_local` returns True only when every port is on its
  local implementation, and its docstring says "if this is False, the dev-header identity
  provider must not be in play" (`config.py:162-175`). Make that an actual boot-time refusal in
  any non-local `environment_name`, so no deployment can ever serve traffic on
  `DevHeaderIdentity`. Small, and it removes an entire class of catastrophe.
- **In-flight jobs across a deploy.** A lab's 5,000-trial job must survive the rollout. 406
  makes handles replica-independent; this ticket proves it by deploying mid-job.

Not in:
- Cluster creation and node pools (411 owns isolation; capacity planning is separate).
- Blue/green or canary. Rolling updates with probes are enough at this stage.
- Backups and disaster recovery. Real, and its own ticket — name it in the README rather than
  half-doing it here.

## Acceptance
```
docker build -f services/api/Dockerfile -t ge-api:test . && docker run --rm ge-api:test --version
```
and the equivalent for worker and web all succeed.

```
uv run alembic upgrade head && uv run alembic downgrade -1 && uv run alembic upgrade head
```
against a corpus-seeded database, with timings for each revision recorded in the ticket.

```
GE_ENVIRONMENT_NAME=prod GE_IDENTITY__BACKEND=dev_header uv run python -m ge_api.main
```
exits non-zero with a message naming the identity backend. This is the assertion that matters
most; test it directly.

A rollout rehearsal, with output pasted: submit a job, roll the worker deployment, confirm the
job completes and ingests exactly once, with no duplicate `trials` rows.

CI: a PR adding a revision with `op.drop_column` fails the schema check; the same PR with the
override label passes.

## Spec gap
§9 phases the product and never phases the infrastructure. P3 says "Auth decision lands here at
the latest (public users exist now)" — which implies a deployed, publicly reachable system
somewhere before P3, with no phase owning how it gets deployed, how it is upgraded, or what
happens when a Harbor version bump requires rewriting promoted columns across the `trials`
table. §1.6 already flags the upgrade risk ("pin versions, run the full example suite against
every upgrade") without naming who runs it or where. Add an operations phase, or fold it into
P3 explicitly.

## Notes
- Absent, verified: no `Dockerfile` outside `docs/spike/` and `images/`, no `.github/`, no
  `Makefile`, no `mise.toml`, empty `scripts/`.
- `services/api/migrations/versions/` — four revisions, all dated 2026-08-17. The schema is
  young, which is exactly when the migration policy is cheap to adopt.
- `services/api/src/ge_api/settings.py:13-17` — the deliberate laptop default, and the note
  that no compose file ships on purpose. Keep that reasoning for local; this ticket adds the
  other end.
- `packages/ge-core/src/ge_core/config.py:146` (`environment_name`), `:162-175` (`is_local`).
- `services/api/src/ge_api/routers/health.py:24-40` — liveness/readiness split, already
  probe-shaped.
- §7.1 category A's "regenerate promoted columns" is the migration class to rehearse first.

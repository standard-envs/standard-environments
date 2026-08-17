---
id: 411
title: Tenant isolation and blast radius — what one job can reach and how much it can take
spec: "§8.7 items 2 and 5, §5.4, §8.4j, D9, D17"
depends_on: [405, 406, 402]
estimate: L
---

## Context
§8.7 item 5 asks for "isolation, fair scheduling, and per-user quotas across concurrent jobs
from different accounts". None of the three exists, and there is no tenant entity to hang them
on — `users` has a role and capabilities and nothing above it (`db/tables/identity.py:36`).
Visibility (D17) is a per-task state, which P0 007 lands in the query layer; that governs who
can *see* a task, not what a running job can *reach*.

The concrete blast radius today, and this is the finding worth acting on first:

**`LocalHarborRunner._child_env` copies the entire process environment into the Harbor
child** — `env = dict(os.environ)` (`local_runner.py:88`) — then adds the job's extras. On a
laptop that is convenient. On a worker pod it means every platform secret in the worker's
environment is handed to `harbor run`, which hands an environment to agent containers running
contributor-authored task code. §8.4j states the opposite requirement for the authoring
container in as many words: "The container holds the *user's* model credential and nothing of
ours — no platform API key, no DB credential, no object-storage access." Nothing enforces that
for trial containers, and trial containers are the ones running today.

D9's topology gives us the *grading* boundary — `tests/` is the verifier build context, never
uploaded to the agent, and §5.3b is right that this is the real anti-cheat boundary. What D9
does not give us is a boundary between one tenant's job and another's, or between a job and
the platform.

## Scope
In:
- **An allowlist, not a copy.** `_child_env` passes an explicitly enumerated set: the
  provider/proxy variables the run needs (408, 409), the correlation id (410), and nothing
  else. Everything else is dropped by default. This is a small diff and the single highest
  value item in this ticket.
- **A namespace per tenant on GKE.** 405 makes `namespace` a per-job environment kwarg for
  exactly this reason. Add `NetworkPolicy` (default deny egress, allowlist model APIs and
  package registries per §8.4j), `ResourceQuota`, and `LimitRange` per namespace, plus a
  restricted `PodSecurityContext`. State explicitly whether tenants share node pools; if they
  do, say what that means for a container escape and write it down rather than discovering the
  answer later.
- **Per-user concurrency quotas** at claim time: a user's Nth concurrent job waits rather than
  launching. `job_submissions` already has `submitted_by` (`db/tables/jobs.py:75`), so this is
  a predicate on the claim query, not new plumbing. Fair scheduling can start as
  round-robin-by-user over the pending set; do not build a scheduler.
- **Per-run image pull scope.** A composed image (018) is content-addressed on its build spec,
  and a contributor-supplied MCP server can be in it (§5.4 task-scoped tier, no review). Pull
  credentials handed to a trial must not grant read of every other tenant's images.
- **Network policy per task phase**, which Harbor already models: `public` / `no-network` /
  `allowlist` per environment, agent, and verifier phase (§1.4). §5.3a found `no-network` is
  unsupported on local Docker and must be validated on GKE — do that here and record the
  result. Verifiers default to `no-network`; if that turns out not to hold on GKE, it is a
  finding that changes the topology story and needs writing back into the spec.
- A decision on the tenant entity: is a tenant a user, or an organization users belong to?
  Recommend deferring the org entity and scoping quotas to `user_id` — but decide it here,
  because every table this ticket touches inherits the answer.

Not in:
- Autoscaling and node-pool cost tuning. Adjacent, separate, cheaper to do once isolation is
  settled.
- The authoring container (§8.4j, P2+). Its ringfence table is the reference design for this
  ticket; reuse the rules rather than inventing a second set.
- Security review of contributed MCP servers for catalog promotion (§5.4 stage 2).

## Acceptance
```
uv run pytest packages/ge-core/tests/test_local_runner.py -q
```
gains `test_child_env_is_an_allowlist`: set `GE_API_DATABASE_URL`, `AWS_SECRET_ACCESS_KEY`,
and a fake platform key in `os.environ`, render a child env, and assert none of them survive.
Write it failing first — today all three pass straight through.

```
kubectl -n <tenant-ns> exec <trial-pod> -- env | grep -E 'DATABASE|SECRET|GE_API'
```
returns nothing on a real GKE run. Paste the output.

```
kubectl -n <tenant-ns> exec <trial-pod> -- curl -sS -m 5 https://example.com
```
fails under a `no-network` verifier policy and under the default-deny agent policy for a host
outside the allowlist; the same call to the model proxy succeeds. Three results, all pasted.

```
uv run pytest services/worker/tests/test_quotas.py -q
```
covers: user A submitting N+1 concurrent jobs leaves the last pending; user B's job is
unaffected by user A's queue depth; a quota change takes effect without a restart.

## Spec gap
§8.7 item 5 is one sentence — "Multi-tenancy. Isolation, fair scheduling, and per-user quotas
across concurrent jobs from different accounts" — for what is a whole subsystem, while §8.4j
specifies ringfencing in detail for a P2+ feature. The isolation rules should be stated once,
at platform level, and referenced by both. Also unstated: whether tenants may share nodes, and
what the platform's answer is to a container escape from contributor-authored task code, which
is a category of code we deliberately accept (§5.4 stage 1 is explicitly review-free).

## Notes
- `packages/ge-core/src/ge_core/adapters/local_runner.py:87-96` — the env copy, and where 408
  and 409 are also editing. One rewrite, agreed across the three tickets.
- `services/api/src/ge_api/db/tables/jobs.py:75` — `submitted_by`, the hook for quotas.
- `harbor/src/harbor/environments/gke.py:212-237` — `KubernetesClientManager` refuses more than
  one cluster per process. Namespaces are the isolation unit available to us; separate clusters
  would mean separate worker processes.
- §8.4j's ringfencing table (filesystem / network / identity / lifetime / resources) is the
  checklist. Its stated threat model — "not a malicious contributor so much as an agent doing
  something unintended with real credentials" — applies verbatim to trial containers.

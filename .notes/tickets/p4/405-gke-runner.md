---
id: 405
title: Run on GKE — `--env gke` is five required kwargs, a registry, and Cloud Build
spec: "D12, §8.7, §1.4 environments, §5.3e"
depends_on: [012, 017, 018]
estimate: L
---

## Context
D12 and §8.7 both say scale-out is "a `--env gke` flag rather than infrastructure we write",
and `build_job_runner` implements exactly that belief: one adapter for both environments,
because "`docker` and `gke` differ only in the `--env` value Harbor receives"
(`factory.py:62-74`). `RunnerEnvironment` has the two members and `config.py:10-13` calls the
flag "the entire promised cost of the cloud migration".

Read against Harbor 0.21.0's actual provider, that claim is false in a specific, fixable way.
`GKEEnvironment.__init__` takes **five mandatory keyword arguments with no defaults** —
`cluster_name`, `region`, `namespace`, `registry_location`, `registry_name`
(`harbor/src/harbor/environments/gke.py:316-320`), plus optional `project_id`. They arrive
through `config.environment.kwargs`, set on the CLI by `--environment-kwargs k=v`
(`harbor/src/harbor/cli/jobs.py:1371-1372`). Our runner never touches
`config["environment"]` — `_render_config` writes `job_name`, `jobs_dir`, and
`n_concurrent_trials` and nothing else (`local_runner.py:79-85`) — and `RunnerSettings` has no
field to carry them (`config.py:97-106`). So `GE_RUNNER__ENVIRONMENT=gke` today produces a
`TypeError` inside Harbor, not a cloud run.

Two more things arrive with the provider and change how the platform must work:

1. **`preflight()` requires the `gcloud` CLI on PATH and a readable kubeconfig**
   (`gke.py:290-307`). Our runtime image needs both, and the credential is a cluster
   credential — not something we want inside a container that also runs contributor code.
2. **Images are built by Cloud Build and pushed to Artifact Registry**, via
   `gcloud builds submit --tag … --timeout 2400 --machine-type E2_HIGHCPU_8`
   (`gke.py:625-663`). The spike's finding that `tests/` is the verifier image build context
   (§5.3a) therefore becomes: *every criterion edit costs a Cloud Build round trip*, not a
   local `docker build`. At 480 tasks that is 480 build jobs, and it directly taxes the
   author→test→fix loop §6.4 is built around.

## Scope
In:
- A carrier for environment kwargs: `RunnerSettings.env_kwargs: dict[str, str]` plus a
  `JobSpec.env_kwargs` override, merged into `config["environment"]["kwargs"]` in
  `_render_config`. Per-job override matters because namespace is how 411 isolates tenants.
- Validation at wiring time: selecting `gke` with any of the five missing raises at
  `build_job_runner`, naming the missing setting — same discipline as `factory.py`'s
  `_not_built`.
- Preflight at startup, not at first job: assert `gcloud` on PATH and kubeconfig readable, and
  surface it on the health endpoint. A cluster credential problem discovered by the first
  lab job is discovered at the worst moment.
- Artifact Registry: the apex base image (20.6 GB) and the platform verifier image (D13) must
  be resolvable from GAR by digest, not tag (§5.3e requirement 1). Reconcile with 017/018 —
  those tickets already model image origin and content-addressed composed builds; this ticket
  makes the registry they point at a real one.
- Measure and record the verifier-build cost on GKE: time a `tests/`-only change end to end
  and put the number in the ticket. If it is minutes, §6.4's loop needs a local-build path for
  authoring with Cloud Build reserved for submission — decide that with the measurement in
  hand, not before.
- Keep `docker` working identically. The local loop is a stated invariant (§2, "everything
  runnable locally") and this ticket must not make a laptop need `gcloud`.

Not in:
- Node pools, autoscaling, and quotas (§8.7 item 2) — 411.
- Runner durability across replicas — 406. This ticket makes a GKE job *start*; 406 makes it
  survivable.
- Evaluating Harbor's hosted rollout infrastructure (§10 item 2b).

## Acceptance
```
GE_RUNNER__ENVIRONMENT=gke uv run python -c "from ge_core.adapters.factory import build_services; build_services()"
```
exits non-zero with a message naming `cluster_name`, `region`, `namespace`,
`registry_location`, `registry_name` — and exits 0 once all five are set.

```
uv run pytest packages/ge-core/tests/test_local_runner.py -q
```
includes `test_gke_config_carries_environment_kwargs`: render a `JobSpec` with
`environment="gke"` and assert the written `job.yaml` contains
`environment: {kwargs: {cluster_name: …, namespace: …}}`. This is a pure config-rendering
test and needs no cluster.

```
uv run python -m ge_api.cli job submit --env gke --task <one apex task> --agent oracle
```
against a real cluster produces a trial whose `reward.json` scores 1.000 and whose
`TrialResult` lands in Postgres. Record the wall-clock time and the Cloud Build time
separately in the ticket.

```
harbor run -c job.yaml --env gke --environment-kwargs cluster_name=… 2>&1 | tail -20
```
run by hand once, output pasted into the ticket, so the exact kwarg spelling is evidence
rather than inference.

## Spec gap
§8.7 lists `environments/gke.py` under "what Harbor's Job layer already does" and concludes
"a batch is a `job.yaml` plus `--env gke`". The `job.yaml` half is doing more work than the
sentence admits: it must carry cluster identity, a namespace, and an Artifact Registry
location. §8.7 should say so, and should name Cloud Build as the image path — because that is
what makes §5.3a's "changing any criterion requires a docker build" expensive rather than
annoying.

## Notes
- Harbor provider (0.21.0, `/Users/djb/Projects/datasets/harbor`):
  `src/harbor/environments/gke.py:281` (`GKEEnvironment`), `:290` (`preflight`), `:316-324`
  (required kwargs + Cloud Build defaults), `:625` (`_build_and_push_image`), `:1207-1252`
  (`upload_file` / `upload_dir` — the apex `stage` path per D16 does work here).
- Kwarg plumbing: `src/harbor/environments/factory.py:335-344` merges `config.kwargs`;
  `src/harbor/cli/jobs.py:802,1371` is the CLI surface.
- Ours: `packages/ge-core/src/ge_core/adapters/local_runner.py:79-85` (`_render_config`),
  `packages/ge-core/src/ge_core/config.py:97-106` (`RunnerSettings`),
  `packages/ge-core/src/ge_core/adapters/factory.py:62-74`.
- `gke.py:212-237` — `KubernetesClientManager` is a process-wide singleton that refuses a
  second cluster and tells you to use separate processes. One worker process serves one
  cluster. Relevant to 411's isolation design and to how many worker replicas make sense.

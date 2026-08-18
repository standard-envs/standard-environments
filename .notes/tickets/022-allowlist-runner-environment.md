---
id: 022
title: Allowlist the environment inherited by untrusted Harbor jobs
type: security
spec: "D9, D14, §5.3b, §8.4j"
depends_on: [101]
estimate: M
---

## Context

A contributor controls `task.toml`, including `${VAR}` interpolation in environment and verifier
stanzas. Harbor resolves any variable that is present in the `harbor run` process environment;
`--yes` suppresses the prompt but does not narrow that environment.

`LocalHarborRunner._child_env` currently starts from `os.environ` and removes only
`PROVIDER_ENV_SURFACE`. That protects model-provider credentials, but leaves unrelated host
secrets and platform configuration available to an untrusted bundle. Confirmed examples include
`AWS_SECRET_ACCESS_KEY`, `GITHUB_TOKEN`, and `GE_API_DATABASE_URL`. A task can interpolate one,
use it during execution, and place it in an artifact. Ticket 020 scrubs stored output; it cannot
undo external use of a secret by the running task and is therefore defence in depth, not the
boundary.

This was deferred finding 10 in ticket 015 and is now a release-blocking ticket rather than a
note: broader contributed-bundle or scale runs must not start while a bundle can read the worker
host's ambient environment.

## Scope

In:
- Replace inherited-host-minus-denylist with a small, named allowlist of runtime variables Harbor
  needs. The default is absent; each retained name needs a reason.
- Preserve explicit, validated per-job non-secret values from `job_env`, then layer the platform
  virtual key and selected vault credentials exactly as ticket 101 specifies.
- Keep `PROVIDER_ENV_SURFACE` stripped from the inherited layer. Provider variables may enter only
  through the platform key or the vault, never because the worker process happened to export one.
- Fail closed and name a missing interpolation without echoing any value.
- Cover agent, verifier, and MCP environment interpolation. The boundary is the environment handed
  to `harbor run`, not one task phase.
- Amend the worker runbook with the supported way to pass an intentional non-secret selector.

Not in:
- Expanding ticket 020's artifact scrubber into an execution sandbox.
- Restoring Harbor's interactive interpolation prompt; workers cannot answer it and it hangs every
  valid unattended run.
- Cloud tenant isolation, workload identity, or GKE pod policy (P4). Those are additional layers,
  not reasons to leave the local boundary open.

## Acceptance

```
uv run pytest packages/ge-core/tests/test_local_runner.py services/worker/tests/test_durability.py \
  services/api/tests/test_jobs_api.py -q -k 'env or environment or credential'
```

passes, including:
- `test_host_secrets_are_not_inherited_by_harbor` exports representative non-provider secrets
  (`AWS_SECRET_ACCESS_KEY`, `GITHUB_TOKEN`, `GE_API_DATABASE_URL`) and asserts none reaches the
  child environment.
- `test_a_bundle_cannot_resolve_an_ambient_host_secret` submits a bundle referencing one of those
  names and proves the run fails closed before task execution.
- `test_explicit_safe_job_env_still_reaches_harbor` proves a validated selector such as
  `REWARDKIT_JUDGE` survives through `job_env`.
- Existing credential-composition tests still prove both named agent and judge credentials arrive,
  while an uncredentialed platform run inherits no provider credential.
- A real `ge/gate-probe` run still reaches nop `0.0` and oracle `1.0` under the allowlist.

Run the independent xhigh Opus review against the real diff, then run `make check` on an isolated
database before this ticket moves to DONE.

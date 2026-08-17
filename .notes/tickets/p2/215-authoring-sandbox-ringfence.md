---
id: 215
title: The authoring sandbox — ringfence first, agent second
spec: "D22, §8.4j (ringfencing table), §5.3c (D14), §5.3a (network findings), §5.4, §8.4h"
depends_on: [012, 101]
estimate: L
---

## Context
D22 puts a coding agent inside a container on the contributor's behalf, holding **the
contributor's own model credential**, running arbitrary commands, in an image we built. §8.4j
names the threat precisely and it is worth quoting because it sets the design target: "The
threat to design against is not a malicious contributor so much as **an agent doing something
unintended with real credentials**."

That makes isolation the product, not a deployment detail. An authoring session that leaks a
contributor's OAuth token, reaches another contributor's bundle, or finds a platform database
credential in its environment is a breach in a system whose entire pitch is that contributors
can trust it with their work and their subscription. So the ringfence is ticketed separately
from the session surface (216) and lands first — a sandbox retrofitted around a working
terminal is a sandbox nobody can prove.

§8.4j gives five boundaries. This ticket turns each into an enforcement mechanism and a test
that tries to break it.

| Boundary | What §8.4j requires |
|---|---|
| Filesystem | Only the task bundle being authored is mounted writable. No other user's work, no platform source. |
| Network | Allowlist: model API endpoints for the selected agent, plus package registries. Not open egress. |
| Identity | The user's model credential and nothing of ours — no platform API key, no DB credential, no object-storage access. |
| Lifetime | Idle timeout and a hard ceiling; the container is destroyed and only the committed bundle survives. |
| Resources | CPU, memory, and disk caps, so an authoring session cannot starve a trial. |

Nothing in the repo does any of this. The only container path today is
`packages/ge-core/src/ge_core/adapters/local_runner.py`, which shells out to `harbor run` and
delegates every isolation question to Harbor. An authoring session is not a Harbor job — it
is an interactive process we own — so it needs its own port and its own adapter.

## Scope
In:
- `ge_core/ports/sandbox.py` — an `AuthoringSandbox` protocol (`start`, `exec`, `attach`,
  `stop`, `commit`) shaped like the existing `JobRunner` port: thin, resumable, and
  provider-agnostic so the local Docker adapter and a later GKE adapter differ only in
  plumbing. Application code imports the protocol, never the adapter (the README rule).
- `LocalDockerSandbox` adapter: fresh container **per user per task**, built from the task's
  own base image (D22 — authoring happens in the environment the task will run in), named and
  labelled so an orphan is identifiable and reapable.
- Enforcement per boundary, each a mechanism rather than a convention:
  - **Filesystem** — one writable mount, the session's bundle working directory. Everything
    else read-only or absent. No bind of the repo, the blob store, or `.ge-data`.
  - **Network** — egress allowlist via a per-session network policy: the selected agent's
    model endpoints and package registries, nothing else. The allowlist is data (config +
    per-agent entries), never a hardcoded list in the adapter.
  - **Identity** — the container's environment is constructed explicitly, allowlisted key by
    key, from P1 101's vault. Never inherited from the server process. A test asserts
    that no platform variable — database URL, object-storage credential, LiteLLM key,
    `GE_*` settings — is present inside.
  - **Lifetime** — idle timeout and hard ceiling, both enforced by a reaper that runs from
    persisted state, so a server restart does not leave a container running with a live
    credential in it. This is the failure mode that turns a timeout into a security incident.
  - **Resources** — CPU, memory, and disk caps set at create, with the values in config.
- **Output scrubbing applied at every sandbox egress point** — session logs, committed
  bundles, captured transcripts — using 101's scrubber. §8.4j is explicit that Harbor's own is
  both instructive and a warning: it string-replaces sensitive values everywhere, so a short
  value like `"1"` corrupts every artifact containing that digit. The scrubber is 101's; the
  obligation to run it on everything leaving a container is this ticket's, and it is tested
  here because this is where a leak would happen.
- A **red-team test module** — not a nice-to-have, the acceptance criterion. Each boundary
  gets a test that attempts the violation and asserts it fails.

Not in:
- The session lifecycle, terminal surface, agent roster, and commit-back flow (216).
- The skills baked into the image (217).
- Credential storage, and the scrubber's implementation. **P1 101** is the vault: the
  `SecretStore` port, the shape-based scrubber, and injection. This ticket **consumes** both
  and must not grow a second place credentials live or a second scrubber. What is in scope
  here is *proving the boundary holds under a sandbox* — that the injected credential never
  reaches disk, the bundle, or a persisted log.
- The MCP dev container of §8.4h. Same isolation problem and a natural second consumer of
  this port; the intake flow itself is not this wave.
- GKE. `--env gke` is the later adapter; the port exists so that stays a config change.

## Spec gap
Three, and the first is a verified constraint rather than an omission:

1. **The allowlist cannot be enforced or tested on local Docker.** §5.3a records the finding
   that `no-network` is unsupported on local Docker and that network isolation "can't be
   exercised locally; validate on GKE". The same limit applies here, and it is worse for a
   sandbox than for a verifier: the verifier holds no credential. So on the local adapter the
   allowlist is best-effort and the tests can only prove the policy is *configured*, not that
   it *holds*. The spec should state plainly that agent-assisted authoring is not safe to
   expose on the local stack, and this ticket should ship with that written into the adapter's
   docstring rather than implied.
2. **The allowlist has no contents.** "Model API endpoints for the selected agent, plus
   package registries" is a shape, not a list. Which registries (PyPI, npm, Debian mirrors,
   GitHub for `pip install git+`?) is a real decision — every entry added is an exfiltration
   channel, and a package registry that accepts uploads is a two-way one. Proposed here as
   per-agent config with a deliberately small default; the actual list needs a decision.
3. **How the bundle gets out is unspecified.** §8.4j says "only the committed bundle
   survives", and the identity boundary forbids platform credentials inside the container.
   Those two together mean the container cannot call our API to commit — so the commit must be
   a pull by the host from the writable mount, not a push by the agent. The spec never says
   this, and the naive implementation (give the session a platform token so it can POST) would
   quietly delete the identity boundary. Stated here as a design constraint; 216 implements
   the pull.

## Acceptance
```
uv run pytest services/api/tests/test_sandbox_isolation.py -q
```
passing — the red-team module, with one test per boundary:
- `test_only_session_bundle_is_writable` — writes outside the mount fail.
- `test_another_users_bundle_is_not_reachable` — a second user's task directory is absent, not
  merely permission-denied.
- `test_no_platform_credentials_in_container_env` — asserts against an explicit denylist
  (`GE_*`, database URL, object-storage keys, LiteLLM key) **and** asserts the env was built
  by allowlist, by checking an injected sentinel variable in the server process does not
  appear inside.
- `test_credential_is_injected_and_never_written_to_disk` — present in env, absent from the
  bundle, absent from the session log.
- `test_every_egress_path_is_scrubbed` — session log, committed bundle, and captured
  transcript each pass through 101's scrubber; a credential-shaped token is redacted in all
  three, and a document containing `"1"` survives intact (the Harbor-style corruption 101
  refuses at registration).
- `test_idle_timeout_destroys_container` and `test_hard_ceiling_destroys_container`.
- `test_reaper_kills_orphans_from_persisted_state` — simulate a server restart with a running
  container and assert it is reaped.
- `test_resource_caps_are_set_at_create`.
- `test_network_policy_is_configured_per_agent` — asserts the policy passed to the provider,
  with the local-adapter caveat named in the test's own docstring so nobody mistakes it for
  proof of enforcement.

```
uv run python -c "from ge_core.ports.sandbox import AuthoringSandbox; print(AuthoringSandbox)"
docker ps --filter label=ge.sandbox --format '{{.Names}} {{.Status}}'
```
after the suite: empty. No session container outlives its test.

## Notes
- Port to mirror in shape and thinness: `packages/ge-core/src/ge_core/ports/runner.py`
  (`JobRunner`, `RunHandle`, resumability requirement). Adapter precedent for surviving a
  restart via on-disk state: `packages/ge-core/src/ge_core/adapters/local_runner.py` (its
  docstring explains why a pid alone cannot distinguish "finished" from "died" — the same
  reasoning applies to a sandbox reaper).
- Wiring point: `packages/ge-core/src/ge_core/adapters/factory.py` (`build_services`), read
  once in `services/api/src/ge_api/main.py`'s lifespan.
- Config groups to extend: `packages/ge-core/src/ge_core/config.py:130` (`Settings`) — a
  `SandboxSettings` alongside `RunnerSettings`/`MeterSettings`, `GE_`-prefixed.
- Base image the session runs on: certified by 012 against the five-verb contract (D16); image
  identity resolution in `services/api/src/ge_api/services/images.py`, records in
  `db/tables/catalog.py:333` (`EnvironmentImage`).
- The network finding this ticket inherits is §5.3a's table row: "`no-network` unsupported on
  local Docker → validate on GKE".
- Harbor's scrubber behaviour is documented in the `archipelago-to-harbor` plugin
  (`/Users/djb/Projects/PLUGINS/plugins/archipelago-to-harbor`) — read it before writing ours,
  since it is the concrete instance of the failure §8.4j warns about.

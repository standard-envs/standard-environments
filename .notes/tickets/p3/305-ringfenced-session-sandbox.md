---
id: 305
title: The ringfenced session sandbox — one isolation primitive for every interactive container
spec: "D22, §8.4j 'Ringfencing', §8.4h, §5.4, §8.7"
depends_on: []
estimate: L
---

## Context
Three P3 features hand a user an interactive container that runs code we did not write: the
MCP dev container (307), the agent-assisted authoring session (308), and the tool-exercise
step of the security scanner (303). Trials are different — they are batch, non-interactive,
and already Harbor's problem via `--env gke`. These three are not, and each one of them is a
place where arbitrary code runs next to somebody's credential.

§8.4j calls this out as "the security crux" and gives five boundaries — filesystem, network,
identity, lifetime, resources — with one enforcement sentence each. It also names the actual
threat correctly, and the phrasing matters: "the threat to design against is not a malicious
contributor so much as **an agent doing something unintended with real credentials**."

That table is a requirements list, not a design. This ticket is the design and the
implementation, built once, so 303, 307, and 308 consume a sandbox rather than each inventing
one. Building it three times is how one of them ends up weakest and nobody notices which.

## Scope
In:
- **A session abstraction with an explicit lifecycle**: `create(spec) → running → (idle
  timeout | hard ceiling | user close) → destroyed`, with `exec`, `attach`, and a single
  commit point. Model it as a port in `packages/ge-core/src/ge_core/ports/` alongside the
  runner port, with a local-Docker adapter first — same shape as
  `ports/runner.py` and its `LocalHarborRunner` (`packages/ge-core/src/ge_core/ports/runner.py`),
  and for the same reason: the GKE adapter should be a swap, not a rewrite.
- **Fresh container per user per task.** No reuse across users, no reuse across tasks, no warm
  pool that could hand session B the filesystem of session A. If a warm pool is later needed
  for start latency, it may cache *images*, never containers.
- **Filesystem boundary.** Exactly one writable mount: the bundle being authored. Everything
  else read-only or absent. No platform source, no other user's bundle, no host socket — in
  particular the container must not have the Docker socket, which would make every other
  boundary decorative.
- **Network boundary.** Default-deny egress with an allowlist: the model API endpoints for the
  selected agent, plus package registries. Enforced at a proxy or network policy the container
  cannot reconfigure, not by settings inside the container. The allowlist is per session and
  derived from the session spec, not global.
- **Identity boundary.** The container holds the user's model credential (306) and nothing of
  ours: no platform API key, no database URL, no object-storage credential, no cloud metadata
  access. Metadata endpoint egress is blocked explicitly — it is the standard way a sandboxed
  workload obtains cloud identity it was never given.
- **Resource caps**: CPU, memory, disk, and process count, per §8.4j and §8.7's requirement
  that "an authoring session cannot starve a trial". Sessions and trials must not compete on
  an uncapped shared pool.
- **Commit is the only outbound data path.** The session ends by writing a bundle draft back
  (308); nothing else leaves. That single seam is what makes "did anything escape?" an
  answerable question.
- **Audit record per session**: who, which task, which image, which agent, allowlist in force,
  start and end, why it ended, and the digest of what it committed. Category B, normalized.
- **An escape test suite** that runs the boundaries as tests rather than asserting them in
  prose: attempt to read another user's bundle path, attempt to reach a non-allowlisted host,
  attempt to read cloud metadata, attempt to find a platform credential in the environment,
  attempt to exceed the disk cap, and confirm the container is gone after the hard ceiling.

Not in:
- Credential injection and output scrubbing (306) — this ticket owns the *shape* of the
  boundary, 306 owns what crosses it.
- The PTY/streaming surface and the authoring UX (308).
- Hardened multi-tenancy at scale: gVisor/Kata-class runtimes, per-tenant node pools. Record
  the decision point (see the spec gap) and choose deliberately in P4 rather than by default.

## Acceptance
```
uv run pytest services/api/tests/test_session_sandbox.py -q -m docker
```
passes, including every escape attempt above as an explicit failing-to-escape test. These are
Docker-dependent and marked per 019's rule — visible skip in CI, run by `make test:docker`.

```
uv run python -m ge_api.cli session create --task <id> --image ge-minimal:<tag>
uv run python -m ge_api.cli session exec <sid> -- curl -sS https://example.invalid
```
the second command fails with a blocked-egress error, and

```
uv run python -m ge_api.cli session exec <sid> -- env | grep -c -E 'DATABASE_URL|GE_API_KEY|AWS_|GOOGLE_APPLICATION'
```
returns 0.

```
uv run python -m ge_api.cli session exec <sid> -- ls /var/run/docker.sock
```
fails.

After the idle timeout elapses, `docker ps -a` shows no container for that session, and the
audit row records `ended_reason = 'idle_timeout'`.

## Spec gap — the loudest one in this wave
**§8.4j specifies the boundaries and not the mechanism, and §8.4h does not mention isolation at
all.** Four questions the spec does not answer, all of which change the build:

1. **What enforces the container boundary?** Plain Docker/containerd with a non-root user,
   dropped capabilities, seccomp, and no privileged flags is the assumed baseline, but the
   spec never says so — and the assumed baseline is exactly the thing that should be written
   down rather than assumed. If a stronger runtime (gVisor, Kata, Firecracker) is required
   before public signup, that is a cluster decision with cost attached and it belongs in §8.7.
2. **Where does the egress allowlist live?** Harbor has per-phase `network_mode` including
   `allowlist` with host patterns (§1.4) — but §5.3a records that `no-network` is unsupported
   on local Docker and must be validated on GKE. So the *trial* path has an allowlist
   mechanism that is untested locally, and the *session* path has none specified at all.
   Whether sessions reuse Harbor's network policy or get their own proxy is unresolved and is
   the single biggest fork in this ticket.
3. **Do sessions share a cluster with trials?** §8.7 says an authoring session must not starve
   a trial, which implies shared infrastructure, but §8.4j's identity boundary implies a
   different trust zone. Shared node pool with quotas, or separate pool, is unspecified.
4. **§8.4h has no boundary at all.** The dev container clones an arbitrary GitHub repo and
   runs its MCP server against staged data, before any review — §5.4 stage 1 is unreviewed by
   design. That is the *least* trusted code in the product, and the section that introduces it
   never says it is contained. This ticket assumes §8.4j's boundaries apply verbatim to §8.4h;
   that assumption should be written into the spec rather than living here.

## Notes
- The apex base image is 20.6 GB. A session that starts by pulling it is a session nobody
  waits for, so image locality is part of this design, not a later optimization. `ge-minimal`
  (012) is the sane default for authoring sessions that do not need the full app set.
- `ports/runner.py`'s docstring is the model for how to write this port: thin, explicit about
  what it must never absorb.
- Existing adapters to imitate for the local-first pattern:
  `packages/ge-core/src/ge_core/adapters/{local_runner,local_storage,memory_queue}.py`.
- Whatever runs contributor code in 303's egress observation must use this sandbox too.
  Exercising an unreviewed tool surface is running unreviewed code, and it should not be the
  one path that quietly runs on the API host.

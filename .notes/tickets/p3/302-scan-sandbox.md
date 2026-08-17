---
id: 302
title: The scan sandbox — execute unreviewed contributor code in order to observe it
spec: "§5.4 stage 2, §8.4h step 3, §8.7, D9"
depends_on: []
estimate: M
---

## Context
§5.4's promotion review includes a check that cannot be done by reading files: "declared-versus-
actual network egress". Declared-versus-actual is only meaningful against a run. So the review
pipeline has to **start an unreviewed MCP server and exercise its tools** — that is, execute
arbitrary third-party code, on our infrastructure, as a normal step of a normal review.

That is the one place in this wave where we run code we have not vetted, and it needs a
container before it needs a scanner. Building the containment inside 303 would bury a security
boundary in a ticket about CVE feeds, and whoever later adds a second analysis step would
reimplement it.

**Relationship to P2.** The agent IDE (P2) needs an interactive sandbox: a user's credential
inside, a PTY out, a writable bundle, an open-ended lifetime. This one is strictly easier on
every axis — one-shot, non-interactive, no credential, nothing writable that survives, minutes
not hours — and it is needed sooner. Build the easy one properly here; P2's is a superset and
should extend it rather than fork it. Coordinate on the port shape before either lands.

## Scope
In:
- **A one-shot analysis sandbox**: given an image and a command, run it to completion or to a
  hard timeout, capture stdout/stderr and a network record, destroy everything. No attach, no
  exec-into, no persistence. Model it as a port in `packages/ge-core/src/ge_core/ports/` with
  a local-Docker adapter, the same shape and for the same reason as `ports/runner.py`.
- **No credentials, ours or anyone's.** The container holds no platform API key, no database
  URL, no object-storage credential, and no contributor secret. Cloud metadata endpoints are
  blocked explicitly — that is the standard way a sandboxed workload obtains identity it was
  never given. This boundary is *cheap* here precisely because nothing in a scan needs a
  credential; keep it that way, and if a future check seems to need one, that is a design
  review, not a config change.
- **No writable mount that outlives the run.** The checkout goes in, a findings file comes out
  through a declared path, and nothing else crosses.
- **Network default-deny with recording.** Egress is blocked by default and every attempt is
  recorded — blocked attempts are the signal 303 needs, so the sandbox must log what it
  refused, not just refuse it. An allowlist is settable per run for the narrow case where a
  server legitimately needs a registry to start.
- **No Docker socket, no privileged flags, non-root user, dropped capabilities, seccomp
  default.** Stated in the ticket because a sandbox whose baseline is unwritten drifts to
  whatever the first implementation did.
- **Resource caps** — CPU, memory, disk, process count, wall-clock — so a hostile or merely
  broken repo cannot starve trials sharing the infrastructure (§8.7).
- **An escape suite** that runs the boundaries as tests rather than asserting them in prose:
  reach a non-allowlisted host, read cloud metadata, find a platform credential in the
  environment, reach the Docker socket, exceed the disk cap, outlive the wall-clock ceiling.
- **An audit record per scan run**: image, command, repo and commit under analysis, caps in
  force, exit status, why it ended.

Not in:
- The scanner logic and its verdicts (303).
- Interactive sessions, PTY streaming, credential injection, and output scrubbing — all P2,
  with the agent IDE.
- A hardened multi-tenant runtime (gVisor, Kata, Firecracker). Record the decision point; see
  the spec gap.

## Acceptance
```
uv run pytest services/api/tests/test_scan_sandbox.py -q -m docker
```
passes, including every escape attempt above as an explicit failing-to-escape test. Docker-
dependent, marked per 019's rule — visible skip in CI, run by `make test:docker`.

```
uv run python -m ge_api.cli scan-sandbox run --image <img> --cmd 'curl -sS https://example.invalid'
```
exits non-zero, and the run's network record contains the blocked attempt with its destination.

```
uv run python -m ge_api.cli scan-sandbox run --image <img> --cmd 'env' | grep -c -E 'DATABASE_URL|GE_API_KEY|AWS_|GOOGLE_APPLICATION'
```
returns 0.

A run that ignores SIGTERM is killed at the wall-clock ceiling, `docker ps -a` shows no
container afterwards, and the audit row records `ended_reason = 'timeout'`.

## Spec gap
**§5.4 requires executing unreviewed code and never says it must be contained.** The section
describes six checks, one of which is only possible by running the thing, and the word
"sandbox" does not appear. §8.4j specifies boundaries for the *authoring* container in a
five-row table with one enforcement sentence each and no mechanism; nothing at all is written
for this path. Two questions the spec should answer rather than the implementer:

1. **What enforces the boundary?** Plain containerd with dropped capabilities and seccomp is
   the assumed baseline. If a stronger runtime is required before public signup — and the
   population here is "anybody with a GitHub URL", which is the least filtered input the
   product has — that is a cluster decision with cost attached and belongs in §8.7.
2. **Does analysis share infrastructure with trials?** §8.7 requires that nothing starves a
   trial, which implies a shared pool; the trust argument implies a separate one. Unstated.

**Related risk, outside this wave:** P1 now owns adding an MCP server by GitHub URL for private
use. §5.4 stage 1 requires no review for that path *by design*, so P1 will be cloning and
running arbitrary repositories with no ticket in this wave covering their containment. Either
P1 adopts this sandbox or P1 needs its own — flagged here because the scope split moved the
feature without moving the boundary.

## Notes
- `ports/runner.py`'s docstring is the model for writing a thin port that refuses to absorb
  neighbouring responsibilities. Copy the discipline, not the interface.
- Local-first adapter precedent:
  `packages/ge-core/src/ge_core/adapters/{local_runner,local_storage,memory_queue}.py`.
- D9 is a useful reference point for what *not* to conclude here: it argues that anti-cheat is
  task design rather than container topology. That reasoning applies to a graded agent inside
  its own world, and not at all to unreviewed third-party code we chose to run. Different
  threat, different answer.

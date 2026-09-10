# Linux CI hang diagnosis

## Reproduction

Baseline: `1e1d5d52`, Python 3.13.12, the exact `uv.lock`, PostgreSQL 18 at the CI-pinned image digest, four xdist workers with `--dist loadfile`, and a fresh per-worker database. The Linux ARM64 diagnostic container used Docker `--init`; this prevents the container's PID 1 from introducing unrelated orphan-zombie failures. Private Harbor dependencies came from a credential-free git bundle of the locked `104d81c8` commit. No developer environment file was mounted.

The historical hosted run reached 99% at 04:55:20 UTC and was cancelled at 10:42:06 UTC. Its quiet pytest output does not identify the final test. The instrumented Linux baseline reproduced the 99% stall at `test_private_source_phase_owns_token_and_failure_lifecycle[renewal-agent]`; the other three workers finished. Per-worker event logs identified the node, a faulthandler stack placed its background thread in `LocalHarborRunner._cancel_sync`, and `/proc` showed an unreaped supervisor directly parented by the pytest worker.

Local diagnostic artifacts are in `/tmp/ge-test-audit`: `ci-before.log`, `linux-baseline.log`, `linux-events-gw*.jsonl`, `linux-hang-stack.txt`, `linux-zombie-red.log`, and `linux-zombie-green.log`. The baseline was interrupted after capturing the hang; it is not a completed timing or passing-suite result.

## Cause and correction

Token renewal failure can cancel a newly submitted supervisor before it claims the durable launch intent or installs its signal handler. The child exits without publishing an exit marker. On Linux an unreaped child remains visible to `kill(pid, 0)`, so the runner mistakes the zombie for a live supervisor. The launch intent remains owned by the still-live launcher and cannot expire; repeated cancellation waits never establish termination.

The liveness check now first performs a nonblocking `waitpid` for the exact positive child PID. Reaping that known exited child lets the existing owner-bound launch-intent cleanup establish inactivity. Non-child and inaccessible PIDs retain the existing kernel liveness probe. Staged runtime records, unknown identities, and runtime groups still use the existing fail-closed checks.

The real-process regression intentionally kills a pre-claim supervisor without waiting for it. It failed against the baseline in 2.62 seconds with `job never finished; last status running`. After the correction, the regression, existing prelaunch retry and staged-runtime protections, and all source-token phase lifecycle cases passed: **14 tests in 15.44 seconds**. Both renewal cases completed in approximately 6.06 seconds, within the existing cancellation grace period.

## Other baseline findings

- Several worker tests inspect expired SQLAlchemy objects after a worker tick rolls back the shared test session, causing `MissingGreenlet`. Assertions need explicit asynchronous refreshes or values captured before the tick; their behavioral guarantees remain necessary.
- The native-tail descriptor-order test assumes filesystem enumeration order. Linux can inspect the injected failing candidate first, so the test must control traversal order to exercise its intended close-order guarantee.
- Ten verifier-harness failures in the initial diagnostic image came from its missing `/usr/bin/python3`; Ubuntu provides that path. The diagnostic image was corrected before integrated validation.
- The initial exported source tree lacked git history. A bundle of the repository history was imported and the diagnostic checkout anchored at the exact baseline before focused and integrated validation.
- Invoking the new core matrix as `pytest packages/ge-core` selects that package's pytest configuration and misses root isolation fixtures. Explicit `-c pyproject.toml` keeps the repository's Docker-client and settings isolation active for every matrix surface.

## Initial integrated matrix

These measurements use the audit snapshot based on `1e1d5d52`, before rebasing onto subsequently merged changes. Each surface ran with two xdist workers and the planned per-test and command time limits. Matrix surfaces ran sequentially within the diagnostic container; hosted CI runs them on independent parallel runners.

| Surface | Result | Pytest time |
| --- | --- | --- |
| API | 2,702 passed; 2 skipped | 173.03 s |
| Tools | 844 passed; 2 skipped | 21.52 s |
| Worker | 836 passed; 1 skipped; 1 failed | 58.25 s |
| Core, without explicit root config | 1,957 passed; 3 failed | 44.99 s |

The worker failure was the fake-Harbor acceptance test's hidden Docker-provider probe. The core failures came from missing root isolation fixtures. These are diagnostic results, not passing final acceptance; their corrections require subsequent validation.

The Linux container is a useful reproduction environment, not hosted-run acceptance evidence. Hosted runner setup, architecture, resources, caches, and billing still determine whether the required checks meet the ten-minute budget.

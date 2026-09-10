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

## Validated Linux revision

The final four-surface run used a clean git checkout of `421fea23711f62950dcac635d4f111801e8b8fd4`, rebased onto `8c1bb1d1`, with the locked dependencies and fresh `ge_test_linux_final_<surface>_gw<worker>` databases. Every invocation used `-c pyproject.toml`, two xdist workers, a 60-second thread timeout, no worker restarts, and a 390-second outer timeout.

| Surface | Result | Pytest time | Command wall time |
| --- | --- | --- | --- |
| Core | 1,960 passed | 42.86 s | 43 s |
| Worker | 840 passed; 1 skipped | 54.62 s | 55 s |
| API | 2,708 passed; 2 skipped | 168.96 s | 170 s |
| Tools | 844 passed; 2 skipped | 24.30 s | 25 s |

All four commands exited zero: **6,352 passed and 5 skipped**. The longest surface took 170 seconds including pytest startup and fixture setup. This excludes dependency installation and hosted runner setup. Logs and JUnit reports are retained as `/tmp/ge-test-audit/linux-final-<surface>.log` and `.xml`; `linux-final-matrix-results.txt` records exit codes and wall times.

The fake-Harbor acceptance test was also verified independently on fresh databases: its original form failed in 4.82 seconds without a Docker daemon, then passed in 3.62 seconds after the test supplied provider absence for its two exact synthetic sessions. HTTP, SSE, subprocess supervision, evidence cleanup, and terminal-result assertions still execute.

After the matrix, the same explicit root-config selection was applied to focused
pre-push pytest commands. Existing real hook command tests passed: **55 tests in
43.90 seconds** on macOS. This follow-up changes local test dispatch only; the
product and CI matrix commands remain those validated above.

## Timeout process-group probe

A separate Linux probe ran the CI-style `timeout --signal=TERM --kill-after=...` pipeline with `pipefail` and `tee`. Its parent, child, and grandchild all ignored SIGTERM. The forced timeout returned 137 and all three owned PIDs disappeared within 0.713 seconds. Normal success and deliberate failure propagated exit codes 0 and 7. Evidence is retained in `/tmp/ge-test-audit/timeout-probe.json` and `timeout-command.log`.

This proves cleanup of descendants in the command's process group. It does not prove cleanup of deliberately detached process groups; their ownership protocols and hosted runner teardown remain separate boundaries.

The Linux container is a useful reproduction environment, not hosted-run acceptance evidence. Hosted runner setup, architecture, resources, caches, and billing still determine whether the required checks meet the ten-minute budget.

## First hosted follow-up

Run `34486540397` on `a8cae24c` completed tools in 100s, Vitest in 153s, core in
155s and lint in 216s including runner setup. Worker exposed a cancellation handoff
race and an unnecessarily expensive 500-job dispatch test; corrections and focused
evidence are recorded in [the Python audit](python-audit.md).

API reached 87% about 348 seconds into its test step, then stopped reporting. Its
final cancellation arrived 14 minutes after runner startup: the configured
nine-minute limit plus GitHub's cancellation grace. No final API logs or artifact
were available. The last visible OpenAPI contract test is not proven responsible.

An isolated Linux ARM64 probe at the same revision shared two CPU cores between
Python and PostgreSQL, capped Python at 7 GiB and PostgreSQL at 768 MiB, and passed
**2,708 tests with 2 skips in 139.13s**. External cgroup monitoring measured a
**2.633 GiB peak and zero OOM events**. The last hosted OpenAPI node passed in
0.396s. Detached uvicorn children used pytest capture files and no test descendants
remained after success. This does not reproduce the hosted stall: it used ARM64
and file redirection, while hosted execution uses x64 and a tee pipeline.

The final matrix splits API files deterministically across two jobs to provide
headroom under the existing limits. Every retained test remains selected once;
API shard manifests are included in diagnostic artifacts. Hosted success and timing
remain acceptance requirements, not conclusions drawn from this local probe.

## Oversized test-name evidence

On the merged revision `11ec28d5`, hosted run `34490222776` passed core, tools,
worker, Vitest and lint. API shard 2 passed 1,633 tests in 273.53s, with 330s total
job time. API shard 1 stopped logging at the same duplicate-key OpenRouter case
as the earlier hosted run. Its next case embeds the oversized response bytes in
pytest's generated node ID: **2,097,269 bytes for one test name**.

Repository collection found eight names over 256 bytes; the next largest was
1,138 bytes. Short semantic parameter IDs preserve the complete payloads and
assertions while keeping verbose logs and JUnit names bounded. This directly
removes the pathological log input. The exact GitHub runner blocking mechanism
is not established; subsequent hosted runs must verify the resulting behavior.

The next hosted revision, `8b5fdf43`, passed the oversized-response case under its
short name in milliseconds. API shard 1 completed 1,079 tests with two skips in
118.42s, and the whole job took 183s. Its largest logged line was 913 bytes. All
five Python jobs passed, with the slowest job taking 382s including setup. The
run remained red because one high-cardinality Vitest selection case exceeded its
15-second timeout; that separate query-cost correction is in the frontend audit.

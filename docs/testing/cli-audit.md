# CLI and repository test audit — Ticket 136

Baseline: `1e1d5d52`. Every CLI test file was included in a name/assertion/dependency
inventory and exact-body duplicate scan; suspicious cases were read in context.
No exact duplicate function bodies were found in the CLI suite. Similar scaffolding,
configuration, and hook tests were retained where inputs or boundaries differ.

| Baseline file (`cli/tests/`) | Disposition and protected behavior |
|---|---|
| `test_cli.py` | Keep: exit status, grading evidence, malformed/partial results and CLI output. |
| `test_cli_task_scaffold.py` | Keep: CLI uses shared scaffold and the result passes independent Harbor validation; shared-byte comparison checks CLI argument wiring, not scaffold correctness alone. |
| `test_dependency_policy.py` | Keep: executable policy checker rejects ranges, invalid cooldowns, and package-manager drift against temporary manifests. |
| `test_gateway_smoke.py` | Keep: sanitized operator entrypoint, credential preconditions, evidence, cancellation and terminal cleanup. |
| `test_harbor_loop.py` | Keep: five opt-in real Harbor/container cases, outside required CI; source/profile assertions are prerequisite checks within real execution. |
| `test_harness_registry.py` | Keep: persisted registry refresh, stale-source refusal, and public CLI gateway smoke reporting. |
| `test_local_gate.py` | Keep: staged verification, paid-rung refusal, identity/secrets, retries and failure summaries; different faults are distinct cases. |
| `test_profile.py` | Keep: profile/TOML validity, idempotence, scaffold output, canaries and missing verifier artifacts. |
| `test_repo_tooling.py` | Prune obsolete browser dispatch; replace raw workflow-string test with evaluated workflow selection and failure propagation. Retain lock recovery, shell-safe arguments, actual pushed-tree selection, and policy checks. |
| `test_repository_browser_gate.py` | Replace with `test_repository_full_gate.py`: check-full now executes the same command sequence as check. |
| `test_temporal_dev_script.py` | Keep: actual shell script refuses unsupported platform before installation. |

## Exact removal/replacement ledger

All names below were in `test_repo_tooling.py`:

| Removed test | Reason / survivor |
|---|---|
| `test_ci_runs_full_python_and_web_tests_against_postgres` | Old monolithic workflow no longer exists. `test_ci_gate.py` checks each configured suite belongs to exactly one shard and executes the real aggregate shell for success/failure/cancelled/skipped inputs. Linux integration runs exercise PostgreSQL. |
| `test_pre_push_routes_default_playwright_spec_to_exact_chromium_project` | Retired browser runner and command. |
| `test_pre_push_routes_live_api_playwright_spec_through_the_launcher` | Retired browser launcher. |
| `test_pre_push_does_not_reject_a_deleted_unsupported_playwright_spec` | Retired browser extension policy; ordinary Python deletion path remains exercised. |
| `test_pre_push_rejects_unsupported_web_spec_shape_without_full_web_gate` | Retired browser extension policy. |
| `test_pre_push_rejects_unsupported_web_spec_even_with_production_change` | Retired browser extension policy. |

The replaced browser gate is not counted as a pure deletion. New settings-isolation
tests show an operator `.env` cannot change hermetic tests and a test-owned explicit
dotenv still loads. Existing live suites retain operator dotenv access.

## Validation

- Original tooling file after browser retirement: 54 passed in 36.56 seconds;
  its comment-policy check was subsequently retained (55 collected cases).
- Aggregate policy: all 16 combinations executed, plus complete/disjoint suite
  partition check, 17 passed in 0.18 seconds.
- Dotenv isolation: 2 passed in 0.01 seconds.
- Deliberately hanging pytest child with production CI timeout flags: failed in
  1.36 seconds at a one-second probe threshold, preserving its test identity.
- Complete integrated counts/timings are recorded in `test-suite-audit.md`.

## Supplemental infrastructure and verifier files

These tracked test surfaces were also inspected and retained. They are not
selected by `make test` or required CI, and are not silently counted as executed:

| Path | Disposition |
|---|---|
| `infra/awsbatch/region/tests/execution.tftest.hcl` | Keep: evaluates real Terraform configuration with mocked provider values for empty/central estates, least-privilege IAM and job-definition credentials. |
| `infra/control-plane/dev/tests/cloud_sql.tftest.hcl` | Keep: approved database version, capacity, collation and instance ownership contract. |
| `infra/litellm/gcp/tests/security.tftest.hcl` | Keep: database transport/deletion protection, ingress and gateway secret boundaries. |
| `infra/awsbatch/tests/registry_metadata_isolation.sh` | Keep: explicit container/network isolation acceptance; not a unit-test duplicate. |
| `infra/control-plane/tests/test_database_transfer_integration.sh` | Keep: opt-in real PostgreSQL transfer/rollback lifecycle with owned temporary clusters. |
| `infra/control-plane/tests/test_migrate_ge_database.sh` | Keep: shell command refusal paths, credential-free URIs, target/proxy identity and destructive-operation confirmations. |

The four `cli/example/*/tests/test.sh` files, three `docs/spike/*/tests/test.sh`
files, two `images/verifier/example/**/test.sh` files, adapter task-template
`test.sh`, API Harbor dataset fixture `test.sh`, and canonical task-bundle
fixture `test.sh` are benchmark/verifier entrypoints or historical fixture data.
They are retained as source/evidence, not treated as redundant pytest/Vitest
cases. Changes to benchmark grading would require their own authoring work.

Focused pre-push pytest commands explicitly select the repository configuration
with `-c pyproject.toml`. A package-local config otherwise skips root environment
isolation; the existing command-execution tests assert the actual emitted argv.

## PR-surface pre-push policy

The principal refined the local gate after the first publication: use the surfaces
touched by the entire PR, with the complete local gate as an explicit choice.
Each pushed head is compared with the remote default branch's merge base, so a
later push does not forget a surface changed earlier in the PR. API, worker, core,
web and independent package suites are selected by ownership; mixed Python roots
run together once. API changes no longer fan out to worker/orchestrator, and core
changes no longer imply every downstream Python suite. CI retains that coverage.

Test-only changes retain exact-file/support-root selection. Shared Python config,
fixtures and dependency changes select all Python roots. Gate tooling selects CLI
tests and static checks; unknown paths receive static checks and an explicit CI
coverage notice. Missing base identity stops scoped selection.
`GE_PRE_PUSH_FULL=1 git push` chooses the complete local contracts/check gate,
including on metadata-only pushes; `make check` remains available directly.

The revised hook keeps exact pushed-tree execution, safe path parsing, merge-base
identity, failure propagation and clone/machine lock ownership. Validation of the
new selector passed **74 tooling tests in 56.61s**. A final cross-language lint
correction passed its six affected cases in 5.99s (76 cases now collected).
The command tests cover API/core ownership, Python-root union, complete PR diff
on later pushes, explicit full mode, missing-base refusal, both lint languages,
non-current refs and lock retention after the hook is killed.

# Task-aware native admission implementation plan

> **For agentic workers:** Use `superpowers:executing-plans` inline in the existing
> isolated worktree. Use test-first implementation; Sonnet delegation is unavailable.

**Goal:** Make task-specific native compatibility authoritative across selection,
submission, retries and worker launch, using the existing gateway lifecycle.

**Architecture:** Load an operator-owned profile registry, derive immutable image
facts from the stored task, and resolve exact profiles before allocation. Freeze
the selected identities with the persisted execution config and revalidate at the
worker. The GUI reads the same task-selection decision; it never supplies proof.

**Tech Stack:** Existing Pydantic, Python, FastAPI, SQLAlchemy, pytest and Harbor.
No new dependencies or database schema are needed for the config receipt.

**Spec:** `docs/superpowers/specs/2026-09-09-benchmark-native-gui-onboarding-design.md`

## Global constraints

- Preserve Harbor lifecycle, grading, credential separation and cancellation.
- Never edit shared datasets, old results, published task digests or main.
- Profiles and receipts are server-owned; missing/stale facts refuse, not fallback.
- First support the local Docker/LiteLLM path. Other lanes remain visible with
  explicit unmet prerequisites until independently qualified.
- One bounded live trial at a time; no model requests in fixture verification.
- Keep the wider ten-variant and additional-candidate goal intact.
- Use a unique database before any database-bearing tests; no parallel full suite.
- No pushing, publishing images/tasks, or deployment without separate authority.

## Task 1: Derive task image identities and load trusted profiles

**Files:** Create `packages/ge-core/src/ge_core/harbor/native_task.py` and
`packages/ge-core/tests/test_native_task.py`; extend `native_launch.py` and its tests.

**Interfaces:** `native_task_images(root: Path) -> tuple[tuple[str, str], ...]`
and `load_native_launch_registry(path: Path) -> NativeLaunchRegistry`.

- [x] Test `environment.docker_image` as `main`, a separate verifier image as
  `verifier`, and additional Compose services as `environment/<name>` or
  `verifier/<name>`. Main-service Compose overrides must affect the actual image.

```python
assert native_task_images(task_root) == (
    ("main", AGENT_IMAGE),
    ("verifier", JUDGE_IMAGE),
)
```

- [x] Observe missing interface failures, then implement bounded parsing without
  executing Compose, Dockerfiles, shell expansion or task code. Honor Harbor's
  `${PREBUILT_IMAGE_NAME}` substitution only; reject unresolved image variables,
  mutable tags, build-only images, unsupported includes/extends, ambiguous YAML
  keys, symlinked inputs and unsupported extra Compose files explicitly.
- [x] Test stored profile JSON round-trip; missing file yields an empty registry,
  malformed/incoherent file refuses with an actionable error. Never load profiles
  from inside a task bundle. Use the existing frozen Pydantic registry.
- [x] Run both focused core suites, type/lint checks and verify the prepared APEX
  task's exact agent and separate-verifier image identities read without mutation.

## Task 2: Shared selection and frozen execution receipt

**Files:** Create `packages/ge-core/src/ge_core/harbor/native_admission.py` and
`packages/ge-core/tests/test_native_admission.py`.

**Interfaces:** `admit_native_agents(registry, *, task_digest, images, agents,
models, environment, gateway_registry, now)` returns immutable selected profiles
or raises `NativeLaunchRefused`. `freeze_native_agents(config, profiles)` returns
a copied Harbor config with approved native entries and a GE-owned profile receipt.
`validate_frozen_native_agents(config, registry, *, task_digest, images,
environment, gateway_registry, now)` verifies the same receipt and exact entries.

- [x] Test exact selection and Harbor model conversion via the binding's channel;
  reject absent models, source/task/image/lane drift, ambiguous profiles and
  missing operation-specific gateway proof. Built-in entries remain untouched.
- [x] Test changed kwargs/import/model/receipt identity on retries and worker
  execution. A frozen receipt cannot silently select a replacement profile.
- [x] Implement source hashing via `custom_agent_source_sha256`, matching via
  `resolve_native_launch`, and routing via `platform_litellm_plan`. No credentials,
  DB writes or spend allocation in these pure functions.
- [x] Add a narrow config-rendering seam to remove the GE receipt only after
  worker validation, so Harbor receives its own schema unchanged. Keep CLI binding
  behavior separate from public API admission; do not grant authority to a boolean.

## Task 3: API and worker consumers

**Files:** `services/api/src/ge_api/deps.py`, `ge_api/services/jobs.py`,
`ge_api/routers/jobs.py`, `ge_api/routers/run_groups.py`,
`services/worker/src/ge_worker/service.py`, plus isolated API/worker tests.

- [x] Load `data_dir/registry/native-launches.json` as trusted deployment data
  through an API dependency and worker-side loader. Missing registry leaves custom
  launches unavailable; no checked-in fixture is a deployment seed.
- [x] Resolve task/draft visibility first. For custom selections, derive actual
  stored task image facts and call shared admission before credential probes or
  job/spend allocation. Built-in-only requests retain their existing path.
- [x] Preflight every run-group task before the first child allocates anything.
  Reuse `prepare_run_group`/`select_tasks`, including canonical all/subset selection.
- [x] Pass profiles into submission, freeze exact native entries and receipt,
  and keep current rejection for a caller without qualified profiles or LiteLLM.
- [ ] Revalidate original receipt on retry before credentials; never rebind to a
  newly edited profile. Worker validates the materialized bundle and frozen profile
  before `_gateway_runtime` can mint a key or the runner executes.
- [ ] Isolated tests prove visibility, group-wide refusal without side effects,
  valid config persistence, rejected stale retry and worker drift, and unchanged
  Harbor-native launch behavior.

## Task 4: Compatibility API and GUI handoff

**Files:** `ge_api/routers/agents.py`, API schemas and selection service/tests;
subsequent shared-selector web work remains its own verified implementation unit.

- [ ] Add an authenticated read-only compatibility operation for task/draft or
  canonical run-group selection. Reuse Task 3's visibility and admission functions.
- [ ] Return names, exact eligible model choices and actionable refusal reasons;
  combinations must work for every task, not a browser's first visible page.
- [ ] Test private-task non-disclosure and agreement with actual submission.
- [ ] Document the response contract for both GUI launch surfaces. UI still needs
  pending/error/late-response handling and a real selection-to-results browser run.

## Verification and checkpoint

- [ ] Run focused red/green tests with `-c pyproject.toml`, repository Ruff and
  relevant mypy. Use `set -o pipefail`, with `set -e` for multi-command gates.
- [ ] Update maintained integration/status docs and graph, strict OKF validation,
  impact, freshness and honest inline `## Review`. Commit owned files locally.
- [ ] Keep all live-pairing and browser criteria open until actually observed.

## Core checkpoint and next actions

Task 1, Task 2, worker enforcement, API submission and single-job agent retry
admission are implemented. Group replacement/grader-only retry paths and GUI
consumers remain open. No live qualifying operator registry has been installed.
Observed red/green: missing loader/task inspector; four malformed declaration
cases; missing admission module. After implementation, 216 focused tests passed
with one existing Starlette/httpx warning; mypy passed for three changed modules.
The actual prepared APEX v2 task yielded the two retained immutable image IDs.

Before API integration, preserve the existing storage boundary: layered tasks
can supply only the small control files from their CAS manifests, rather than
copying every world just to populate a selector. Reuse `runtime_from_storage`'s
pattern and validate the manifest/content identity. At the worker, verify the
materialized task still corresponds to the frozen bundle; cached directory names
alone are insufficient. Existing `materialise_bundle` returns a nonempty cached
directory without re-hashing it, so that is not proof of current contents.

The API now performs custom preflight ahead of credential probes and sandbox
resolution; groups preflight all children before the first submit. Submission
repeats admission, uses existing gateway intent and freezes `ge_native_launch`
only in server-created config. Native models additionally require fresh platform
OpenRouter catalog availability. Single-job agent retries keep the original
receipt and revalidate it before credential selection.

## API checkpoint and next actions

The current focused gate passed 276 tests, including 24 native API/storage cases,
the prior native core/worker suites and three existing API-to-worker/cancellation
regressions. Mypy passed for seven changed source modules. The API tests use real
PostgreSQL and local CAS with fixture gateway/catalog boundaries; no live model
or benchmark trial occurred. Observed red/green includes absent stored-file/API
interfaces, the blanket native API block, all/subset group refusal, original
retry preservation and missing current-catalog permission.

The broader jobs/run-groups sweep reported 226 passed, three import failures and
nine migration setup errors. The three failures accidentally imported worker code
from newly updated main; explicit `PYTHONPATH=packages/ge-core/src:services/api/src:services/worker/src`
made all three pass in the focused gate. The nine fresh isolated-database fixtures
hit the unchanged enum transaction boundary before revision 017; do not report the
entire sweep green. Native tests' base DB was migrated in two committed upgrades,
through `012a1b2c3d4e` and then `head`, without changing or skipping migrations.

Test database: owned Docker container `ge-native-api-db-20260909-1849`, cached
PostgreSQL 16 image `cf78e76683b9`, 512 MiB RAM/1 CPU, tmpfs data, bound only to
`127.0.0.1:55439`. The database is `ge_test_native_api_20260909_1849` with test-only
`ge/ge` credentials. It contains no user task or credential records.
Stopped after verification. Its tmpfs test data is disposable; restart/recreate
and repeat the staged migration before reusing it. No shared database was changed.

The approved local sync incorporates fetched main `394477e2`, including its
Harbor pin, authentication bridge, owner-suspension checks and AWS slot expansion.
Then finish native group replacement/grader-only retry handling,
positive group/draft admission coverage, execution-side image availability,
the authenticated compatibility endpoint and both selectors. Retain all ten
variant live trials and additional candidate onboarding in the active goal.

## Review

PR 294 is now open, regular rather than draft, with no auto-merge. Publish gate
on `22d78d82` passed 6,019 Python tests (45 skipped, 10 warnings), 1,393 web tests,
contracts, lint and types. The target-only babysit snapshot emitted a DIRTY
currency item for main `f8081158`; it was claimed before the local merge. Preview
and application show only five timestamps and four generated graph conflicts.
Newer timestamps and both bodies are retained, graphs regenerated. All 119
migration/native admission checks pass on the combined tree. Merge to main still
requires Dave's approval; this operation only synchronizes the feature branch.

Full Python gate, 2026-09-09: 6,012 passed, 45 skipped, seven failures. All seven
reproduced in isolation: three self-hosted API checks exposed omitted nullable
model fields on custom roster rows; three CLI checks retained the old 41-row
count; one unchanged worker fixture assumed directory iteration order. Explicit
nulls preserve the existing API response shape under `exclude_unset`; strengthened
coverage includes all ten custom rows. CLI assertions compare exact factory plus
binding membership and count. The descriptor-lifecycle fixture supplies ordered
iteration so it actually reaches replacement-before-close on every filesystem.
All 130 tests across those four files pass; no production worker check changed.

Publish-gate portability checks, 2026-09-09: the worker durability preview test
reproduced its unsafe-directory refusal under this shell's `umask 002`, then
passed unchanged under process-local `umask 022`. Both worker files match main;
the publish process now uses 022 without changing production safety checks.
The next gate reached 1,848 passes before the CLI fixture assumed `/usr/bin/true`
was not a symlink (this host resolves it to `/usr/bin/gnutrue`). The isolated test
reproduced; a self-contained binary/symlink fixture preserves exact command and
credential isolation assertions and tests resolution on every host. All 60 local
gate tests pass. Full publication remains pending; no hook was bypassed.

Approved blocker repair, 2026-09-09: a fresh-database regression reproduced the
enum failure before the fix. The environment-image migration now commits its
additive enum label through Alembic's existing autocommit pattern before later
revisions consume it. All 42 migration tests passed, including fresh upgrade,
round trip and ORM/schema comparison (four existing schema warnings). No new
migration head or data rewrite is introduced. The user now requests a regular
PR, superseding the earlier draft choice; merging still requires explicit approval.

Publication checkpoint, 2026-09-09: local sync committed as `b2b34f97`.
The real pre-push hook selected `make contracts check`, with xdist capped at two
workers and stop-on-first-failure. Dependency policy, lockfiles, OpenAPI, one-head
contract, Ruff, 324-file mypy and web typecheck/lint passed. The Python gate
stopped after 377 passes at fresh database setup in migration 017:
`UnsafeNewEnumValueUsage` for `component_kind.environment_image`. Nothing pushed;
the remote feature branch is absent and no draft PR has been created.

The same worker durability test reproduced that setup failure on clean main
`394477e2`, against the separate disposable database
`ge_test_native_sync_baseline_20260909` on port 55439. Migrations, testing helpers
and the failing test are identical between main and the feature branch. Repairing
this older migration is a separate scope decision; the gate was not bypassed.
The baseline `uv run --frozen` unintentionally refreshed main's shared Python
environment to its lockfile (four packages removed, fifteen installed); tracked
main files and shared datasets were unchanged. Future baseline checks must use
the isolated interpreter with explicit source paths, not synchronize main's venv.

Sync review, 2026-09-09: retained group-wide native admission before credentials
and sandbox resolution while preserving AWS ceiling checks and physical slots.
The catalog and every roster page now use the same-origin authenticated bridge;
regression tests failed on the old direct URL/header and undefined identity first.
Worker fixtures now supply the runner registry and active-owner database response
required by main, without disabling production owner checks. Regenerated OpenAPI
removes the obsolete development header from the catalog operation.

Fresh sync checks: 287 focused Python tests passed (one existing Starlette/httpx
warning), 111 web tests passed, mypy passed for 284 source files, and web typecheck,
web lint and repository Ruff passed. The isolated environment uses the merged
frozen lockfile; shared Python and JavaScript installations were not changed.
No live model call or GUI browser acceptance occurred. The full pre-push gate
must still pass before publication. Only a draft PR is authorized; PR merge and
auto-merge remain prohibited without explicit user approval. Local branch rebases
and main-to-feature syncs are approved as normal work.

API inline review: admission reads deployment profiles only, does no credential
allocation, and uses the same image parser for filesystem and bounded CAS controls.
The layer manifest and each fetched control are digest/size checked; unused world
files are not materialized. Source/model proof is rechecked at submission and the
worker, and removed retry evidence cannot choose a replacement profile. Tests
exercise real persisted gateway rows, which exposed the earlier worker fixture's
incorrect `openai` label; production now checks the real `openai_compatible` enum.
No exception list or synthetic deployment proof was added to make tests pass.

Worker checkpoint: profiles now require a canonical `task_tree_digest` because
the existing bundle cache returns nonempty directories without rehashing. Worker
validation checks the tree, exact images/source/profile/route, refuses native
remote lanes and agent overrides, and removes the receipt only from the execution
copy. ORM attributes are read on the event loop before file IO/hashing moves to a
thread. Built-in execution skips native registry access entirely.

Observed red/green: missing task-tree field, missing worker validator and a
claim-order test that caught credential access before native validation. After
integration, 244 focused tests passed (one existing Starlette/httpx warning);
mypy passed for the three changed source modules. The worker path was tested
with fixture session/gateway boundaries, not a database or live trial. Do not
claim positive API-to-worker launch evidence yet. API preflight must still move
ahead of credential probes and sandbox resolution, including all run-group
children. Native grader-only retries need explicit handling before admission.
Final source inspection caught that `_nack(..., failure_retryable=False)` still
requeues until the launch-attempt bound. A strengthened failing test now exercises
the real `fail_unstarted_launch` transition with a fixture session: invalid native
evidence immediately reaches FAILED, releases the lease, does not charge an agent
attempt and never enters the negative-acknowledgement or gateway paths.

Inline only under the repository ruling. Cleanup reused one image-pin validator
between loaded profiles and actual task inspection; no trust checks were removed.
Reuse/quality/efficiency applied counts: 1/0/0. Skipped replacing strict image
inspection with `task_runtime.inspect_image_references`: that older helper omits
already-registry-pinned refs and silently ignores malformed Compose, so its
semantics cannot prove this contract. Filesystem parsing remains bounded/read-only.
Full task integrity, image liveness and actual native protocol evidence remain
consumer/runtime requirements, not properties these unit fixtures establish.

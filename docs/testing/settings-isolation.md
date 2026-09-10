# Collection-time settings isolation

PR #309 review thread `PRRT_kwDOT8sw5c6hJLtG` identified that an autouse
function fixture runs too late to isolate module imports. A child pytest run
using a copied root conftest and a temporary, task-owned `.env` reproduced the
failure: importing `ge_api.main` calls `_build_restless_client`, which resolves
cached `get_api_settings()` before any test fixture runs. An invalid
`GE_API_DATABASE_POOL_SIZE` therefore aborted collection.

Root `pytest_configure(tryfirst=True)` now disables implicit dotenv loading for
`Settings`, `ApiSettings`, and `WorkerSettings` before test collection. Cleanup
restores the original class configuration. Explicit `_env_file` arguments and
normal process environment variables remain supported.

Positive `docker`, `harbor`, `apex`, `gcs`, or `live` marker selections preserve
operator dotenv access during collection. Marker expressions use the pinned
pytest parser and track negation, so exclusion-only filters remain hermetic
and `not (not gcs)` preserves the selected live mode. Explicit `-m ''` removes
the repository's live exclusions and likewise retains collection access.
Per-test isolation continues to disable implicit dotenv for ordinary tests and
restores original dotenv configuration for tests carrying a live marker.
A live-selected process intentionally has access to operator settings during
collection; use the default exclusions for hermetic collection.

Validation used temporary files only; the real checkout `.env` was never read
or modified by the reproduction harness. The original reproduction failed with
one collection error; the final focused suite passed **18 tests in 3.30
seconds**. Only two tests start child pytest processes and import the API:
one verifies malformed implicit API/worker dotenv values are ignored during
ordinary collection, including cached settings and explicit fixture dotenv
for all three settings classes; the other verifies explicit live selection
preserves collection and runtime dotenv while allowing fixture overrides.
Fourteen cheap parameter cases call the loaded root conftest's actual marker
classifier, covering all five live names, exclusions, nested negation, mixed
expressions, the empty filter, and a similar non-live marker name. Two existing
in-process settings tests retain ordinary implicit/explicit dotenv coverage.
This replaces nine repeated child startups (12.74 seconds locally) with two.
Ruff check, Ruff format check, and `git diff --check` passed.

Commands:

```sh
GE_API_TEST_DATABASE_URL=postgresql+asyncpg://ge:ge@localhost:5432/ge_test_audit_settings \
  uv run pytest -c pyproject.toml packages/ge-core/tests/test_settings_isolation.py -q
uv run ruff check conftest.py packages/ge-core/tests/test_settings_isolation.py
uv run ruff format --check conftest.py packages/ge-core/tests/test_settings_isolation.py
git diff --check
```

The subprocesses clear inherited settings and pytest environment controls,
disable external plugin autoload, and load the copied root conftest explicitly.
They import the real installed workspace modules without starting services or
requesting database fixtures. This is focused local evidence; main/manual CI retain full-suite coverage, while PR CI selects touched owners.

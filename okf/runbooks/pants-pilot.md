---
type: runbook
title: "Pants pilot: native workspace lockfile admission"
description: "The November 2026 Pants experiment stopped at unchanged uv.lock consumption."
resource: "uv.lock"
tags: [runbook, testing, tooling]
timestamp: "2026-11-05T16:59:17+00:00"
status: draft
sources:
  - "uv.lock"
  - ".python-version"
  - "pyproject.toml"
  - "conftest.py"
  - ".githooks/pre-push"
related:
  - "okf/runbooks/pre-push-reviews.md"
depends_on: []
implements: []
supersedes: []
---

# Pants pilot: native workspace lockfile admission

Pants 2.33.1 failed the pilot's first acceptance gate: native consumption of this
repository's unchanged workspace `uv.lock`. No launcher, BUILD metadata,
alternate lockfile or hook change ships. The existing pre-push hook remains
authoritative. The experiment established no test-selection or speed improvement.

The accepted scope was a small dependency-inferred graph with explicit resources
and dynamic edges, a pure test and the real 1,001-task prompt-discovery flow with
Task QA consumers. Admission required Python 3.13.12 and the existing workspace
lock, including private Harbor Git revisions, without resolving dependencies again.
The admission failure stopped graph expansion and test execution.

## Dependency evidence

[Pants 2.33.1](https://github.com/pantsbuild/pants/releases/tag/release_2.33.1)
was released on 2026-08-27;
[scie-pants 0.13.2](https://github.com/pantsbuild/scie-pants/releases/tag/v0.13.2)
on 2026-04-22. Both were stable and older than 14 days on 2026-11-05.
Newer release candidates were excluded.
Stable [Pants 2.33.2](https://github.com/pantsbuild/pants/releases/tag/release_2.33.2)
was released on 2026-11-01, only four days before the experiment.
The separate [scie-pants 0.13.4 launcher release](https://api.github.com/repos/pantsbuild/scie-pants/releases/tags/v0.13.4)
was published on 2026-10-29, only seven days before the experiment. Its official
release record names `v0.13.4` and marks it stable; launcher and engine versions
belong to separate release streams.
The engine's bootstrap interpreter is separate from the application interpreter;
application code was constrained to `CPython==3.13.12`.

The tagged [`uv_requirements` implementation](https://github.com/pantsbuild/pants/blob/release_2.33.1/src/python/pants/backend/python/macros/uv_requirements.py)
reads legacy `[tool.uv].dev-dependencies`, so it does not represent this workspace's
`[dependency-groups]`, package requirements or Git sources. It was not used.

The tagged [lockfile loader](https://github.com/pantsbuild/pants/blob/release_2.33.1/src/python/pants/backend/python/util_rules/pex_requirements.py)
recognizes a uv lockfile through Pants sidecar metadata. Without that metadata,
this TOML lock is parsed as requirements constraints and fails on its first line:

```text
ValueError: Invalid requirement 'version = 1' in uv.lock at line 1: Expected semicolon (after name with no version specifier) or end
    version = 1
            ^
```

A second, diagnostic-only copy supplied Pants V8 metadata manually, keeping every
byte of `uv.lock` unchanged without application dependency re-resolution.
This is not an installation workflow or a valid attestation of dependency parity.
Native export then failed:

```text
Using CPython 3.13.12 interpreter at: .../cpython-3.13.12-macos-aarch64-none/bin/python3.13
error: The lockfile at `uv.lock` needs to be updated, but `--frozen` was provided: Missing workspace member `pants-lockfile-for-pilot`. To update the lockfile, run `uv lock`.
```

The tagged [native uv installer](https://github.com/pantsbuild/pants/blob/release_2.33.1/src/python/pants/backend/python/util_rules/uv.py)
constructs that synthetic project and stages only its pyproject, an empty
`uv.toml` and the lockfile before `uv sync --frozen --no-install-project --all-extras`.
The observed synthetic-root failure precedes private Harbor authentication and
installation of editable members. The missing workspace source directories are
a further static limitation, not an additional runtime failure demonstrated here.
`generate-lockfiles` and `uv lock` were not run.

## Recorded commands

On macOS 26.6.2 (build 25G83), Darwin 25.6.0 arm64, at base `84272b6d0`, the
corrected serial probe produced:

| Command | Exit | Seconds | Result |
| --- | ---: | ---: | --- |
| `./pants --version` | 0 | 0.873 | `2.33.1` |
| `./pants list ::` | 0 | 0.827 | Minimal admission targets listed |
| `./pants dependencies ::` | 0 | 0.822 | Input file edges listed |
| `./pants export --resolve=pilot` | 1 | 1.786 | Native lock parser failure |
| Same export, diagnostic metadata copy | 1 | 3.680 | Frozen synthetic-root failure |

Timings include launcher and engine startup after bootstrap. They are admission
diagnostics, not comparable test-performance evidence. `list` and `dependencies`
covered only `//:pytest`, `//:pilot-inputs` and Pants' generated lockfile target;
they do not prove application dependency selection.
The first setup attempts exposed an absolute `.notes` symlink and a PATH without
the managed Python; folder ignores and an explicit interpreter search path fixed
both before the recorded commands.

The same copied fixtures reproduced both failures on Ubuntu 26.04.1 LTS,
kernel `7.0.0-42-generic`, x86_64, with application Python 3.13.12:

| Command | Exit | Seconds | Result |
| --- | ---: | ---: | --- |
| `./pants --version` | 0 | 17.18 | Cold bootstrap, then `2.33.1` |
| `./pants list ::` | 0 | 1.61 | Minimal admission targets listed |
| `./pants dependencies ::` | 0 | 1.51 | Input file edges listed |
| `./pants export --resolve=pilot` | 1 | 4.32 | Same native lock parser failure |
| Diagnostic copy: `./pants --version` | 0 | 1.49 | `2.33.1` |
| Diagnostic copy: `./pants list ::` | 0 | 1.37 | Minimal admission targets listed |
| Diagnostic copy: `./pants dependencies ::` | 0 | 1.76 | Input file edges listed |
| Diagnostic copy: `./pants export --resolve=pilot` | 1 | 4.65 | Same frozen synthetic-root failure |

The first Linux version command includes bootstrap and is not comparable to the
warm Mac version command. Both exports stopped before application tests or
dependency installation. Both Linux copies retained the original lock hash, and
the downloaded launcher matched the pinned Linux x86_64 SHA256 below.

Artifacts remain in `~/.cache/se-fast-tests/pants/`: `native-probe/` holds the
launcher, config, BUILD and original input copies; `native-probe-diagnostic/`
adds only the manually supplied metadata. `evidence/` holds output, `probe.json`
with exact arguments and timings, and `diagnostic-export.json`.
Linux raw output, `/usr/bin/time` records and exit files remain in
`~/.cache/se-fast-tests/linux/` on that host and were copied to
`~/.cache/se-fast-tests/linux-evidence/pants-*` on the Mac.
The copied input hashes are:

```text
57b028002d6e3ceb25a5e424cc449287234dcee14577901a2aa8a300e0dc4f42  uv.lock
40411dc2c2726b4c7024d38318dd8df45c528b49491efb45939dd4a829847d94  .python-version
```

## Reproduce

Use a disposable directory under `~/.cache/se-fast-tests/pants/`; copy `uv.lock`,
`pyproject.toml` and `.python-version` from the measured revision. Install the
scie-pants 0.13.2 release asset as `pants`, verifying its SHA256 before executing:

| Asset | SHA256 |
| --- | --- |
| `scie-pants-macos-aarch64` | `a6f3231413ca1f793caffa621171a4b1a0158e7488cd0b5bb3e742cb99cc72a8` |
| `scie-pants-linux-x86_64` | `74a1e53bc50d6ef6ce1bc67bd9f7b48e549505e0a2453ad4d5ccbc72b0bea874` |
| `scie-pants-linux-aarch64` | `b40b60e50e9cb69e13029e100be995fbfdb3b3799ef1ccff60a81177f78e6b82` |

Create `pants.toml`:

```toml
[GLOBAL]
pants_version = "2.33.1"
backend_packages = ["pants.backend.python"]
pantsd = false
dynamic_ui = false
colors = false
process_execution_local_parallelism = 1
pants_ignore.add = [".notes", ".worktrees", ".venv"]

[anonymous-telemetry]
enabled = false

[python]
interpreter_constraints = ["CPython==3.13.12"]
enable_resolves = true
default_resolve = "pilot"
resolves = { pilot = "uv.lock" }
resolver = "uv"
invalid_lockfile_behavior = "error"

[python-infer]
unowned_dependency_behavior = "error"
```

Create `BUILD`:

```python
python_requirement(name="pytest", requirements=["pytest==9.1.1"], resolve="pilot")
files(name="pilot-inputs", sources=["uv.lock", ".python-version", "pyproject.toml"])
```

Resolve the installed 3.13.12 executable's symlinks to identify its directory:

```sh
pilot_python="$(uv python find 3.13.12)"
PANTS_PYTHON_BOOTSTRAP_SEARCH_PATH="$(python3 -c 'import json,pathlib,sys; print(json.dumps([str(pathlib.Path(sys.argv[1]).resolve().parent)]))' "$pilot_python")"
export PANTS_PYTHON_BOOTSTRAP_SEARCH_PATH
./pants --version
./pants list ::
./pants dependencies ::
./pants export --resolve=pilot
```

Start long commands in background sessions with output watchers and run them
serially. The final command fails before dependencies from the lock are installed.
To repeat the diagnostic-only second probe, add `uv.lock.metadata` containing:

```json
{"version":8,"valid_for_interpreter_constraints":["CPython==3.13.12"],"generated_with_requirements":["pytest==9.1.1"],"manylinux":"manylinux2014","requirement_constraints":[],"only_binary":[],"no_binary":[],"excludes":[],"overrides":[],"sources":[],"lock_style":"universal","complete_platforms":[],"uploaded_prior_to":null,"lockfile_format":"uv","resolve":"pilot"}
```

That metadata describes only the admission probe and must not be installed in the
repository or treated as a supported lockfile bridge.

## Unverified acceptance checks

The export's environment preparation was logged by Pants as `Build pex for
resolve pilot`; it failed before application dependency installation or tests.
The probe ran no application build, pytest command, suite or root-environment sync.
It did not re-resolve application dependencies, update the coverage map, experiment
with test-result caching or change the hook. The broader experiment's baseline
tests are separate records.

Source/prompt/Task QA parity, base/head deletion protection,
missing ownership checks, unresolved dynamic edges and hermetic cache invalidation
remain unverified by this probe. Stateful integration execution would require
`test --force`; it cannot inherit a cached pure-test result.

A future proposal must first demonstrate native consumption of the unchanged
workspace lock, then link OKF sections to actual Pants addresses and verify the
same selected behavior and results on both operating systems. A new resolver or
a handwritten dependency graph requires a separate design decision.

# Package registries (PyPI, npm and what uv, pnpm and npm talk to)

**Fake answers for:** none
**Hosts:** the plugin's Python code names none. The commands the actors are told to run reach these, as far as the files show:
- PyPI: `pypi.org/simple` and `files.pythonhosted.org`. `uv.lock:52,56` records both for registry packages, and `tests/test_triage_locked.py:45` has the same `registry = "https://pypi.org/simple"` line inline.
- npm: `registry.npmjs.org`. `services/zero/package-lock.json` has 442 `resolved` URLs on it. The pnpm lock `web/pnpm-lock.yaml` records no registry URL, and `web/.npmrc` and `web/pnpm-workspace.yaml` set no registry, so pnpm's default is assumed, not seen.
- nodejs.org, for a Node.js fix only (`SHASUMS256.txt`, runbook line 82). It is not a package registry.

**Plugin code:** all paths below are relative to `packages/plugins/alert-triage/` unless they start with `okf/`, `scripts/` or `.githooks/` (repo root).
- `src/graph/alert_triage/triage/locked.py:20-65` reads lockfiles from the clone with `git ls-files` and plain file reads. It makes no request. PyPI and npm appear only as the ecosystem labels it hands to OSV (see osv.md).
- `src/graph/alert_triage/execute/prompt.py:10-12` and `execute/fixer.py:23-25` tell the actor to follow the repository's `CLAUDE.md` and the runbook `okf/runbooks/aikido-findings.md`. The commands below come from that runbook and from the pre-push hook, not from plugin code.
- Searching the plugin for "pypi", "npmjs", "registry", "uv lock", "pnpm" found nothing else that sends a request. "pip" is never named.

## Calls the plugin makes

The plugin itself makes none. The table lists commands the actors are told to run, which reach a registry. Triage has no shell and no registry tool (`step/opening.py:58-60`, `triage/tools.py:195-203`).

| Command | What it sends and why | What it reads | Where told |
| --- | --- | --- | --- |
| `npm view <package> time` | Asks the npm registry for the package's publish times, to check the 14-day age rule. | The `time` map: version to publish date. | `okf/runbooks/aikido-findings.md:70` |
| PyPI release page (a web page) | Same check for a Python package. | The release date shown on the page. | `okf/runbooks/aikido-findings.md:70` |
| `uv lock --no-build` and `uv lock --upgrade-package '<package>==<version>'` (also `--project infra/litellm`) | Resolves Python dependencies. The repo sets `exclude-newer = "2 weeks"` (`pyproject.toml:25`, `infra/litellm/pyproject.toml:14`) with per-package cutoffs. | The index's file list and upload times (the lock stores `upload-time`, `uv.lock:56-58`), then the chosen files. | `okf/runbooks/aikido-findings.md:114,117,121` |
| `pnpm install --ignore-scripts` in `web`, `landing`, `ramp-up`, `motion` | Regenerates each pnpm lock. `minimumReleaseAge: 20160` minutes (14 days) is set in `web/pnpm-workspace.yaml:1`. | Package metadata with publish times, then tarballs. | `okf/runbooks/aikido-findings.md:114` |
| `npx --yes npm@11.21.1 install --ignore-scripts` in `services/zero` | Fetches that npm version from the registry, then regenerates the lock. | Metadata and tarballs. | `okf/runbooks/aikido-findings.md:114` |
| `npx --yes npm@10.9.9 ci --ignore-scripts` | The frozen check the image runs. | Tarballs named by the lock. | `okf/runbooks/aikido-findings.md:116` |
| `docker run --rm -v <folder>:/w -w /w <image> npm install --package-lock-only --ignore-scripts` | Regenerates the skill2env lock inside the generator image (a container image pull, then npm). | Container image, then npm metadata. | `okf/runbooks/aikido-findings.md:118` |
| `uv sync --locked`, `pnpm install --frozen-lockfile --ignore-scripts`, `npm ci --ignore-scripts` (also `uv sync --no-build-package <pkg>`) | Frozen installs to read the installed versions back. | Files named by the locks. | `okf/runbooks/aikido-findings.md:119,122` |
| `uv run --frozen pytest cli/tests/test_aikido_dependency_floors.py` | The floor test. Frozen, so no re-lock, but it may install the environment. | Files named by `uv.lock` if not cached. | `okf/runbooks/aikido-findings.md:110` |
| `pnpm --dir <root> install --frozen-lockfile` inside the pre-push gate | Runs on every push of a gated branch, for `landing`, `motion` and `web`. | Tarballs named by the locks. | `scripts/run_touched_tests.py:1098,1120,1359`; the hook is armed at `execute/finish.py:99-107` |

Which actor runs them: the fixer (shell scoped to a worktree, `execute/fixer.py:123-125`) for L1 and L2, the executor (Claude Code) for L3 and above, by the routing in `policy/complexity.toml`. The fixer's shell gets only `PATH`, `HOME`, `LANG`, `SSL_CERT_FILE`, `NODE_EXTRA_CA_CERTS`, `COREPACK_HOME` and `UV_PYTHON_INSTALL_DIR` (`layout.py:4`, `fixer.py:123`), so no proxy variable reaches it.

Error handling: none in the plugin. A failed command is the actor's problem. The gate's output is read back through `finish.publish`.

## State the fake must keep
- Read-only, if registries are faked at all. Nothing in the plugin publishes.
- The plugin's own tools need nothing: `locked_copies` and OSV never touch a registry.
- A registry fake is needed when a scenario lets the actor check a release date, regenerate a lock or run a frozen install. A release-date check needs the npm publish-time map or the PyPI release page. Lock regeneration and installs need, for each package and version they use, the metadata with publish or upload times and the files whose hashes match the lock. The 14-day rules make the publish times part of the behavior.
- (Unconfirmed, general knowledge of the tools, not from the plugin.) npm and pnpm read a package document with a `time` map and `dist` tarball URLs with integrity values. uv reads the PyPI simple index with file hashes and upload times. The exact shapes and the paths the tools use are not recorded here.
- A fixed version younger than 14 days is allowed by an exception the runbook describes (lines 71-78). A scenario with such a version needs a publish time inside the last 14 days.

## What a verifier can read back
- Which package and version the actor resolved or downloaded, and whether the fixed version's metadata was read before the version was chosen.
- Whether install scripts were avoided. That is a command-line fact (`--ignore-scripts`), visible in the actor's transcript, not in a registry log.
- The lockfile diff in the pull request is a stronger record than any registry log, since a frozen install fetches what the lock already names.
- Zero registry requests is a valid outcome. A fix that moves only a pin, or a no-change verdict, can finish without one.

## Recorded bodies we hold
- None. No file under `tests/data/` answers a PyPI or npm call.
- Related but not registry answers: `tests/data/github-mcp/list_global_security_advisories.json` (GitHub), and `tests/test_triage_locked.py` (inline lockfile text only).

## Not known yet
- Whether the executor and fixer sandboxes have registry egress at all, and through which DNS, proxy or CA. Only `SSL_CERT_FILE` and `NODE_EXTRA_CA_CERTS` are passed on, and the cause is not stated.
- Whether any scenario sends the actor into lock regeneration. It depends on which level the triage lands on and on the runbook being followed.
- Whether `mise` (`gate_setup` runs `mise trust`, `src/graph/targets/general-environments.toml:11`) or the gate's `start-test-postgres` fetch from outside hosts. Not shown in the plugin.
- Where the triage plan gets a fixed release's publish date. No triage tool reads a registry.
- The `.npmrc` and pnpm settings of roots other than `web` were not read.
